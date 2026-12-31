#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""build_team_xg.py — 用 football-data.co.uk 射门数据构建 team_xg 表 (方案 B / P3)

背景
----
真实 xG 源(Understat/FBref/Sofascore/FotMob)当前均被反爬或需付费, 唯一可用的免费源是
football-data.co.uk 的赛季 CSV: 含射门(HS/AS)、射正(HST/AST)、角球、比分。

口径 (2026-11-13 用户确认的方案 B / P3)
--------------------------------------
1) 射门 → 进球: 逐行 OLS `goals ≈ a*射正 + b*(射门-射正)`, 训练季为除最新季外的全部赛季;
   再按联赛做一次水平校准 (训练季 mean(goals)/mean(shot_xG))。
2) 入库值 home_xg/away_xg = 0.5*shot_xG + 0.5*实际进球 (P3 混合)。
   这些值是 proxy 占位符, 不是真实 Understat xG；生产消费时必须标记 is_proxy=True、has_xg=False。
   回测 (25/26 样本外 4,292 场): NLL 0.9126→0.9029 (Δ-0.0194, 95%CI[-0.0238,-0.0149]),
   RPS 0.2143→0.2128, bias +0.0035→-0.0087。纯射门代理 RPS 反而略差, 故取 50/50。
3) 队名: 不维护手工别名表。用「同联赛 + 同日(±1天) + 同比分」与 historical_matches 配对,
   按场次投票(只投唯一候选, 避免同轮多场同比分把票撒开), 票数≥3 且占比≥55% 才采用;
   一对一冲突取票高者, 落选者丢弃并报告。
4) 幂等: 每次运行先删除 source='fd_shot' 的行, 再整批写入; 不影响其它来源的行。
5) 不覆盖已有真实 xG: 若库中已存在 source != 'fd_shot' 的同一场次, 跳过该场。
6) 映射门禁: 任一缓存队名未映射时拒绝写库; 仅 --allow-incomplete-mapping 可显式放行。
7) --dry-run 使用只读连接, 不建表、不备份、不写库。

用法
----
  python scripts/build_team_xg.py                       # 默认写 predictions/historical_odds.db
  python scripts/build_team_xg.py --dry-run             # 真正只读统计
  python scripts/build_team_xg.py --seasons 2425 2526   # 限定赛季
  python scripts/build_team_xg.py --allow-incomplete-mapping  # 显式允许部分映射
"""
import argparse
import csv
import datetime
import io
import os
import shutil
import sqlite3
import sys
from collections import Counter, defaultdict

import numpy as np
import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_DB = os.path.join(ROOT, 'predictions', 'historical_odds.db')
DEFAULT_CACHE = os.path.join(ROOT, 'outputs', 'fd_csv_cache')

# football-data 联赛代码 → 本库联赛中文名 (与 historical_matches.league 一致)
LEAGUE_MAP = {
    'E0': '英超', 'E1': '英冠', 'D1': '德甲', 'D2': '德乙', 'I1': '意甲',
    'I2': '意乙', 'SP1': '西甲', 'SP2': '西乙', 'F1': '法甲', 'F2': '法乙',
    'N1': '荷甲', 'P1': '葡超',
}
HDR = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}
BLEND_W = 0.5          # P3: xG 权重
MIN_VOTES = 3          # 队名映射最少配对场次
MIN_SHARE = 0.55       # 队名映射最低占比 (中文名存在「布赖顿/布莱顿」这类变体)
DATE_TOL = 1           # 日期容差(天)

DDL = '''
CREATE TABLE IF NOT EXISTS team_xg(
    home_team   TEXT NOT NULL,
    away_team   TEXT NOT NULL,
    match_date  TEXT NOT NULL,
    league      TEXT,
    home_xg     REAL,
    away_xg     REAL,
    home_goals  INTEGER,
    away_goals  INTEGER,
    home_ppda   REAL,
    away_ppda   REAL,
    is_result   INTEGER DEFAULT 1,
    home_shots  INTEGER,
    away_shots  INTEGER,
    home_sot    INTEGER,
    away_sot    INTEGER,
    home_xg_shot REAL,
    away_xg_shot REAL,
    source      TEXT,
    updated_at  TEXT,
    PRIMARY KEY (match_date, home_team, away_team)
);
CREATE INDEX IF NOT EXISTS ix_txg_date ON team_xg(match_date);
CREATE INDEX IF NOT EXISTS ix_txg_home ON team_xg(home_team, match_date);
CREATE INDEX IF NOT EXISTS ix_txg_away ON team_xg(away_team, match_date);
'''


def fetch_csv(code, season, cache_dir, force=False):
    """取 football-data 赛季 CSV; 本地缓存优先 (force=True 强制刷新, 用于进行中的赛季)"""
    os.makedirs(cache_dir, exist_ok=True)
    path = os.path.join(cache_dir, f'{season}_{code}.csv')
    if not force and os.path.exists(path) and os.path.getsize(path) > 1000:
        with open(path, 'r', encoding='utf-8-sig') as f:
            return f.read()
    url = f'https://www.football-data.co.uk/mmz4281/{season}/{code}.csv'
    r = requests.get(url, headers=HDR, timeout=30)
    r.raise_for_status()
    with open(path, 'w', encoding='utf-8') as f:
        f.write(r.text)
    return r.text


def parse_csv(txt, code, season):
    """解析赛季 CSV → 比赛行 (含射门字段)"""
    rows = []
    for row in csv.DictReader(io.StringIO(txt)):
        try:
            hs, as_ = int(row['FTHG']), int(row['FTAG'])
            hsh, ash = int(row['HS']), int(row['AS'])
            hst, ast = int(row['HST']), int(row['AST'])
        except (KeyError, TypeError, ValueError):
            continue
        if hst > hsh or ast > ash:
            continue
        try:
            dd, mm, yy = (row.get('Date') or '').strip().split('/')
            if len(yy) == 2:
                yy = '20' + yy
            dt = datetime.date(int(yy), int(mm), int(dd))
        except Exception:
            continue
        rows.append(dict(code=code, season=season, date=dt,
                         h=row['HomeTeam'].strip(), a=row['AwayTeam'].strip(),
                         hs=hs, as_=as_, hsh=hsh, ash=ash, hst=hst, ast=ast))
    return rows


def fit_shot_model(rows, train_seasons):
    """OLS: goals = a*射正 + b*(射门-射正), 无截距 (主客两球合并)"""
    X, y = [], []
    for r in rows:
        if r['season'] not in train_seasons:
            continue
        X.append([r['hst'], r['hsh'] - r['hst']]); y.append(r['hs'])
        X.append([r['ast'], r['ash'] - r['ast']]); y.append(r['as_'])
    if not X:
        raise SystemExit('训练样本为空: 检查 --seasons')
    X, y = np.array(X, float), np.array(y, float)
    coef, *_ = np.linalg.lstsq(X, y, rcond=None)
    return float(coef[0]), float(coef[1])


def shot_xg(r, a, b):
    """单场射门 xG (主, 客)"""
    return (max(0.0, a * r['hst'] + b * (r['hsh'] - r['hst'])),
            max(0.0, a * r['ast'] + b * (r['ash'] - r['ast'])))


def load_db_matches(conn, leagues):
    """取 historical_matches 已完赛场次 (用于队名配对与覆盖率统计)"""
    ph = ','.join('?' * len(leagues))
    q = f'''SELECT league, match_date, home_team, away_team, home_score, away_score
            FROM historical_matches
            WHERE league IN ({ph}) AND home_score IS NOT NULL AND away_score IS NOT NULL'''
    out = defaultdict(list)
    for lg, d, h, a, hs, as_ in conn.execute(q, leagues):
        out[lg].append((d, h, a, int(hs), int(as_)))
    return out


def build_name_map(fd_rows, db_rows):
    """同联赛 + 同日(±容差) + 同比分 → 队名投票映射

    同时返回 date_fix: (fd日期, 英文主, 英文客) → 本库日期。
    football-data 用英国当地日, 本库用体彩日(北京时间), 凌晨场会差 1 天;
    若沿用 fd 日期, 预测当天同轮凌晨开赛的比赛会被当成"已结束"而混入滚动窗口,
    因此对齐到本库日期。

    返回 (mapping{en: cn}, stats, date_fix)
    """
    idx = defaultdict(list)
    for d, h, a, hs, as_ in db_rows:
        idx[(hs, as_)].append((datetime.date.fromisoformat(d), h, a))
    votes = defaultdict(Counter)
    date_fix = {}
    paired = 0
    for r in fd_rows:
        cands = [c for c in idx.get((r['hs'], r['as_']), ())
                 if abs((c[0] - r['date']).days) <= DATE_TOL]
        exact = [c for c in cands if c[0] == r['date']]
        # 只接受唯一候选: 同轮多场同比分会让投票指向多个队名, 必须排除
        if len(cands) == 1:
            pick = cands[0]
        elif len(exact) == 1:
            pick = exact[0]
        else:
            continue
        votes[r['h']][pick[1]] += 1
        votes[r['a']][pick[2]] += 1
        date_fix[(r['date'].isoformat(), r['h'], r['a'])] = pick[0].isoformat()
        paired += 1

    mapping, stats = {}, {'paired': paired, 'ambiguous': 0, 'conflict': 0}
    for en, cnt in votes.items():
        total = sum(cnt.values())
        cn, top = cnt.most_common(1)[0]
        if top >= MIN_VOTES and top / total >= MIN_SHARE:
            mapping[en] = cn
        elif top >= MIN_VOTES:
            stats['ambiguous'] += 1

    # 一对一冲突: 多个英文名落到同一中文名 → 保留票高者
    conflicted = set()
    by_cn = defaultdict(list)
    for en, cn in mapping.items():
        by_cn[cn].append((sum(votes[en].values()), en))
    for cn, lst in by_cn.items():
        if len(lst) > 1:
            lst.sort(reverse=True)
            for _, en in lst[1:]:
                mapping.pop(en, None)
                conflicted.add(en)
                stats['conflict'] += 1

    unmapped = []
    names = {r[key] for r in fd_rows for key in ('h', 'a')}
    for en in sorted(names - set(mapping)):
        cnt = votes.get(en, Counter())
        total = sum(cnt.values())
        cn, top = cnt.most_common(1)[0] if cnt else (None, 0)
        if en in conflicted:
            reason = 'conflict'
        elif not cnt:
            reason = 'no_paired_history'
        elif top < MIN_VOTES:
            reason = 'insufficient_votes'
        else:
            reason = 'ambiguous'
        unmapped.append({
            'team': en, 'reason': reason, 'votes': dict(cnt),
            'top_team': cn, 'top_votes': top, 'total_votes': total,
            'top_share': round(top / total, 4) if total else 0.0,
        })
    stats['unmapped'] = unmapped
    return mapping, stats, date_fix


def connect_ro(path):
    from storage.sqlite import connect as _connect
    return _connect(path, read_only=True)


def print_mapping_gate(issues):
    labels = {
        'no_paired_history': '没有可配对的历史比赛',
        'insufficient_votes': '最高票数不足',
        'ambiguous': '最高票占比不足',
        'conflict': '一对一冲突落选',
    }
    for issue in issues:
        print(f'       门禁失败 {issue["team"]}: {labels[issue["reason"]]}; '
              f'最高票 {issue["top_votes"]}/{issue["total_votes"]}'
              f' ({issue["top_share"]:.1%}) -> {issue["top_team"]}')


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('--db', default=DEFAULT_DB)
    ap.add_argument('--cache', default=DEFAULT_CACHE)
    ap.add_argument('--seasons', nargs='*', default=['2223', '2324', '2425', '2526', '2627'])
    ap.add_argument('--codes', nargs='*', default=list(LEAGUE_MAP))
    ap.add_argument('--dry-run', action='store_true')
    ap.add_argument('--no-backup', action='store_true')
    ap.add_argument('--allow-incomplete-mapping', action='store_true',
                    help='显式允许未映射队名导致的部分覆盖；默认拒绝写库')
    args = ap.parse_args(argv)

    if not os.path.exists(args.db):
        raise SystemExit(f'数据库不存在: {args.db}')
    seasons = sorted(args.seasons)
    train = set(seasons[:-1]) or set(seasons)
    print(f'[team_xg] 库={args.db}')
    print(f'[team_xg] 赛季={seasons} 训练季={sorted(train)}')

    from storage.sqlite import connect as _connect
    # 门禁判定阶段始终只读 (写连接会切 WAL 改写库头, 门禁失败时也造成文件变更)
    conn = connect_ro(args.db)
    has_history = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='historical_matches'"
    ).fetchone()
    if not has_history:
        print('[team_xg] 门禁失败: 数据库缺少 historical_matches，请先完成历史构建')
        conn.close()
        return 2

    db_leagues = [r[0] for r in conn.execute(
        'SELECT DISTINCT league FROM historical_matches WHERE league IS NOT NULL')]
    codes = [c for c in args.codes if LEAGUE_MAP[c] in db_leagues]
    if not codes:
        print('[team_xg] 门禁失败: 请求的联赛不在 historical_matches 中')
        conn.close()
        return 2
    print(f'[team_xg] 本库命中联赛: {[LEAGUE_MAP[c] for c in codes]}')

    # 1) 取数 (最新赛季强制刷新, 其余走缓存)
    all_rows = []
    for code in codes:
        for s in seasons:
            try:
                rows = parse_csv(fetch_csv(code, s, args.cache, force=(s == seasons[-1])),
                                 code, s)
            except Exception as e:
                print(f'  ⚠️ {code} {s} 取数失败: {str(e)[:70]}')
                continue
            all_rows.extend(rows)
            print(f'  {LEAGUE_MAP[code]:<4}{s}: {len(rows):>4} 场')
    print(f'[team_xg] 可用场次合计 {len(all_rows)}')

    # 2) 射门 → xG 模型 + 逐联赛水平校准
    a, b = fit_shot_model(all_rows, train)
    print(f'[team_xg] 射门模型: xG = {a:.4f}*射正 + {b:.4f}*非射正')
    scale = {}
    for code in codes:
        rs = [r for r in all_rows if r['code'] == code and r['season'] in train]
        if not rs:
            continue
        g = sum(r['hs'] + r['as_'] for r in rs) / (2 * len(rs))
        xg_sum = 0.0
        for r in rs:
            hx, ax = shot_xg(r, a, b)
            xg_sum += hx + ax
        x = xg_sum / (2 * len(rs))
        scale[code] = g / x if x > 0 else 1.0
    print('[team_xg] 水平校准: ' + ', '.join(
        f'{LEAGUE_MAP[c]}={scale[c]:.4f}' for c in codes if c in scale))

    # 3) 队名映射
    db_matches = load_db_matches(conn, [LEAGUE_MAP[c] for c in codes])
    total_map, date_fix_all, mapping_issues = {}, {}, []
    for code in codes:
        lg = LEAGUE_MAP[code]
        fd_lg = [r for r in all_rows if r['code'] == code]
        m, st, fix = build_name_map(fd_lg, db_matches.get(lg, []))
        date_fix_all.update(fix)
        dup = {v: k for k, v in m.items()}
        total_map[code] = m
        missing = sorted({r[k] for r in fd_lg for k in ('h', 'a')} - set(m))
        print(f'  {lg:<4} 队名 {len(m):>3} 个 (配对场次 {st["paired"]}, '
              f'歧义 {st["ambiguous"]}, 冲突 {st["conflict"]}, 中文去重 {len(dup)})')
        if missing:
            print(f'       未映射({len(missing)}): {", ".join(missing[:12])}'
                  + (' ...' if len(missing) > 12 else ''))
            print_mapping_gate(st['unmapped'])
            mapping_issues.extend(
                dict(issue, league=lg) for issue in st['unmapped'])

    if mapping_issues and not args.allow_incomplete_mapping:
        print(f'[team_xg] 映射门禁失败: {len(mapping_issues)} 个队名未映射，未写库。'
              '请补足历史数据后重试，或显式使用 --allow-incomplete-mapping。')
        conn.close()
        return 2
    if mapping_issues:
        print(f'[team_xg] 已显式放行 {len(mapping_issues)} 个未映射队名，'
              'fd_shot 将只覆盖可映射比赛。')

    # 4) 组装行 + 落库
    now = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    payload, per_lg = [], Counter()
    for r in all_rows:
        m = total_map.get(r['code'], {})
        h, aw = m.get(r['h']), m.get(r['a'])
        if not h or not aw:
            continue
        sc = scale.get(r['code'], 1.0)
        hx, ax = shot_xg(r, a, b)
        hx, ax = hx * sc, ax * sc
        fd_date = r['date'].isoformat()
        dt = date_fix_all.get((fd_date, r['h'], r['a']), fd_date)
        payload.append((
            h, aw, dt, LEAGUE_MAP[r['code']],
            round(BLEND_W * hx + (1 - BLEND_W) * r['hs'], 4),
            round(BLEND_W * ax + (1 - BLEND_W) * r['as_'], 4),
            r['hs'], r['as_'], None, None, 1,
            r['hsh'], r['ash'], r['hst'], r['ast'],
            round(hx, 4), round(ax, 4), 'fd_shot', now))
        per_lg[LEAGUE_MAP[r['code']]] += 1

    print(f'[team_xg] 待写入 {len(payload)} 行')
    for lg in sorted(per_lg):
        print(f'    {lg}: {per_lg[lg]}')

    # 覆盖率: 本库已完赛场次有多少能被 team_xg 覆盖
    covered = {(p[2], p[0], p[1]) for p in payload}
    for lg, rows in db_matches.items():
        if not rows:
            continue
        cov = sum(1 for d, h, a, _, _ in rows if (d, h, a) in covered)
        print(f'    覆盖 {lg}: {cov}/{len(rows)} = {cov / len(rows):.1%}')

    if args.dry_run:
        print('[team_xg] --dry-run, 未写库')
        conn.close()
        return 0

    # 门禁通过后才开写连接 (dry-run 保持只读)
    conn.close()
    conn = connect_ro(args.db) if args.dry_run else _connect(args.db)
    conn.executescript(DDL)
    conn.commit()

    if not args.no_backup:
        bak = args.db + '.bak'
        shutil.copy2(args.db, bak)
        print(f'[team_xg] 已备份 → {bak}')

    with conn:
        # 保护非 fd_shot 来源的行
        keep = {(r[0], r[1], r[2]) for r in conn.execute(
            "SELECT match_date, home_team, away_team FROM team_xg "
            "WHERE source IS NOT NULL AND source != 'fd_shot'")}
        conn.execute("DELETE FROM team_xg WHERE source = 'fd_shot' OR source IS NULL")
        new_rows = [p for p in payload if (p[2], p[0], p[1]) not in keep]
        conn.executemany('''INSERT OR REPLACE INTO team_xg
            (home_team, away_team, match_date, league, home_xg, away_xg,
             home_goals, away_goals, home_ppda, away_ppda, is_result,
             home_shots, away_shots, home_sot, away_sot, home_xg_shot, away_xg_shot,
             source, updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''', new_rows)

    n_total = conn.execute('SELECT COUNT(*) FROM team_xg').fetchone()[0]
    n_fd = conn.execute("SELECT COUNT(*) FROM team_xg WHERE source='fd_shot'").fetchone()[0]
    dmin, dmax = conn.execute('SELECT MIN(match_date), MAX(match_date) FROM team_xg').fetchone()
    print(f'[team_xg] 写入完成: fd_shot {n_fd} 行, 表内合计 {n_total} 行, 日期 {dmin} ~ {dmax}')
    conn.close()
    return 0


if __name__ == '__main__':
    sys.exit(main())

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""build_xg_nowscore.py — 用 nowscore 技术统计为欧冠/欧罗巴补射门代理 xG

背景
----
Sofascore/FBref/FotMob 均不可用, football-data 只覆盖各国联赛。nowscore 的
`https://live.nowscore.com/Count2/{mid}cn.html` 提供逐场射门/射正, 可换算 xG。

口径 (与 build_team_xg.py 的 P3 保持一致)
----------------------------------------
1) 射门→进球: 复用 build_team_xg 的 OLS (xG = a*射正 + b*非射正), 用
   football-data 五大联赛(CACHE 内赛季)训练, 不在欧战数据上自拟合(避免泄漏)。
2) 水平校准: 每个赛事用 --fit-before 之前的比赛, scale = mean(进球)/mean(射门xG)。
3) 入库 home_xg/away_xg = 0.5*校准后射门xG + 0.5*实际进球, source='ns_shot'。
   生产端把 'ns_shot' 与 'fd_shot' 同等视为射门代理(不放开 cv/星级)。
4) 幂等: 先删 source='ns_shot' 再整批写入; 不动其它来源。

配对: nowscore 赛季 JS 与 historical_matches 按「比分 + 日期±1天 + 队名相容」
唯一匹配; 同轮多场同比分且日期相同 → 丢弃, 不猜。

用法:
  python scripts/build_xg_nowscore.py --leagues 欧冠 欧罗巴
  python scripts/build_xg_nowscore.py --leagues 欧冠 --dry-run
"""
import argparse
import ast
import datetime
import os
import re
import shutil
import sqlite3
import sys
import threading
import time
from collections import Counter

import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'scripts'))

from build_team_xg import (DEFAULT_CACHE, DEFAULT_DB,  # noqa: E402
                           fetch_csv, fit_shot_model, parse_csv, shot_xg)

HDR = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                     '(KHTML, like Gecko) Chrome/124.0 Safari/537.36',
       'Referer': 'https://live.nowscore.com/'}
SEASON_JS = 'https://info.nowscore.com/jsData/matchResult/{season}/{code}.js'
COUNT_URL = 'https://live.nowscore.com/Count2/{mid}cn.html'
COMP = {'欧冠': 'c103', '欧罗巴': 'c113'}
BLEND_W = 0.5
# 欧战凌晨场在体彩按「销售日」记为前一天, 队名复核已足够严格, 容差放到 2 天
DATE_TOL = 2
NS_CACHE = os.path.join(ROOT, 'outputs', 'ns_cache')

_lock = threading.Lock()
_last = [0.0]


def paced_get(url, cache_dir=None, interval=0.6, retries=3):
    """带磁盘缓存 + 全局限流的 GET; 返回文本或 None"""
    if cache_dir:
        os.makedirs(cache_dir, exist_ok=True)
        p = os.path.join(cache_dir, re.sub(r'[^0-9A-Za-z]+', '_', url)[-80:] + '.html')
        if os.path.exists(p) and os.path.getsize(p) > 200:
            with open(p, 'r', encoding='utf-8', errors='replace') as f:
                return f.read()
    for i in range(retries):
        with _lock:
            gap = time.time() - _last[0]
            if gap < interval:
                time.sleep(interval - gap)
            _last[0] = time.time()
        try:
            r = requests.get(url, headers=HDR, timeout=25)
            if r.status_code == 200:
                txt = r.text
                if cache_dir and len(txt) > 200:
                    with open(p, 'w', encoding='utf-8') as f:
                        f.write(txt)
                return txt
            if r.status_code in (403, 429):
                time.sleep(20)
        except requests.RequestException:
            time.sleep(1.5 * (i + 1))
    return None


def _array_at(js, start):
    """从 start 起找到第一个 [...] 数组字面量并 literal_eval"""
    i = js.find('[', start)
    if i < 0:
        return None
    depth, j = 0, i
    in_q = None
    while j < len(js):
        ch = js[j]
        if in_q:
            if ch == '\\':
                j += 2
                continue
            if ch == in_q:
                in_q = None
        elif ch in ('"', "'"):
            in_q = ch
        elif ch == '[':
            depth += 1
        elif ch == ']':
            depth -= 1
            if depth == 0:
                break
        j += 1
    raw = js[i:j + 1]
    raw = re.sub(r'\bnull\b', 'None', raw)
    raw = re.sub(r'\btrue\b', 'True', raw, flags=re.I)
    raw = re.sub(r'\bfalse\b', 'False', raw, flags=re.I)
    # 未开赛的场次存在空洞元素 (JS 的 [, ,]) → 补成 None 才能 literal_eval
    for _ in range(3):
        raw = re.sub(r',(\s*),', r',\1None,', raw)
        raw = re.sub(r'\[(\s*),', r'[\1None,', raw)
        raw = re.sub(r',(\s*)\]', r',\1None]', raw)
    try:
        return ast.literal_eval(raw)
    except (ValueError, SyntaxError):
        return None


def load_season(code, season):
    """赛季 JS -> [(mid, date, home, away, hs, as_)]"""
    js = paced_get(SEASON_JS.format(season=season, code=code))
    if not js:
        print(f'  ⚠️ 赛季文件取不到: {season} {code}')
        return []
    teams = []
    m = re.search(r'var\s+arrTeam\s*=', js)
    if m:
        teams = _array_at(js, m.end()) or []
    tid = {}
    for t in teams:
        if isinstance(t, (list, tuple)) and len(t) >= 2:
            tid[int(t[0])] = str(t[1])
    out = []
    for m in re.finditer(r'jh\["[^"]+"\]\s*=', js):
        arr = _array_at(js, m.end())
        if not arr:
            continue
        for rec in arr:
            try:
                mid = int(rec[0])
                d = str(rec[3])[:10]
                hs, as_ = str(rec[6]).split('-')
                out.append((mid, d, tid.get(int(rec[4]), ''), tid.get(int(rec[5]), ''),
                            int(hs), int(as_)))
            except (TypeError, ValueError, IndexError, KeyError):
                continue
    return out


def parse_counts(html):
    """Count2 页面 -> (shots_h, sot_h, shots_a, sot_a); 单侧缺失或非法时返回 None。"""
    blocks = re.findall(r'<table[^>]*piTable[^>]*>(.*?)</table>', html, re.S | re.I)
    if len(blocks) < 2:
        return None
    res = []
    for b in blocks[:2]:
        # 主队表个别“关键事件”单元格也用 tcol2，按整表列属性数量判定主表前缀。
        col = ('tcol2' if len(re.findall(r'\btcol2\s*=', b))
               > len(re.findall(r'\btcol\s*=', b)) else 'tcol')
        s = sum(int(x) for x in re.findall(rf'{col}="3"[^>]*>\s*(\d+)\s*<', b))
        t = sum(int(x) for x in re.findall(rf'{col}="4"[^>]*>\s*(\d+)\s*<', b))
        rows = len(re.findall(rf'{col}="0"', b))
        res.append((s, t, rows))
    if any(rows == 0 for _s, _t, rows in res):
        return None
    if res[0][0] == 0 and res[1][0] == 0:
        return None
    if res[0][1] > res[0][0] or res[1][1] > res[1][0]:
        return None
    return res[0][0], res[0][1], res[1][0], res[1][1]


def calibration_scale(payload, fit_before):
    """仅用截止日前样本计算水平校准；无历史样本时拒绝拟合。"""
    fit = [p for p in payload if p[0] < fit_before]
    if not fit:
        return None
    g = sum(p[3] + p[4] for p in fit) / (2 * len(fit))
    x = sum(p[5] + p[6] for p in fit) / (2 * len(fit))
    return g / x if x > 0 else 1.0


def name_ok(a, b):
    if not a or not b:
        return False
    if a == b:
        return True
    return (a in b) or (b in a) or (len(set(a) & set(b)) >= 3 and min(len(a), len(b)) >= 3)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--leagues', nargs='*', default=['欧冠', '欧罗巴'])
    ap.add_argument('--seasons', nargs='*',
                    default=['2022-2023', '2023-2024', '2024-2025', '2025-2026', '2026-2027'])
    ap.add_argument('--db', default=DEFAULT_DB)
    ap.add_argument('--cache', default=DEFAULT_CACHE)
    ap.add_argument('--fit-before', default='2025-07-01')
    ap.add_argument('--dry-run', action='store_true')
    ap.add_argument('--no-backup', action='store_true')
    args = ap.parse_args()

    from storage.sqlite import connect as _connect
    conn = _connect(args.db, read_only=args.dry_run)
    done = {}

    # 1) 射门模型: 五大联赛训练, 不在欧战自拟合
    train_codes = ['E0', 'D1', 'I1', 'SP1', 'F1']
    fd = []
    for code in train_codes:
        for s in ('2223', '2324', '2425', '2526'):
            try:
                fd.extend(parse_csv(fetch_csv(code, s, args.cache, force=False), code, s))
            except Exception as e:
                print(f'  ⚠️ 训练数据 {code}{s} 取不到: {str(e)[:60]}')
    if not fd:
        raise SystemExit('射门模型训练集为空')
    a, b = fit_shot_model(fd, {'2223', '2324', '2425', '2526'})
    print(f'[ns_xg] 射门模型: xG = {a:.4f}*射正 + {b:.4f}*非射正 (训练 {len(fd)} 场)')

    for lg in args.leagues:
        code = COMP.get(lg)
        if not code:
            print(f'  ⚠️ 未配置的赛事: {lg}')
            continue
        print(f'\n== {lg} ({code}) ==')
        ns = []
        for s in args.seasons:
            rows = load_season(code, s)
            print(f'  {s}: {len(rows)} 场')
            ns.extend(rows)

        db_rows = conn.execute(
            'SELECT match_date, home_team, away_team, home_score, away_score '
            'FROM historical_matches WHERE league=?', (lg,)).fetchall()
        idx, by_day = {}, {}
        for d, h, aw, hs, as_ in db_rows:
            rec = (datetime.date.fromisoformat(d), h, aw, hs, as_)
            idx.setdefault((hs, as_), []).append(rec)
            by_day.setdefault(rec[0], []).append(rec)
        print(f'  本库 {lg} 已完赛 {len(db_rows)} 场')

        matched, seen, miss = [], set(), Counter()
        for mid, d, h, aw, hs, as_ in ns:
            try:
                nd = datetime.date.fromisoformat(d)
            except ValueError:
                continue
            cands = [c for c in idx.get((hs, as_), ())
                     if abs((c[0] - nd).days) <= DATE_TOL]
            # 同轮多场同比分: 先按「双队名相容」收窄, 再要求唯一
            named = [c for c in cands if name_ok(h, c[1]) and name_ok(aw, c[2])]
            if len(named) == 1:
                pick = named[0]
            elif len(named) > 1:
                exact = [c for c in named if c[0] == nd]
                pick = exact[0] if len(exact) == 1 else None
            else:
                loose = [c for c in cands if name_ok(h, c[1]) or name_ok(aw, c[2])]
                pick = loose[0] if len(loose) == 1 else None
            if not pick:
                # 加时/点球或本库记法是 90 分钟比分 → 比分对不上; 改为「日期±N + 双队名」唯一
                around = [r for k in range(-DATE_TOL, DATE_TOL + 1)
                          for r in by_day.get(nd + datetime.timedelta(days=k), ())]
                byname = [r for r in around if name_ok(h, r[1]) and name_ok(aw, r[2])]
                if len(byname) == 1:
                    pick = byname[0]
                    miss['score_diff'] += 1
                else:
                    if cands:
                        miss['name'] += 1
                        if miss['name'] <= 6:
                            print(f'    · 无法定位 {d} ns[{h} vs {aw}] {hs}-{as_} 候选{len(cands)}场')
                    else:
                        miss['no_cand'] += 1
                        if d >= '2023-01-01' and miss['no_cand'] <= 6:
                            print(f'    · 无候选 {d} ns[{h} vs {aw}] {hs}-{as_}')
                    continue
            key = (pick[0].isoformat(), pick[1], pick[2])
            if key in seen:
                miss['dup'] += 1
                continue
            seen.add(key)
            matched.append((mid, key[0], pick[1], pick[2], pick[3], pick[4]))
        print(f'  配对成功 {len(matched)}/{len(db_rows)}  '
              f'(比分不一致但队名唯一 {miss["score_diff"]}, 无法定位 {miss["name"]}, '
              f'无候选 {miss["no_cand"]}, 重复 {miss["dup"]})')

        payload, no_stat = [], 0
        for mid, d, h, aw, hs, as_ in matched:
            html = paced_get(COUNT_URL.format(mid=mid), NS_CACHE)
            c = parse_counts(html) if html else None
            if not c:
                no_stat += 1
                continue
            sh, th, sa, ta = c
            hx, ax = shot_xg({'hst': th, 'hsh': sh, 'ast': ta, 'ash': sa}, a, b)
            payload.append((d, h, aw, hs, as_, hx, ax, sh, th, sa, ta, mid))
        print(f'  技术统计可用 {len(payload)} 场, 缺失 {no_stat} 场')

        if not payload:
            continue
        sc = calibration_scale(payload, args.fit_before)
        if sc is None:
            print(f'  ⚠️ {args.fit_before} 之前无可校准样本, 跳过 {lg} (不回退使用后续数据)')
            continue
        fit_n = sum(1 for p in payload if p[0] < args.fit_before)
        print(f'  水平校准 scale={sc:.4f} (拟合 {fit_n} 场, 严格早于 {args.fit_before})')

        now = time.strftime('%Y-%m-%d %H:%M:%S')
        rows = []
        for d, h, aw, hs, as_, hx, ax, sh, th, sa, ta, mid in payload:
            hx, ax = hx * sc, ax * sc
            rows.append((h, aw, d, lg,
                         round(BLEND_W * hx + (1 - BLEND_W) * hs, 4),
                         round(BLEND_W * ax + (1 - BLEND_W) * as_, 4),
                         hs, as_, None, None, 1, sh, sa, th, ta,
                         round(hx, 4), round(ax, 4), 'ns_shot', now))
        done[lg] = len(rows)
        if args.dry_run:
            continue
        with conn:
            conn.execute("DELETE FROM team_xg WHERE source='ns_shot' AND league=?", (lg,))
            conn.executemany(
                'INSERT OR REPLACE INTO team_xg(home_team, away_team, match_date, league, '
                'home_xg, away_xg, home_goals, away_goals, home_ppda, away_ppda, is_result, '
                'home_shots, away_shots, home_sot, away_sot, home_xg_shot, away_xg_shot, '
                'source, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', rows)

    if not args.dry_run:
        if not args.no_backup:
            shutil.copy2(args.db, args.db + '.bak')
        cov = {}
        for lg in done:
            n_db = conn.execute('SELECT COUNT(*) FROM historical_matches WHERE league=?',
                                (lg,)).fetchone()[0]
            n_xg = conn.execute("SELECT COUNT(*) FROM team_xg WHERE source='ns_shot' AND league=?",
                                (lg,)).fetchone()[0]
            cov[lg] = (n_xg, n_db)
        print('\n[ns_xg] 写入 ' + ', '.join(f'{k}:{v}' for k, v in done.items()))
        for lg, (x, n) in cov.items():
            print(f'    覆盖 {lg}: {x}/{n} = {x / n:.1%}' if n else f'    覆盖 {lg}: {x}/0')
    else:
        print('\n[ns_xg] --dry-run, 未写库 ' + str(done))
    conn.close()


if __name__ == '__main__':
    main()

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""规则离线消融 → 增益门控统计 (只读, 不自动改生产)

数据: predictions/pred_snapshots.db star_snapshots (埋点阶段) +
      predictions/historical_odds.db 已结算比分 (主) +
      predictions/regression.db verify_history 已结算比分 (补最近场次, 消除结算滞后)
口径:
  gain = loss(规则前) - loss(规则后); 正=规则有帮助, 负=规则有害。
  HAD 阶段用 Brier, λ 阶段用 Poisson(总进球) NLL; 配对 bootstrap 95%CI;
  分年一致性计入门控 (正增益年份需过半)。
判定:
  复用 engine.rule_gates (n>=1000, gain>0, CI 不跨0, 分年过半)。
  --emit 才写统计文件; 默认不写、不接线。

用法:
  python scripts/rule_ablation.py
  python scripts/rule_ablation.py --json
  python scripts/rule_ablation.py --emit outputs/rule_gate_stats.json
"""
import argparse
import json
import math
import os
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from engine.rule_gates import RULES, decide  # noqa: E402
from verification.db_utils import latest_verified_history_filter  # noqa: E402
from verification.metrics import _valid, paired_bootstrap  # noqa: E402
from verification.paths import DB_PATH as VERIFY_DB  # noqa: E402
from storage.sqlite import connect_uri

SNAP_DB = os.path.join(ROOT, 'predictions', 'pred_snapshots.db')
HIST_DB = os.path.join(ROOT, 'predictions', 'historical_odds.db')
OUT_IDS = {'H': 0, 'D': 1, 'A': 2}
TG_KMAX = 12


def _connect(path, table):
    if not os.path.isfile(path):
        return None, f'库不存在: {path}'
    conn = connect_uri(Path(path).resolve().as_uri() + '?mode=ro')
    conn.row_factory = sqlite3.Row
    names = {r['name'] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    if table not in names:
        conn.close()
        return None, f'缺少表 {table}: {path}'
    return conn, None


def _load_results():
    conn, err = _connect(HIST_DB, 'historical_matches')
    if err:
        return None, err
    try:
        rows = conn.execute(
            'SELECT match_date, sp_match_num, home_team, away_team, result, '
            'home_score, away_score FROM historical_matches '
            "WHERE result IN ('H','D','A') "
            'AND home_score IS NOT NULL AND away_score IS NOT NULL').fetchall()
    finally:
        conn.close()
    out = {}
    for r in rows:
        home = (r['home_team'] or '').strip()
        away = (r['away_team'] or '').strip()
        val = {'idx': OUT_IDS[r['result']],
               'total': int(r['home_score']) + int(r['away_score'])}
        out[(r['match_date'], home, away)] = val
        if r['sp_match_num']:
            out[(r['match_date'], str(r['sp_match_num']).strip())] = val
    _merge_verify_results(out)
    return out, None


def _merge_verify_results(out):
    """补 verify_history 已结算比分 (只填空缺, 历史库优先)。

    最近场次在历史库尚未落地时, 这里可提前提供赛果; 按 (日期, 场次) 与
    (日期, 主队, 客队) 双键补齐, 已存在则不改写。
    """
    if not os.path.isfile(VERIFY_DB):
        return 0
    conn = connect_uri(Path(VERIFY_DB).resolve().as_uri() + '?mode=ro')
    conn.row_factory = sqlite3.Row
    try:
        names = {r['name'] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if not {'verify_history', 'verify_stats'}.issubset(names):
            return 0
        rows = conn.execute(
            'SELECT match_date, match_key, home, away, home_score, away_score '
            'FROM verify_history '
            'WHERE home_score IS NOT NULL AND away_score IS NOT NULL AND '
            + latest_verified_history_filter()).fetchall()
    finally:
        conn.close()
    added = 0
    for r in rows:
        h, a = int(r['home_score']), int(r['away_score'])
        val = {'idx': 0 if h > a else (1 if h == a else 2), 'total': h + a}
        keys = [(r['match_date'], (r['home'] or '').strip(),
                 (r['away'] or '').strip()),
                (r['match_date'], str(r['match_key'] or '').strip())]
        for k in keys:
            if k not in out:
                out[k] = val
                added += 1
    return added


def _load_snapshots():
    conn, err = _connect(SNAP_DB, 'star_snapshots')
    if err:
        return None, err
    try:
        rows = conn.execute(
            "SELECT id, match_date, match_key, home, away, star_inputs "
            "FROM star_snapshots WHERE market='HAD' AND star_inputs IS NOT NULL "
            'ORDER BY id').fetchall()
    finally:
        conn.close()
    latest = {}
    for r in rows:
        latest[(r['match_date'], r['match_key'])] = r
    return list(latest.values()), None


def _vec3(v):
    p = _valid(v)
    return p if p is not None and len(p) == 3 else None


def _vec2(v):
    if not isinstance(v, (list, tuple)) or len(v) != 2:
        return None
    try:
        return float(v[0]), float(v[1])
    except (TypeError, ValueError):
        return None


def _poisson_pmf(lam):
    ps = [math.exp(-lam) * lam ** k / math.factorial(k)
          for k in range(TG_KMAX)]
    ps.append(max(0.0, 1.0 - sum(ps)))
    return ps


def _tg_nll(lam_total, goals):
    return -math.log(max(_poisson_pmf(lam_total)[min(goals, TG_KMAX)], 1e-12))


def _brier(p, y):
    return sum((p[i] - (1.0 if i == y else 0.0)) ** 2 for i in range(len(p)))


def _entry(name, losses, years, metric):
    n = len(losses)
    if not n:
        return None
    mean, lo, hi = paired_bootstrap(losses)
    fold_pos = fold_n = 0
    for y in sorted(set(years)):
        vals = [d for d, fy in zip(losses, years) if fy == y]
        if vals:
            fold_n += 1
            if sum(vals) / len(vals) > 0:
                fold_pos += 1
    return {
        'rule': name, 'metric': metric, 'n': n,
        'gain': round(mean, 6) if mean is not None else None,
        'ci_low': round(lo, 6) if lo is not None else None,
        'ci_high': round(hi, 6) if hi is not None else None,
        'folds_n': fold_n, 'folds_positive': fold_pos,
    }


def ablate(snapshots, results):
    """返回 {rule: entry}; 只包含有埋点且能配对已结算的规则。"""
    wdl = {'draw_calib': ('had_draw_calib_in', 'had_draw_calib_out', 'brier'),
           'market_anchor': ('had_model_pre_anchor', 'had_probs', 'brier')}
    tg = {'ttg_bias': ('had_lambda_pre_ttg', 'had_lambda_post_ttg'),
          'online_goal_bias': ('had_lambda_post_ttg', 'had_lambda_after_bias')}
    losses = {k: [] for k in list(wdl) + list(tg)}
    years = {k: [] for k in losses}
    seen = {k: 0 for k in losses}
    for r in snapshots:
        try:
            d = json.loads(r['star_inputs'])
        except (TypeError, ValueError):
            continue
        res = results.get((r['match_date'], (r['home'] or '').strip(),
                           (r['away'] or '').strip()))
        if res is None:
            res = results.get((r['match_date'], str(r['match_key'] or '').strip()))
        if not res:
            continue
        y = res['idx']
        year = str(r['match_date'])[:4]
        for name, (ka, kb, metric) in wdl.items():
            a, b = _vec3(d.get(ka)), _vec3(d.get(kb))
            if a is None or b is None:
                continue
            seen[name] += 1
            losses[name].append(_brier(a, y) - _brier(b, y))
            years[name].append(year)
        for name, (ka, kb) in tg.items():
            a, b = _vec2(d.get(ka)), _vec2(d.get(kb))
            if a is None or b is None:
                continue
            seen[name] += 1
            la, lb = a[0] + a[1], b[0] + b[1]
            losses[name].append(_tg_nll(la, res['total'])
                                - _tg_nll(lb, res['total']))
            years[name].append(year)
    out = {}
    for name in losses:
        metric = wdl[name][2] if name in wdl else 'poisson_nll'
        e = _entry(name, losses[name], years[name], metric)
        if e:
            e['pairs_seen'] = seen[name]
            out[name] = e
    return out


def ablate_hhad(hits):
    """HHAD 方向类规则的 gain; hits: {(market,date,key): {p,y,hcp,hit}}。

    可靠性降权改的是概率 → Brier; 让平覆盖只改方向 → 逐场 0/1 命中损失。
    只包含两侧都有数据且 handicap 一致的配对; 无 pre/post 埋点的 Step11 不在此列。
    """
    pairs = {'hhad_reliability_pull': ('HHAD', 'HHAD_NOPULL', 'brier'),
             'hhad_draw_coverage': ('HHAD', 'HHAD_ARGMAX', 'hit')}
    out = {}
    for name, (on_mkt, off_mkt, kind) in pairs.items():
        losses, years, seen = [], [], 0
        keys = {(d, k) for (m, d, k) in hits if m == on_mkt}
        keys &= {(d, k) for (m, d, k) in hits if m == off_mkt}
        for d, k in sorted(keys):
            a = hits[(on_mkt, d, k)]
            b = hits[(off_mkt, d, k)]
            if (a['hcp'] is not None and b['hcp'] is not None
                    and a['hcp'] != b['hcp']):
                continue
            seen += 1
            if kind == 'brier':
                if a['y'] != b['y']:
                    continue
                dloss = _brier(b['p'], a['y']) - _brier(a['p'], a['y'])
            else:
                dloss = float(a['hit']) - float(b['hit'])
            losses.append(dloss)
            years.append(str(d)[:4])
        e = _entry(name, losses, years, kind)
        if e:
            e['pairs_seen'] = seen
            out[name] = e
    return out


def _load_hhad_hits():
    conn, err = _connect(SNAP_DB, 'pred_snapshots')
    if err:
        return None, err
    labels = ('让胜', '让平', '让负')
    idx = {'让胜': 0, '让平': 1, '让负': 2,
           '受让胜': 0, '受让平': 1, '受让负': 2}
    try:
        rows = conn.execute(
            "SELECT match_date, match_key, market, probs, actual, hit "
            "FROM pred_snapshots WHERE market IN "
            "('HHAD','HHAD_NOPULL','HHAD_ARGMAX') "
            'AND hit IS NOT NULL AND probs IS NOT NULL').fetchall()
    finally:
        conn.close()
    out = {}
    for r in rows:
        try:
            d = json.loads(r['probs'])
        except (TypeError, ValueError):
            continue
        p = _vec3([d.get(k) for k in labels])
        y = idx.get((r['actual'] or '').strip())
        if p is None or y is None:
            continue
        out[(r['market'], r['match_date'], str(r['match_key']).strip())] = {
            'p': p, 'y': y, 'hcp': d.get('_handicap'),
            'hit': int(r['hit'])}
    return out, None


def _fmt(entry):
    ci = ('n/a' if entry.get('ci_low') is None else
          f"[{entry['ci_low']:+.5f},{entry['ci_high']:+.5f}]")
    return (f"n={entry['n']} gain={entry['gain']:+.5f} CI{ci} "
            f"分年正增益 {entry['folds_positive']}/{entry['folds_n']}")


def main():
    ap = argparse.ArgumentParser(description='规则离线消融与增益门控 (只读)')
    ap.add_argument('--emit', default=None,
                    help='写入门控统计 JSON 的路径 (默认不写)')
    ap.add_argument('--json', action='store_true')
    ap.add_argument('--min-n', type=int, default=None,
                    help='覆盖门控最小样本 (默认前向规则 200)')
    args = ap.parse_args()

    results, err = _load_results()
    if err:
        print(f'[错误] {err}')
        return 1
    snaps, err = _load_snapshots()
    if err:
        print(f'[错误] {err}')
        return 1
    stats = ablate(snaps, results)
    hh, herr = _load_hhad_hits()
    if herr:
        print(f'[提示] HHAD 消融不可用: {herr}')
    elif hh:
        stats.update(ablate_hhad(hh))
    gates = decide(stats) if args.min_n is None else decide(stats, min_n=args.min_n)
    report = {'generated_at': datetime.now().isoformat(timespec='seconds'),
              'source': 'pred_snapshots.star_snapshots + historical_odds',
              'rules': stats, 'gates': gates,
              'uninstrumented': [k for k in RULES if k not in stats]}

    if args.emit:
        os.makedirs(os.path.dirname(os.path.abspath(args.emit)), exist_ok=True)
        with open(args.emit, 'w', encoding='utf-8') as f:
            json.dump(report, f, ensure_ascii=False, indent=1)
        print(f'[已写出] {args.emit}')

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=1))
        return 0

    print('=== 规则离线消融与增益门控 (只读) ===')
    for name in RULES:
        label = RULES[name]
        if name in stats:
            e = stats[name]
            g = gates[name]
            state = '可启用' if g['enabled'] else '停用/观察'
            print(f"[{name}] {label}: {state}")
            print(f"  {_fmt(e)}")
            if g['reason']:
                print(f"  门控: {g['reason']}")
        else:
            print(f"[{name}] {label}: 无埋点/无配对样本")
    print('  说明: 缺失统计保持现状; 生产接线需人工批准。')
    return 0


if __name__ == '__main__':
    sys.exit(main())

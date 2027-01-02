#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""HHAD 可靠性降权 → 对称先验收缩 影子评估 (只读, 不改生产)

现状: engine/hhad_pipeline.py 在可靠性 rel<0.5 时做"单侧削弱":
      argmax -= pull*0.8, 其余 += pull*0.4, pull=(1-rel)*0.15。
本脚本用 pred_snapshots 的 HHAD_NOPULL 行 (未降权概率, pre_swot 口径)
离线模拟"对称先验收缩" p' = (1-δ)p + δ·uniform, 与生产 HHAD 行配对比较:
  - 方向命中 (actual 为让胜/让平/让负)
  - 精确 McNemar

n<min-n 时只记录, 不给上线建议; 任何 δ 都不显著优于现状时维持现状。

用法:
  python scripts/shadow_hhad_shrink.py
  python scripts/shadow_hhad_shrink.py --min-n 50 --json
"""
import argparse
import json
import math
import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from verification.stats import _wilson_ci  # noqa: E402
from storage.sqlite import connect_uri

SNAP_DB = os.path.join(ROOT, 'predictions', 'pred_snapshots.db')
DIRS = ('让胜', '让平', '让负')
DELTAS = (0.0, 0.01, 0.02, 0.03, 0.05, 0.08)


def shrink(probs, delta, base=(1.0 / 3,) * 3):
    """对称先验收缩: 每项等量向均匀分布靠拢, 不偏向任何方向"""
    if not 0.0 <= delta <= 1.0:
        raise ValueError(delta)
    out = [(1.0 - delta) * float(p) + delta * float(b)
           for p, b in zip(probs, base)]
    s = sum(out)
    return [v / s for v in out] if s > 0 else out


def pick(probs):
    return DIRS[max(range(3), key=lambda i: probs[i])]


def _mcnemar_exact(b, c):
    n = b + c
    if n == 0:
        return None
    k = min(b, c)
    tail = sum(math.comb(n, i) for i in range(k + 1)) / (2 ** n)
    return min(1.0, 2 * tail)


def _load(conn):
    rows = conn.execute(
        "SELECT match_date, match_key, market, probs, pick, hit, actual "
        "FROM pred_snapshots WHERE market IN ('HHAD','HHAD_NOPULL')"
    ).fetchall()
    by_key = {}
    for r in rows:
        by_key.setdefault((r['match_date'], r['match_key']), {})[r['market']] = r
    out = []
    for (d, k), m in sorted(by_key.items()):
        prod, nopull = m.get('HHAD'), m.get('HHAD_NOPULL')
        if not prod or not nopull or not prod['actual'] or prod['hit'] is None:
            continue
        try:
            p = json.loads(nopull['probs'] or '{}')
            probs = [float(p[x]) for x in DIRS]
            pp = json.loads(prod['probs'] or '{}')
            prod_probs = [float(pp[x]) for x in DIRS]
        except (KeyError, TypeError, ValueError):
            continue
        out.append({
            'label': f'{d} {k}',
            'actual': prod['actual'],
            'prod_hit': bool(prod['hit']),
            'prod_probs': prod_probs,
            'nopull': probs,
        })
    return out


def _scores(probs_list, actuals):
    briers, rpss = [], []
    for p, actual in zip(probs_list, actuals):
        y = [1.0 if d == actual else 0.0 for d in DIRS]
        briers.append(sum((pi - yi) ** 2 for pi, yi in zip(p, y)))
        rpss.append(sum((sum(p[:i + 1]) - sum(y[:i + 1])) ** 2
                        for i in range(2)))
    n = len(briers)
    return (round(sum(briers) / n, 4) if n else None,
            round(sum(rpss) / n, 4) if n else None)


def evaluate(rows, delta):
    hits = [pick(shrink(r['nopull'], delta)) == r['actual'] for r in rows]
    brier, rps = _scores([shrink(r['nopull'], delta) for r in rows],
                         [r['actual'] for r in rows])
    a_only = sum(1 for r, h in zip(rows, hits) if r['prod_hit'] and not h)
    b_only = sum(1 for r, h in zip(rows, hits) if h and not r['prod_hit'])
    n = len(rows)
    a_hits = sum(1 for r in rows if r['prod_hit'])
    lo, hi = _wilson_ci(sum(hits), n) if n else (None, None)
    return {
        'delta': delta,
        'n': n,
        'prod_hits': a_hits,
        'cand_hits': sum(hits),
        'cand_rate': round(sum(hits) / n, 4) if n else None,
        'cand_ci': [round(lo, 4), round(hi, 4)] if n else None,
        'prod_only': a_only, 'cand_only': b_only,
        'mcnemar_p': (round(_mcnemar_exact(a_only, b_only), 4)
                      if (a_only + b_only) else None),
        'brier': brier,
        'rps': rps,
    }


def verdict(reports, min_n):
    if not reports:
        return '无可配对样本: 维持现状'
    n = reports[0]['n']
    if n < min_n:
        return f'样本不足 n={n}<{min_n}: 只记录, 不上线'
    best = max(reports, key=lambda r: (r['cand_hits'], -r['delta']))
    if best['cand_hits'] <= best['prod_hits']:
        return f'对称收缩未优于现状 (最佳δ={best["delta"]}): 维持现状'
    p = best['mcnemar_p']
    if p is not None and p < 0.05:
        return f'δ={best["delta"]} 显著优于现状 (p={p}), 仍需人工复核后灰度'
    return f'δ={best["delta"]} 数值略优但不显著 (p={p}): 维持现状'


def main(argv=None):
    ap = argparse.ArgumentParser(description='HHAD 对称收缩影子评估 (只读)')
    ap.add_argument('--min-n', type=int, default=50)
    ap.add_argument('--json', action='store_true')
    args = ap.parse_args(argv)

    if not os.path.isfile(SNAP_DB):
        print(f'库不存在: {SNAP_DB}')
        return 1
    conn = connect_uri(f'file:{SNAP_DB}?mode=ro')
    conn.row_factory = sqlite3.Row
    try:
        rows = _load(conn)
    finally:
        conn.close()

    reports = [evaluate(rows, d) for d in DELTAS]
    prod_brier, prod_rps = _scores([r['prod_probs'] for r in rows],
                                   [r['actual'] for r in rows])
    result = {'n': len(rows), 'min_n': args.min_n,
              'prod_brier': prod_brier, 'prod_rps': prod_rps,
              'reports': reports, 'verdict': verdict(reports, args.min_n),
              'note': '均匀先验的对称收缩保持排序不变(方向与δ=0一致), '
                      '只能改校准, 不能替代单侧降权的方向翻转'}
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    print(f'== HHAD 对称收缩 vs 现行降权 (n={len(rows)}) ==')
    print(f'  现状 Brier={prod_brier} RPS={prod_rps}')
    for r in reports:
        print(f"  δ={r['delta']:.2f}: 候选 {r['cand_hits']}/{r['n']}"
              f" CI{r['cand_ci']} | 现状 {r['prod_hits']}"
              f" | only 现状{r['prod_only']}/候选{r['cand_only']}"
              f" | p={r['mcnemar_p']} | Brier={r['brier']} RPS={r['rps']}")
    print(f"结论: {result['verdict']}")
    print(f"说明: {result['note']}")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

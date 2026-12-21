#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""影子 A/B 评估 (只读, 不改生产选场/概率)

对比:
  1. 旧四档参考 (guide_hit) vs PDF 主推 (primary_hit)
     —— 两者都不是当前方案 B 指南；仅作 verify_history 同场历史对照
  2. HHAD 现行(可靠性降权) vs HHAD_NOPULL 影子
     —— pred_snapshots 同一比赛同盘口的两个市场行
  3. (附) HHAD vs HHAD_ARGMAX —— 让平覆盖规则影子

判定口径:
  - 只在两侧都有有效命中(非 NULL)的同一批比赛上比较, 缺失不补 0。
  - 命中率附 Wilson 95% CI; 配对差异用精确 McNemar (discordant 对)。
  - 结论仅作上线参考: n<MIN_N 或 McNemar p>=0.05 时不给上线建议。

用法:
  python scripts/shadow_ab.py
  python scripts/shadow_ab.py --json
  python scripts/shadow_ab.py --min-n 50
"""
import argparse
import json
import math
import os
import sqlite3
import sys
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORKSPACE = os.environ.get('SPORTTERY_WORKSPACE') or ROOT
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from verification.db_utils import latest_verified_history_filter  # noqa: E402
from verification.paths import DB_PATH as REG_DB  # noqa: E402
from verification.stats import _wilson_ci, recompute_primary_hit  # noqa: E402

SNAP_DB = os.path.join(WORKSPACE, 'predictions', 'pred_snapshots.db')


def _connect(path, required):
    if not os.path.isfile(path):
        return None, f'库不存在: {path}'
    conn = sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True)
    conn.row_factory = sqlite3.Row
    tables = {r['name'] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    missing = [t for t in required if t not in tables]
    if missing:
        conn.close()
        return None, f'缺少表 {missing}: {path}'
    return conn, None


def _mcnemar_exact(b, c):
    """配对 discordant 对的精确双侧 McNemar p 值。"""
    n = b + c
    if n == 0:
        return None
    k = min(b, c)
    tail = sum(math.comb(n, i) for i in range(k + 1)) / (2 ** n)
    return min(1.0, 2 * tail)


def _pair_summary(pairs):
    """pairs: [(label, a_hit, b_hit)] -> 统计 dict (缺失对已在调用方剔除)"""
    n = len(pairs)
    a_hits = sum(1 for _, a, _ in pairs if a)
    b_hits = sum(1 for _, _, b in pairs if b)
    a_only = sum(1 for _, a, b in pairs if a and not b)
    b_only = sum(1 for _, a, b in pairs if b and not a)
    out = {
        'n': n,
        'a_hits': a_hits, 'b_hits': b_hits,
        'a_rate': round(a_hits / n, 4) if n else None,
        'b_rate': round(b_hits / n, 4) if n else None,
        'a_only': a_only, 'b_only': b_only,
        'mcnemar_p': (round(_mcnemar_exact(a_only, b_only), 4)
                      if (a_only + b_only) else None),
    }
    if n:
        lo, hi = _wilson_ci(a_hits, n)
        out['a_ci'] = [round(lo, 4), round(hi, 4)]
        lo, hi = _wilson_ci(b_hits, n)
        out['b_ci'] = [round(lo, 4), round(hi, 4)]
    return out


def _verdict(stat, min_n, a_name, b_name):
    n = stat['n']
    if n < min_n:
        return f'样本不足 n={n}<{min_n}: 只记录, 不上线'
    if not stat['a_only'] and not stat['b_only']:
        return '两侧逐场完全一致: 无需切换'
    p = stat['mcnemar_p']
    if p is not None and p < 0.05:
        better = b_name if stat['b_rate'] > stat['a_rate'] else a_name
        return f'discordant 显著 (p={p}): 数据倾向 {better}, 仍需人工复核后灰度'
    return f'discordant 不显著 (p={p}): 维持 {a_name}'


def guide_vs_primary(conn, min_n):
    latest_history = latest_verified_history_filter()
    rows = conn.execute(
        'SELECT verify_date, match_key, guide_hit, guide_level, primary_market, '
        'primary_bet, pb_option, actual_had, actual_hhad '
        'FROM verify_history WHERE guide_hit IS NOT NULL AND ' + latest_history
    ).fetchall()
    valid = []
    for row in rows:
        hit = recompute_primary_hit(dict(row))
        if hit is not None:
            valid.append((row, hit))
    pairs = [(f"{r['verify_date']} {r['match_key']}", r['guide_hit'], hit)
             for r, hit in valid]
    stat = _pair_summary(pairs)
    stat['by_level'] = {}
    for lv in sorted({r['guide_level'] or '?' for r, _ in valid}):
        lv_pairs = [(f"{r['verify_date']} {r['match_key']}", r['guide_hit'], hit)
                    for r, hit in valid if (r['guide_level'] or '?') == lv]
        stat['by_level'][lv] = _pair_summary(lv_pairs)
    return stat


def hhad_market_ab(conn):
    """比较 pred_snapshots 的 HHAD 与影子行 (同 match_date+match_key)。"""
    def load(market):
        return {r['match_date'] + '|' + r['match_key']: r['hit']
                for r in conn.execute(
                    'SELECT match_date, match_key, hit FROM pred_snapshots '
                    'WHERE market=? AND hit IS NOT NULL', (market,))}

    base = load('HHAD')
    out = {}
    for challenger in ('HHAD_NOPULL', 'HHAD_ARGMAX'):
        other = load(challenger)
        keys = sorted(set(base) & set(other))
        pairs = [(k, base[k], other[k]) for k in keys]
        out[challenger] = _pair_summary(pairs)
    return out


def _fmt_rate(stat):
    if not stat['n']:
        return 'n=0'
    return (f"n={stat['n']} | A {stat['a_hits']}/{stat['n']}={stat['a_rate']*100:.1f}% "
            f"CI[{stat['a_ci'][0]*100:.1f},{stat['a_ci'][1]*100:.1f}] | "
            f"B {stat['b_hits']}/{stat['n']}={stat['b_rate']*100:.1f}% "
            f"CI[{stat['b_ci'][0]*100:.1f},{stat['b_ci'][1]*100:.1f}] | "
            f"仅A {stat['a_only']} / 仅B {stat['b_only']} / "
            f"McNemar p={stat['mcnemar_p']}")


def main(argv=None):
    ap = argparse.ArgumentParser(description='影子 A/B 评估 (只读)')
    ap.add_argument('--min-n', type=int, default=50,
                    help='给出上线建议所需的最小配对数 (默认 50)')
    ap.add_argument('--json', action='store_true')
    args = ap.parse_args(argv)

    reg, err = _connect(REG_DB, ['verify_history', 'verify_stats'])
    if err:
        print(f'[错误] {err}', file=sys.stderr)
        return 1
    try:
        guide = guide_vs_primary(reg, args.min_n)
    finally:
        reg.close()

    snap, err = _connect(SNAP_DB, ['pred_snapshots'])
    if err:
        print(f'[警告] {err}，跳过 HHAD A/B', file=sys.stderr)
        hhad = {}
    else:
        try:
            hhad = hhad_market_ab(snap)
        finally:
            snap.close()

    report = {
        'guide_vs_primary': guide,
        'guide_verdict': _verdict(guide, args.min_n, '旧四档参考', 'PDF主推'),
        'hhad_vs_nopull': hhad.get('HHAD_NOPULL', _pair_summary([])),
        'hhad_vs_argmax': hhad.get('HHAD_ARGMAX', _pair_summary([])),
    }
    if hhad:
        report['hhad_nopull_verdict'] = _verdict(
            report['hhad_vs_nopull'], args.min_n, 'HHAD现行', 'HHAD_NOPULL')

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=1))
        return 0

    print('=== 影子 A/B (只读, 不改变生产) ===')
    print('\n[1] 旧四档参考 (A) vs PDF 主推 (B)，非当前方案 B 指南')
    print('   ' + _fmt_rate(guide))
    print('   ' + report['guide_verdict'])
    for lv, st in guide['by_level'].items():
        print(f"   档位 {lv}: " + _fmt_rate(st))
    print('\n[2] HHAD 现行(可靠性降权, A) vs HHAD_NOPULL (B)')
    print('   ' + _fmt_rate(report['hhad_vs_nopull']))
    if 'hhad_nopull_verdict' in report:
        print('   ' + report['hhad_nopull_verdict'])
    print('\n[附] HHAD 现行 (A) vs HHAD_ARGMAX (B)')
    print('   ' + _fmt_rate(report['hhad_vs_argmax']))
    return 0


if __name__ == '__main__':
    sys.exit(main())

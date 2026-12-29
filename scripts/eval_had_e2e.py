#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生产 HAD 输出端到端评估 (只读)

数据: predictions/regression.db verify_history 已结算行
  pred_had_probs ("28%/34%/38%") + actual_had (胜/平/负)
口径:
  - 概率从展示文本解析并归一; 缺失/解析失败跳过, 不补 0。
  - 指标: Brier / RPS / NLL / 命中 / 平均置信 / top-label ECE(10桶)
    + 逐类可靠性 (预测均值 vs 实际频率), 平局偏差单独标记。
  - 与库内 brier_score/rps_score/log_loss 对照, 差异仅提示展示精度,
    不覆盖、不写库。
  - 门控: n>=--min-n 且 ECE<=0.05 且 |平局偏差|<=5pp 才视为"校准可复核",
    否则只记录。本脚本不产生任何切换建议。

用法:
  python scripts/eval_had_e2e.py
  python scripts/eval_had_e2e.py --json
  python scripts/eval_had_e2e.py --min-n 200 --since 2026-09-01
"""
import argparse
import json
import math
import os
import re
import sqlite3
import sys
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from engine.formatting import stars_to_score  # noqa: E402
from engine.thresholds import BAND_LABELS, star_tier_band  # noqa: E402
from verification.db_utils import latest_verified_history_filter  # noqa: E402
from verification.metrics import (  # noqa: E402
    class_reliability, ece_bootstrap_ci, ece_top, multiclass_metrics,
)
from verification.paths import DB_PATH  # noqa: E402

_OUT = {'胜': 0, '平': 1, '负': 2}
ECE_MAX = 0.05
DRAW_GAP_MAX = 0.05


def _parse_probs(text):
    if not text:
        return None
    vals = [float(x) for x in re.findall(r'(\d+(?:\.\d+)?)\s*%', str(text))]
    total = sum(vals)
    if (len(vals) != 3 or any(not math.isfinite(v) or not 0 <= v <= 100 for v in vals)
            or not math.isfinite(total) or abs(total - 100.0) > 2.000000000001):
        return None
    return tuple(v / total for v in vals)


def _stars(text):
    return stars_to_score(text)


def _load(since=None):
    if not os.path.isfile(DB_PATH):
        return None, f'库不存在: {DB_PATH}'
    conn = sqlite3.connect(Path(DB_PATH).resolve().as_uri() + '?mode=ro', uri=True)
    conn.row_factory = sqlite3.Row
    tables = {r['name'] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    if not {'verify_history', 'verify_stats'}.issubset(tables):
        conn.close()
        return None, f'缺少 verify_history/verify_stats: {DB_PATH}'
    latest_history = latest_verified_history_filter()
    sql = ('SELECT verify_date, match_key, pred_had_probs, actual_had, '
           'pred_had_conf, guide_level, brier_score, rps_score, log_loss '
           'FROM verify_history WHERE actual_had IN (?,?,?) '
           'AND pred_had_probs IS NOT NULL AND ' + latest_history)
    args = list(_OUT)
    if since:
        sql += ' AND verify_date>=?'
        args.append(since)
    rows = conn.execute(sql + ' ORDER BY verify_date', args).fetchall()
    conn.close()
    items, skipped = [], 0
    for r in rows:
        p = _parse_probs(r['pred_had_probs'])
        y = _OUT.get((r['actual_had'] or '').strip())
        if p is None or y is None:
            skipped += 1
            continue
        items.append({
            'date': r['verify_date'], 'key': r['match_key'],
            'p': p, 'y': y,
            'stars': _stars(r['pred_had_conf']),
            'level': r['guide_level'] or '?',
            'db_brier': r['brier_score'], 'db_rps': r['rps_score'],
            'db_nll': r['log_loss'],
        })
    return {'items': items, 'skipped': skipped, 'rows': len(rows)}, None


def _block(items):
    pairs = [(it['p'], it['y']) for it in items]
    out = multiclass_metrics(pairs)
    out['ece'] = ece_top(pairs)['ece']
    out['reliability'] = class_reliability(pairs)
    return out


def _db_drift(items):
    """库内指标 vs 本脚本复算。brier 仅统计口径异常行 (历史批次曾用二分类口径),
    log_loss 差异反映展示文本四舍五入, 均只做诊断。"""
    nll = [abs(it['db_nll'] + math.log(max(it['p'][it['y']], 1e-12)))
           for it in items if isinstance(it['db_nll'], (int, float))]
    outliers = 0
    for it in items:
        if not isinstance(it['db_brier'], (int, float)):
            continue
        b = sum((it['p'][i] - (1.0 if i == it['y'] else 0.0)) ** 2
                for i in range(3))
        if abs(b - it['db_brier']) > 0.01:
            outliers += 1
    return {
        'nll_abs_mean': round(sum(nll) / len(nll), 6) if nll else None,
        'brier_caliber_outliers': outliers,
    }


def evaluate(data, min_n):
    items = data['items']
    overall = _block(items)
    ece_ci = ece_bootstrap_ci([(it['p'], it['y']) for it in items])
    overall['ece_ci'] = [ece_ci['lo'], ece_ci['hi']]
    bands = {}
    for label in BAND_LABELS:
        sub = [it for it in items
               if it['stars'] is not None and star_tier_band(it['stars']) == label]
        if sub:
            bands[label] = _block(sub)
    months = {}
    for it in items:
        months.setdefault(it['date'][:7], []).append(it)
    by_month = {m: _block(v) for m, v in sorted(months.items())}
    by_level = {}
    for lv in sorted({it['level'] for it in items}):
        by_level[lv] = _block([it for it in items if it['level'] == lv])

    draw = overall['reliability'][1] if overall['n'] else {}
    draw_gap = draw.get('gap')
    gate = {
        'n': overall['n'], 'min_n': min_n,
        'n_ok': overall['n'] >= min_n,
        'ece_ok': (overall['ece'] is not None and overall['ece'] <= ECE_MAX),
        'ece_ci': overall['ece_ci'],
        'draw_ok': (draw_gap is not None and abs(draw_gap) <= DRAW_GAP_MAX),
    }
    gate['ready'] = gate['n_ok'] and gate['ece_ok'] and gate['draw_ok']
    reasons = []
    if not gate['n_ok']:
        reasons.append(f"n={overall['n']}<{min_n}")
    if not gate['ece_ok']:
        ci = overall['ece_ci']
        ci_txt = (f" (95%CI {ci[0]:.4f}-{ci[1]:.4f})"
                  if ci[0] is not None else '')
        reasons.append(f"ECE={overall['ece']}{ci_txt}>{ECE_MAX}")
    if not gate['draw_ok']:
        reasons.append(f"平局偏差={draw_gap} 超±{DRAW_GAP_MAX}")
    gate['reason'] = '可复核' if gate['ready'] else '只记录: ' + '; '.join(reasons)
    return {
        'overall': overall, 'by_stars': bands, 'by_month': by_month,
        'by_level': by_level, 'db_drift': _db_drift(items),
        'skipped': data['skipped'], 'gate': gate,
    }


def _pct(x):
    return 'n/a' if x is None else f'{x * 100:.1f}%'


def main():
    ap = argparse.ArgumentParser(description='生产 HAD 输出端到端评估 (只读)')
    ap.add_argument('--min-n', type=int, default=200)
    ap.add_argument('--since', default=None, help='只评估 >=YYYY-MM-DD 的场次')
    ap.add_argument('--json', action='store_true')
    args = ap.parse_args()

    data, err = _load(args.since)
    if err:
        print(f'[错误] {err}')
        return 1
    rep = evaluate(data, args.min_n)

    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=1))
        return 0

    o = rep['overall']
    print('=== 生产 HAD 输出端到端评估 (只读) ===')
    print(f"样本 n={o['n']} (跳过 {rep['skipped']})")
    if o['n']:
        ci = o['ece_ci']
        ci_txt = (f" (95%CI {ci[0] * 100:.1f}–{ci[1] * 100:.1f}%)"
                  if ci[0] is not None else '')
        print(f"  Brier {o['brier']:.4f} | RPS {o['rps']:.4f} | NLL {o['nll']:.4f} "
              f"| ECE {_pct(o['ece'])}{ci_txt}")
        print(f"  命中 {_pct(o['hit'])} | 平均置信 {_pct(o['conf'])}")
        for c, name in enumerate(('胜', '平', '负')):
            r = o['reliability'][c]
            print(f"  {name}: 预测 {_pct(r['pred'])} 实际 {_pct(r['actual'])} "
                  f"差 {_pct(r['gap'])}")
    print('  ' + rep['gate']['reason'])
    if rep['db_drift'].get('nll_abs_mean') is not None:
        d = rep['db_drift']
        print(f"  库内 log_loss 复算差(展示精度) {d['nll_abs_mean']:.4f}"
              f" | brier 口径异常行 {d['brier_caliber_outliers']}")
    for label, b in rep['by_stars'].items():
        print(f"  星级 {label}: n={b['n']} Brier {b['brier']:.4f} "
              f"ECE {_pct(b['ece'])} 命中 {_pct(b['hit'])} 置信 {_pct(b['conf'])}")
    for m, b in rep['by_month'].items():
        print(f"  {m}: n={b['n']} Brier {b['brier']:.4f} RPS {b['rps']:.4f} "
              f"ECE {_pct(b['ece'])}")
    return 0


if __name__ == '__main__':
    sys.exit(main())

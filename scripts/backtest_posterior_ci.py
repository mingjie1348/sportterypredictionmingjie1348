#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""posterior_ci 覆盖率回测与源相关折减系数标定 (B-P1-1, 只读)。

用两批数据做只读统计:
  1) predictions/pred_*.json 中含 posterior_ci 与四源快照的记录:
     按 final 最高概率分箱, 统计 CI 半宽 (可用不同 correlation_discount 重算);
  2) predictions/regression.db verify_history 387 条有效样本:
     按所选方向概率分箱, 计算经验命中率与平均预测概率之差 |emp - mean_p|
     (校准偏差, 作为真值覆盖的代理)。
覆盖率 = 校准偏差 <= 该箱中位 CI 半宽 的样本占比 (加权)。据此给出建议折减系数。

用法:
  python scripts/backtest_posterior_ci.py
  python scripts/backtest_posterior_ci.py --discounts 1.0,0.75,0.5,0.35,0.25
"""
import argparse
import glob
import json
import math
import os
import re
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from engine.bma_weights import dirichlet_ci_from_sources  # noqa: E402
from engine.bayesian_config import load_bayesian_params  # noqa: E402

BANDS = [(0.0, 0.35), (0.35, 0.45), (0.45, 0.55), (0.55, 0.65), (0.65, 1.01)]


def _parse_pct(text):
    nums = [float(x) for x in re.findall(r'(\d+(?:\.\d+)?)\s*%', str(text or ''))]
    return nums if len(nums) == 3 else None


def verify_band_gaps(db_path):
    conn = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True)
    rows = conn.execute(
        "SELECT pred_had_p, pred_had_dir, had_hit FROM verify_history "
        "WHERE verify_date IS NOT NULL AND had_hit IS NOT NULL "
        "AND pred_had_p IS NOT NULL AND pred_had_p != ''").fetchall()
    conn.close()
    dirs = {'胜': 0, '平': 1, '负': 2}
    stat = {b: [0, 0.0, 0.0] for b in BANDS}
    for ps, d, hit in rows:
        probs = _parse_pct(ps)
        idx = dirs.get((d or '').strip()[:1])
        if not probs or idx is None:
            continue
        p = probs[idx] / 100.0
        for b in BANDS:
            if b[0] <= p < b[1]:
                s = stat[b]
                s[0] += 1
                s[1] += p
                s[2] += 1.0 if hit else 0.0
                break
    gaps = {}
    for b, (n, sum_p, sum_y) in stat.items():
        if n:
            gaps[b] = (n, sum_p / n, sum_y / n, abs(sum_y / n - sum_p / n))
    return gaps, len(rows)


def pred_halfwidths(params, discount):
    """重算每个 pred 条目的 CI 半宽, 按 final argmax 概率分箱返回中位数。"""
    cfg = dict(params.get('dirichlet') or {})
    cfg['correlation_discount'] = discount
    per_band = {b: [] for b in BANDS}
    n_entries = 0
    for fn in sorted(glob.glob(os.path.join(ROOT, 'predictions', 'pred_*.json'))):
        try:
            with open(fn, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except Exception:
            continue
        res = data.get('results') or {}
        items = res.values() if isinstance(res, dict) else res
        for m in items:
            if not isinstance(m, dict):
                continue
            ps = ((m.get('prob_state') or {}).get('had') or {})
            src = ps.get('sources') or {}
            final = ps.get('final')
            if not final or len(final) != 3:
                continue
            srcs = [src[k] for k in ('market', 'power', 'poisson', 'elo') if k in src]
            if len(srcs) < 2:
                continue
            ci = dirichlet_ci_from_sources(srcs, final, params=cfg)
            if not ci:
                continue
            k = max(range(3), key=lambda j: final[j])
            hw = (ci['ci'][k][1] - ci['ci'][k][0]) / 2.0
            n_entries += 1
            for b in BANDS:
                if b[0] <= final[k] < b[1]:
                    per_band[b].append(hw)
                    break
    med = {}
    for b, vals in per_band.items():
        if vals:
            vals.sort()
            med[b] = (len(vals), vals[len(vals) // 2])
    return med, n_entries


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--db', default=os.path.join(ROOT, 'predictions', 'regression.db'))
    ap.add_argument('--discounts', default='1.0,0.75,0.5,0.35,0.25')
    args = ap.parse_args()

    params = load_bayesian_params()
    configured = float(params['dirichlet']['correlation_discount'])
    gaps, total_rows = verify_band_gaps(args.db)
    print(f'验证库有效概率样本: {total_rows} 条')
    print('校准偏差分箱 (|经验命中率 - 平均预测概率|):')
    for b, (n, mp, emp, gap) in gaps.items():
        print(f'  [{b[0]:.2f},{b[1]:.2f}) n={n:4d} mean_p={mp:.3f} emp={emp:.3f} gap={gap*100:.2f}pp')

    discounts = [float(x) for x in args.discounts.split(',') if x.strip()]
    for d in discounts:
        med, n_entries = pred_halfwidths(params, d)
        covered = total = 0
        parts = []
        for b, (n, _mp, _emp, gap) in gaps.items():
            if b not in med:
                continue
            hw = med[b][1]
            ok = gap <= hw
            covered += n if ok else 0
            total += n
            parts.append(f'{b[0]:.2f}:gap{gap*100:.1f}/hw{hw*100:.1f}{"✓" if ok else "✗"}')
        pct = 100.0 * covered / max(total, 1)
        print(f'discount={d:<4} entries={n_entries} 覆盖率(分箱中位半宽)={pct:.1f}% ({covered}/{total}) '
              f'| {" ".join(parts)}')
    print(f'配置当前值 correlation_discount={configured} (predictions/bayesian_params.json)')


if __name__ == '__main__':
    main()

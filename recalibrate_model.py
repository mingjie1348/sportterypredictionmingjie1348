#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
模型重标定 (Ultra 13.5): 基于 regression.db verify_history 重新生成校准因子

触发依据: CUSUM 检测到模型漂移, 漂移点从 predictions/drift_state.json 动态读取
  (由 gen_drift_state.py 基于 CUSUM 检出写入, 保证三脚本口径一致)。
  2026-08-15 跨周污染修复后: 漂移点 2026-08-09, 51.5% → 38.2% (13.2pp)。
重标定策略:
  1. 概率修正 (probability_correction): 按置信度区间, 模型标称 vs 实际命中
     - 漂移后样本 (≥漂移点) 权重 ×2.5 (近期漂移状态更能反映当前模型行为)
  2. 方向修正 (direction_correction): 各方向漂移后命中率
  3. 联赛修正 (league_correction): 各联赛漂移后表现 vs 总体

输出: predictions/model_calibration.json (覆盖)
"""

import json
import os
import re
import sqlite3
from datetime import datetime

from engine.advanced_calibration import (
    MIN_CALIB_BIAS_PP,
    MIN_CALIB_BUCKET_N,
    MIN_CALIB_TOTAL_SAMPLES,
    wilson_ci,
)

WORKSPACE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(WORKSPACE, 'predictions', 'regression.db')
OUT = os.path.join(WORKSPACE, 'predictions', 'model_calibration.json')
DRIFT_STATE_FILE = os.path.join(WORKSPACE, 'predictions', 'drift_state.json')

# Ultra 13.5: 漂移点改为从 drift_state.json 读取 (与 CUSUM 检出/gen_drift_state 一致)
DRIFT_POINT = '2026-08-09'   # 兜底值 (drift_state.json 缺失/损坏时)
try:
    with open(DRIFT_STATE_FILE, encoding='utf-8') as _f:
        _ds = json.load(_f)
    if _ds.get('drift_point'):
        DRIFT_POINT = _ds['drift_point']
    elif _ds.get('cusum_drift_point'):
        # Ultra 13.16: 实测无退化护栏解除权重响应后, 仍保留CUSUM检出点作近期加权锚
        DRIFT_POINT = _ds['cusum_drift_point']
except Exception:
    pass

RECENT_WEIGHT = 2.5   # 漂移后样本权重倍数

CONF_BINS = [(0.0, 0.25, '0-25%'), (0.25, 0.35, '25-35%'), (0.35, 0.45, '35-45%'),
             (0.45, 0.55, '45-55%'), (0.55, 0.65, '55-65%'), (0.65, 0.75, '65-75%'),
             (0.75, 0.85, '75-85%'), (0.85, 1.01, '85-100%')]


def parse_probs(s):
    """'62%/31%/6%' → (62, 31, 6)"""
    if not s:
        return None
    m = re.match(r'(\d+)%/(\d+)%/(\d+)%', str(s))
    if not m:
        return None
    return tuple(int(x) for x in m.groups())


def main():
    conn = sqlite3.connect(DB)
    rows = conn.execute('''
        SELECT match_date, pred_had_probs, pred_had_dir, actual_had, had_hit, league
        FROM verify_history
        WHERE pred_had_probs IS NOT NULL AND actual_had IN ('胜','平','负')
    ''').fetchall()
    print(f'[重标定] 加载 {len(rows)} 场验证数据')

    # ===== 1. 概率修正 (置信度区间) =====
    # 每个bin: 加权命中数 / 加权总数 → 实际命中率; 模型标称 = bin中点附近的平均conf
    bins_data = {}   # lbl → [w_hit, w_n, conf_sum_w, raw_n, raw_hit]
    for md, probs, pred_dir, actual, hit, lg in rows:
        p = parse_probs(probs)
        if not p:
            continue
        conf = max(p) / 100.0
        for lo, hi, lbl in CONF_BINS:
            if lo <= conf < hi:
                w = RECENT_WEIGHT if (md or '') >= DRIFT_POINT else 1.0
                b = bins_data.setdefault(lbl, [0.0, 0.0, 0.0, 0, 0])
                b[0] += (hit or 0) * w
                b[1] += w
                b[2] += conf * w
                b[3] += 1
                b[4] += (hit or 0)
                break

    gates = {
        'min_total_samples': MIN_CALIB_TOTAL_SAMPLES,
        'min_bucket_n': MIN_CALIB_BUCKET_N,
        'min_bias_pp': MIN_CALIB_BIAS_PP,
        'require_ci_excludes_zero': True,
        'ci_basis': 'bias_pp = 实际命中率 - 标称概率',
        'total_samples': len(rows),
        'total_ok': len(rows) >= MIN_CALIB_TOTAL_SAMPLES,
    }

    prob_corr = {}
    for lbl in ['0-25%', '25-35%', '35-45%', '45-55%', '55-65%', '65-75%', '75-85%', '85-100%']:
        if lbl not in bins_data:
            continue
        w_hit, w_n, conf_sum, raw_n, raw_hit = bins_data[lbl]
        actual_rate = w_hit / w_n
        nominal = conf_sum / w_n
        bias_pp = (actual_rate - nominal) * 100   # 负=模型高估
        lo_act, hi_act = wilson_ci(raw_hit, raw_n)
        # 偏差(bias_pp)的 95%CI = 实际命中率 CI 平移标称值 (标称视为点估计);
        # 判定"不跨0"必须用偏差 CI, 而不是实际命中率 CI (后者恒远离0, 门槛会失效)
        ci_lo = ci_hi = None
        if lo_act is not None:
            ci_lo, ci_hi = (lo_act - nominal) * 100, (hi_act - nominal) * 100
        # 门槛: 总样本 / 单桶 n / 偏差 CI 不跨 0 / 偏差超阈值, 全部满足才给非零因子
        if not gates['total_ok']:
            applied, reason = False, f"总样本{len(rows)}<门槛{MIN_CALIB_TOTAL_SAMPLES}"
        elif raw_n < MIN_CALIB_BUCKET_N:
            applied, reason = False, f"桶样本{raw_n}<门槛{MIN_CALIB_BUCKET_N}"
        elif ci_lo is None:
            applied, reason = False, "偏差95%CI不可计算"
        elif ci_lo <= 0 <= ci_hi:
            applied, reason = False, f"偏差95%CI[{ci_lo:+.1f},{ci_hi:+.1f}]pp跨0"
        elif abs(bias_pp) <= MIN_CALIB_BIAS_PP:
            applied, reason = False, f"偏差{bias_pp:+.1f}pp未超{MIN_CALIB_BIAS_PP}pp"
        else:
            applied, reason = True, None
        factor = round(actual_rate / nominal, 3) if (applied and nominal > 0.05) else 1.0
        prob_corr[lbl] = {
            'n': raw_n,
            'nominal_pct': round(nominal * 100, 1),
            'actual_pct': round(actual_rate * 100, 1),
            'bias_pp': round(bias_pp, 1),
            'ci95_low_pp': round(ci_lo, 1) if ci_lo is not None else None,
            'ci95_high_pp': round(ci_hi, 1) if ci_hi is not None else None,
            'correction_factor': factor,
            'applied': applied,
            'gate_reason': reason,
        }

    # ===== 2. 方向修正 =====
    dir_data = {}
    for md, probs, pred_dir, actual, hit, lg in rows:
        if not pred_dir or hit is None:
            continue
        w = RECENT_WEIGHT if (md or '') >= DRIFT_POINT else 1.0
        d = dir_data.setdefault(pred_dir, [0.0, 0.0])
        d[0] += hit * w
        d[1] += w
    total_n = sum(d[1] for d in dir_data.values())
    overall = sum(d[0] for d in dir_data.values()) / total_n if total_n else 0.45

    dir_corr = {}
    for d_ in ['胜', '平', '负']:
        if d_ not in dir_data or dir_data[d_][1] < 4:
            continue
        h, n = dir_data[d_]
        rate = h / n
        dir_corr[f'预测{d_}'] = {
            'n': int(round(n)),
            'hit_rate': round(rate * 100, 1),
            'vs_overall_pp': round((rate - overall) * 100, 1),
            'bias_pp': round((rate - 0.45) * 100, 1),   # 相对45%基准
        }

    # ===== 3. 联赛修正 =====
    lg_data = {}
    for md, probs, pred_dir, actual, hit, lg in rows:
        if not lg or hit is None:
            continue
        w = RECENT_WEIGHT if (md or '') >= DRIFT_POINT else 1.0
        d = lg_data.setdefault(lg, [0.0, 0.0])
        d[0] += hit * w
        d[1] += w
    league_corr = {}
    for lg, (h, n) in sorted(lg_data.items(), key=lambda x: -x[1][1]):
        if n < 6:   # 样本不足不计
            continue
        rate = h / n
        league_corr[lg] = {
            'n': int(round(n)),
            'hit_rate': round(rate * 100, 1),
            'vs_overall_pp': round((rate - overall) * 100, 1),
        }

    # ===== 汇总 =====
    all_hits = sum(1 for _, _, _, _, h, _ in rows if h)
    out = {
        'version': 'Ultra 13.6',
        'generated_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'description': ('模型校准偏差修正因子 — 漂移重标定版(清洁数据)。'
                        f'基于{len(rows)}场验证数据, {DRIFT_POINT}起样本×{RECENT_WEIGHT}权重。'
                        f'漂移点由 drift_state.json 提供 (CUSUM检出)。'
                        f'应用门槛: 总样本≥{MIN_CALIB_TOTAL_SAMPLES}, 单桶n≥{MIN_CALIB_BUCKET_N}, '
                        f'|偏差|>{MIN_CALIB_BIAS_PP}pp 且 95%CI 不跨0; 不满足则因子=1.0仅留诊断'),
        'gates': gates,
        'drift_recalibration': {
            'triggered_by': 'CUSUM drift detection (v215_verify Ultra 8.0)',
            'drift_point': DRIFT_POINT,
            'recent_weight': RECENT_WEIGHT,
            'samples_total': len(rows),
            'data_note': '2026-08-15 跨周污染修复后重标定 (verify_history 001-010 重配)',
        },
        'overall': {
            'model_hit_rate': round(all_hits / len(rows) * 100, 1) if rows else 0,
            'samples': len(rows),
        },
        'probability_correction': prob_corr,
        'direction_correction': dir_corr,
        'league_correction': league_corr,
    }

    with open(OUT, 'w', encoding='utf-8') as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    print(f'[重标定] 已写入 {OUT}')
    print(f"  总体命中率: {out['overall']['model_hit_rate']}%")
    print(f"  应用门槛: 总样本 {len(rows)}/{MIN_CALIB_TOTAL_SAMPLES} "
          f"({'达标' if gates['total_ok'] else '未达标 → 全部因子=1.0'}) | "
          f"单桶n≥{MIN_CALIB_BUCKET_N} | |偏差|>{MIN_CALIB_BIAS_PP}pp 且 95%CI 不跨0")
    print('\n  概率修正 (置信度区间):')
    print(f"    {'区间':>8} | {'n':>4} | {'标称%':>6} | {'实际%':>6} | {'偏差pp':>7} | "
          f"{'偏差95%CIpp':>17} | {'因子':>6} | 状态")
    for lbl, v in prob_corr.items():
        ci = (f"[{v['ci95_low_pp']:+.1f},{v['ci95_high_pp']:+.1f}]"
              if v.get('ci95_low_pp') is not None else '-')
        state = '应用' if v['applied'] else f"停用({v['gate_reason']})"
        print(f"    {lbl:>8} | {v['n']:>4} | {v['nominal_pct']:>5.1f}% | {v['actual_pct']:>5.1f}% | "
              f"{v['bias_pp']:>+7.1f} | {ci:>17} | {v['correction_factor']:>6.3f} | {state}")
    print('\n  方向修正:')
    for k, v in dir_corr.items():
        print(f"    {k}: 命中{v['hit_rate']}% vs总体{v['vs_overall_pp']:+.1f}pp (n={v['n']})")
    print(f'\n  联赛修正: {len(league_corr)} 个联赛 (样本≥6)')


if __name__ == '__main__':
    main()

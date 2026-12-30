"""scripts/ttg_grid_search.py — TTG 第⑦步 f_model_base × 尾部权重网格搜索与门控报告

只读历史库与回测缓存, 复刻生产 compute_total_goals 的动态权重与融合校准链路,
在按比赛日时间留出集上做网格搜索并输出候选参数与门控报告。

不修改任何生产参数文件; 晋升(第⑧步)须在门控通过后另行执行。

用法:
  ~/spvenv/bin/python scripts/ttg_grid_search.py
  ~/spvenv/bin/python scripts/ttg_grid_search.py --out predictions/ttg_grid_report.json
"""
from __future__ import annotations

import argparse
import json
import math
import os
import pickle
import sys
from collections import defaultdict
from datetime import datetime

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import backtest_ttg as bt  # noqa: E402

LABELS = bt.LABELS
K = len(LABELS)
BASE_GRID = [0.35, 0.40, 0.45, 0.50, 0.55, 0.60, 0.65, 0.70, 0.75, 0.80]
TAIL7_GRID = [0.80, 0.90, 1.00, 1.10, 1.20]
PROD_BASE = 0.45
PROD_TAIL7 = 1.00


def load_rows():
    """复用 backtest_ttg 的 λ/模型概率缓存, 确保与 --check-parity 完全同源。"""
    matches = bt.load_matches(0)
    tag = f'v4_{len(matches)}_0_sqlite'
    rows = None
    if os.path.exists(bt.CACHE_PATH):
        try:
            with open(bt.CACHE_PATH, 'rb') as f:
                blob = pickle.load(f)
            if blob.get('tag') == tag:
                rows = blob['rows']
        except Exception:
            rows = None
    if rows is None:
        rows = bt.build_cache(matches, True)
    if rows and 'model_anchored' not in rows[0]:
        bt.build_anchored_models(rows)
    if rows and 'model_pre' not in rows[0]:
        for r in rows:
            r['model_pre'] = bt.model_probs(r['lam_pre_h'], r['lam_pre_a'], r['league'])
    return rows


def f_model_dynamic(r, base: float, floor='auto', xg_boost_coefficient: float = 0.12) -> float:
    """复刻生产动态公式, 仅把基础权重 0.55 参数化为 base。

    生产当前: min(0.85, max(0.50, 0.55 + xg_boost + r_sample_boost - penalty))
    floor='auto' 时下限取 max(0, base - 0.05), 保持"浅盘惩罚 0.05 不越界"语义;
    floor=0.50 时严格保留生产区间 [0.50, 0.85], 不随 base 平移。
    当 base=0.55 时两种口径均与生产公式逐场完全等价。
    """
    xgc = r.get('xgc') or 0.0
    xg_boost = min(0.10, xgc * xg_boost_coefficient)
    rn = bt.LEAGUE_R_N.get(r['league'], 0)
    rsb = 0.05 if rn >= 100 else (0.03 if rn >= 50 else 0.0)
    pen = 0.05 if r.get('depth', 8) < 7 else 0.0
    lo = max(0.0, base - 0.05) if floor == 'auto' else float(floor)
    return min(0.85, max(lo, base + xg_boost + rsb - pen))


def fused_probs(r, mode: str, base: float, tail7: float,
                pools_calib, league_pat, floor='auto'):
    f = f_model_dynamic(r, base, floor=floor)
    tf = {'7+球': tail7} if tail7 != 1.0 else None
    return bt.fuse(r[mode], r['market'], f, 1.0, pools_calib,
                   r['league'], league_pat, tf)


def rps(p: dict, actual: str) -> float:
    cp = co = 0.0
    s = 0.0
    for lab in LABELS:
        cp += p.get(lab, 0.0)
        co += 1.0 if lab == actual else 0.0
        s += (cp - co) ** 2
    return s / (K - 1)


def top3_set(p: dict) -> set:
    return set(sorted(LABELS, key=lambda k: p.get(k, 0.0), reverse=True)[:3])


def wilson(k: int, n: int, z: float = 1.96):
    if n <= 0:
        return [0.0, 0.0]
    ph = k / n
    den = 1.0 + z * z / n
    c = (ph + z * z / (2 * n)) / den
    h = z * math.sqrt(ph * (1 - ph) / n + z * z / (4 * n * n)) / den
    return [round(c - h, 6), round(c + h, 6)]


def mcnemar(b_hit, c_hit):
    n01 = sum(1 for a, b in zip(b_hit, c_hit) if a == 1 and b == 0)
    n10 = sum(1 for a, b in zip(b_hit, c_hit) if a == 0 and b == 1)
    n = n01 + n10
    if n == 0:
        p = 1.0
    else:
        k = min(n01, n10)
        p = min(1.0, 2.0 * sum(math.comb(n, i) for i in range(k + 1)) * (0.5 ** n))
    return {'base_only': n01, 'cand_only': n10, 'exact_two_sided_p': round(p, 6)}


def evaluate(rows, mode: str, base: float, tail7: float, pools_calib, league_pat,
             floor='auto'):
    per = []
    for r in rows:
        p = fused_probs(r, mode, base, tail7, pools_calib, league_pat, floor=floor)
        actual = bt.bucket(r['total'])
        t3 = top3_set(p)
        p_sum = lambda keys: sum(p.get(k, 0.0) for k in keys)
        pred_over = p_sum(LABELS[3:])
        t = r['total']
        per.append({
            'date': r['date'],
            'll': -math.log(max(p.get(actual, 0.0), 1e-12)),
            'brier': sum((p.get(k, 0.0) - (1.0 if k == actual else 0.0)) ** 2 for k in LABELS),
            'rps': rps(p, actual),
            'top1': 1 if max(LABELS, key=lambda k: p.get(k, 0.0)) == actual else 0,
            'top3': 1 if actual in t3 else 0,
            'p_top3_sum': p_sum(t3),
            'p7': p.get('7+球', 0.0),
            'hit7': 1 if t >= 7 else 0,
            'p_low': p_sum(LABELS[:3]),
            'hit_low': 1 if t <= 2 else 0,
            'p_mid': p.get('3球', 0.0),
            'hit_mid': 1 if t == 3 else 0,
            'p_high': p_sum(LABELS[4:]),
            'hit_high': 1 if t >= 4 else 0,
            'p_over25': pred_over,
            'over_hit': 1 if ((pred_over > 0.5) == (t >= 3)) else 0,
            'ou_brier': (pred_over - (1.0 if t >= 3 else 0.0)) ** 2,
            'margins': [p.get(k, 0.0) for k in LABELS],
            'hits': [1 if k == actual else 0 for k in LABELS],
        })
    return per


def summarize(per):
    n = len(per)
    if n == 0:
        return {}
    mean = lambda k: sum(x[k] for x in per) / n
    t1 = int(mean('top1') * n)
    t3 = int(mean('top3') * n)
    # 逐类边际偏差 (ECE = 各类边际偏差绝对值均值, MCE = 最大值)
    cat = []
    for i, lab in enumerate(LABELS):
        pm = sum(x['margins'][i] for x in per) / n
        hm = sum(x['hits'][i] for x in per) / n
        cat.append({'label': lab, 'pred': round(pm, 5), 'actual': round(hm, 5),
                    'bias_pp': round((pm - hm) * 100, 3)})
    ece = sum(abs(c['bias_pp']) for c in cat) / K / 100
    seg = lambda pk, hk: {
        'pred': round(mean(pk), 5), 'actual': round(mean(hk), 5),
        'bias_pp': round((mean(pk) - mean(hk)) * 100, 3),
    }
    return {
        'n': n,
        'logloss': round(mean('ll'), 6),
        'brier': round(mean('brier'), 6),
        'rps': round(mean('rps'), 6),
        'top1': round(mean('top1'), 6),
        'top1_ci95': wilson(t1, n),
        'top3': round(mean('top3'), 6),
        'top3_ci95': wilson(t3, n),
        'top3_cover_ece': round(abs(mean('p_top3_sum') - mean('top3')), 6),
        'over25_hit': round(mean('over_hit'), 6),
        'over25_brier': round(mean('ou_brier'), 6),
        'ece_marginal': round(ece, 6),
        'mce_marginal': round(max(abs(c['bias_pp']) for c in cat) / 100, 6),
        'seg_low_0_2': seg('p_low', 'hit_low'),
        'seg_mid_3': seg('p_mid', 'hit_mid'),
        'seg_high_4plus': seg('p_high', 'hit_high'),
        'tail_7plus': seg('p7', 'hit7'),
        'categories': cat,
    }


def cluster_bootstrap(base_ll, cand_ll, dates, n_boot=1000, seed=42):
    """按比赛日整群 bootstrap: 正值表示候选 LogLoss 低于基线(更优)。"""
    groups = defaultdict(list)
    for i, d in enumerate(dates):
        groups[d].append(i)
    keys = list(groups.keys())
    diffs = np.asarray(base_ll, dtype=float) - np.asarray(cand_ll, dtype=float)
    rng = np.random.default_rng(seed)
    out = np.empty(n_boot, dtype=float)
    for b in range(n_boot):
        pick = rng.integers(0, len(keys), size=len(keys))
        idx = np.concatenate([groups[keys[j]] for j in pick])
        out[b] = diffs[idx].mean()
    lo, hi = np.quantile(out, [0.025, 0.975])
    return {'mean_ll_drop': round(float(diffs.mean()), 6),
            'ci95': [round(float(lo), 6), round(float(hi), 6)]}


def inner_split(rows):
    """训练段内部按比赛日末 25% 再留出, 用于防网格选择偏差复核。"""
    dates = sorted({r['date'] for r in rows})
    cut = dates[int(len(dates) * 0.75)]
    return [r for r in rows if r['date'] < cut], [r for r in rows if r['date'] >= cut]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--out', default=os.path.join(ROOT, 'predictions', 'ttg_grid_report.json'))
    ap.add_argument('--bootstrap', type=int, default=1000)
    ap.add_argument('--mode', default='model', choices=['model', 'model_anchored'])
    ap.add_argument('--floor', default='auto',
                    help="动态权重下限: auto=max(0,base-0.05) 随 base 平移; 0.50=严格保留生产区间")
    args = ap.parse_args()
    floor = args.floor
    if floor != 'auto':
        try:
            floor = float(floor)
        except ValueError:
            ap.error('--floor 须为 auto 或数值')

    rows = load_rows()
    pools_calib = bt._load_json(bt.POOLS_CALIB_PATH)
    league_pat = bt._load_json(bt.LEAGUE_PAT_PATH)
    train = [r for r in rows if r['date'] < bt.VAL_SPLIT_DATE]
    valid = [r for r in rows if r['date'] >= bt.VAL_SPLIT_DATE]
    print(f'样本: 总 {len(rows)} / 训练 {len(train)} / 留出 {len(valid)} '
          f'(切分 {bt.VAL_SPLIT_DATE}, mode={args.mode}, floor={floor})', file=sys.stderr)

    base_per = evaluate(valid, args.mode, PROD_BASE, PROD_TAIL7, pools_calib, league_pat,
                        floor=floor)
    base_sum = summarize(base_per)

    results = []
    for base in BASE_GRID:
        for tail7 in TAIL7_GRID:
            per = evaluate(valid, args.mode, base, tail7, pools_calib, league_pat,
                           floor=floor)
            s = summarize(per)
            ll_drop = base_sum['logloss'] - s['logloss']
            boot = cluster_bootstrap([x['ll'] for x in base_per], [x['ll'] for x in per],
                                     [x['date'] for x in per], args.bootstrap)
            mc = mcnemar([x['top1'] for x in base_per], [x['top1'] for x in per])
            rps_delta = s['rps'] - base_sum['rps']
            top1_drop = base_sum['top1'] - s['top1']
            diag = {
                'tail7_bias_le_1_5pp': abs(s['tail_7plus']['bias_pp']) <= 1.5,
                'top3_cover_ece_le_0_03': s['top3_cover_ece'] <= 0.03,
                'seg_bias_le_2pp': all(abs(s[k]['bias_pp']) <= 2.0
                                       for k in ('seg_low_0_2', 'seg_mid_3', 'seg_high_4plus')),
            }
            gates = {
                'holdout_n_ge_500': s['n'] >= 500,
                'logloss_drop_ge_0_002': ll_drop >= 0.002,
                'bootstrap_ci_lo_gt_0': boot['ci95'][0] > 0,
                'rps_not_worse': rps_delta <= 0,
                'top1_drop_le_1pp': top1_drop <= 0.01,
            }
            results.append({
                'f_model_base': base,
                'tail_7plus': tail7,
                'val_metrics': s,
                'delta_vs_prod': {
                    'logloss_drop': round(ll_drop, 6),
                    'rps_delta': round(rps_delta, 6),
                    'top1_drop': round(top1_drop, 6),
                    'bootstrap': boot,
                    'mcnemar_top1': mc,
                },
                'diagnostics': diag,
                'gate': {'passed': all(gates.values()), 'checks': gates},
            })

    results.sort(key=lambda x: x['val_metrics']['logloss'])
    best = results[0]
    # 门控排序: 在通过硬门控的候选中按 LogLoss 最优
    passing = [r for r in results if r['gate']['passed']]
    best_gated = passing[0] if passing else None

    # 内层留出复核 (防选择偏差)
    inner_tr, inner_va = inner_split(train)
    inner_base = summarize(evaluate(inner_va, args.mode, PROD_BASE, PROD_TAIL7,
                                    pools_calib, league_pat, floor=floor))
    cand_params = (best_gated or best)
    inner_cand = summarize(evaluate(inner_va, args.mode, cand_params['f_model_base'],
                                    cand_params['tail_7plus'], pools_calib, league_pat,
                                    floor=floor))
    inner_check = {
        'inner_train_n': len(inner_tr),
        'inner_holdout_n': len(inner_va),
        'inner_cut': min((r['date'] for r in inner_va), default=None),
        'baseline_logloss': inner_base['logloss'],
        'candidate_logloss': inner_cand['logloss'],
        'logloss_drop': round(inner_base['logloss'] - inner_cand['logloss'], 6),
        'same_direction': inner_cand['logloss'] < inner_base['logloss'],
    }

    # 打印前 12 名
    print(f"{'base':>6}{'tail7':>7}{'val_LL':>10}{'ΔLL':>9}{'CI_lo':>9}"
          f"{'RPS':>9}{'Top1':>8}{'Top3':>8}{'7+偏差':>9}{'门控':>7}")
    for r in results[:12]:
        d = r['delta_vs_prod']
        print(f"{r['f_model_base']:>6.2f}{r['tail_7plus']:>7.2f}"
              f"{r['val_metrics']['logloss']:>10.4f}{d['logloss_drop']:>+9.4f}"
              f"{d['bootstrap']['ci95'][0]:>+9.4f}{r['val_metrics']['rps']:>9.5f}"
              f"{r['val_metrics']['top1'] * 100:>7.1f}%{r['val_metrics']['top3'] * 100:>7.1f}%"
              f"{r['val_metrics']['tail_7plus']['bias_pp']:>+8.2f}pp"
              f"{'PASS' if r['gate']['passed'] else 'FAIL':>7}")

    report = {
        'generated_at': datetime.now().isoformat(timespec='seconds'),
        'data': {
            'source': bt.DB_PATH,
            'split_date': bt.VAL_SPLIT_DATE,
            'mode': args.mode,
            'floor': floor,
            'n_total': len(rows), 'n_train': len(train), 'n_valid': len(valid),
            'bootstrap': args.bootstrap,
        },
        'baseline': {'f_model_base': PROD_BASE, 'tail_7plus': PROD_TAIL7,
                     'val_metrics': base_sum},
        'grid_size': len(results),
        'n_passing_gate': len(passing),
        'best_raw': {'f_model_base': best['f_model_base'], 'tail_7plus': best['tail_7plus'],
                     'logloss': best['val_metrics']['logloss']},
        'best_gated': ({'f_model_base': best_gated['f_model_base'],
                        'tail_7plus': best_gated['tail_7plus'],
                        'logloss': best_gated['val_metrics']['logloss'],
                        'delta_vs_prod': best_gated['delta_vs_prod'],
                        'diagnostics': best_gated['diagnostics']}
                       if best_gated else None),
        'inner_holdout_check': inner_check,
        'results': results,
        'verdict': ('PASS' if best_gated and inner_check['same_direction'] else 'FAIL'),
        'notes': [
            '只读搜索, 未修改 engine/markets.py 或 predictions/sporttery_pools_calibration.json',
            '网格在留出集上评估, 内层训练留出仅用于复核方向一致性, 不能替代独立测试集',
            '第⑧步晋升须另行执行并保留备份与回滚点',
        ],
    }
    with open(args.out, 'w', encoding='utf-8') as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    print(f'报告: {args.out}  门控通过 {len(passing)}/{len(results)}  '
          f'复核={inner_check["same_direction"]}  结论={report["verdict"]}')
    return 0


if __name__ == '__main__':
    sys.exit(main())

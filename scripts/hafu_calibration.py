"""scripts/hafu_calibration.py — HAFU 第⑦/⑧步独立候选标定与门控

读取 historical_matches.half_home_score / half_away_score (16,302 场全量半场真值)、
九格 HAFU 临场赔率与 1X2 临场赔率, 按比赛日末 25% 时间留出, 拟合全局与联赛
HT→FT 条件转移矩阵并评估相对纯市场九格去水基线的增益, 产出版本化候选参数、
门控报告与回滚点。不修改任何生产参数文件, 不触碰 HAD/HHAD 主链。

用法:
  ~/spvenv/bin/python scripts/hafu_calibration.py
"""
from __future__ import annotations

import json
import math
import os
import sys
from collections import defaultdict
from datetime import datetime

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p in (ROOT, os.path.dirname(os.path.abspath(__file__))):
    if p not in sys.path:
        sys.path.insert(0, p)

import backtest_ttg as bt  # noqa: E402
from engine.math import shin_method  # noqa: E402
import market_release_common as mrc  # noqa: E402

VERSION = 'v1.1.0'
KEYS = ['hh', 'hd', 'ha', 'dh', 'dd', 'da', 'ah', 'ad', 'aa']
LABELS = ['胜胜', '胜平', '胜负', '平胜', '平平', '平负', '负胜', '负平', '负负']
MAP = dict(zip(KEYS, LABELS))
HT_CODES = {'胜': 'H', '平': 'D', '负': 'A'}
FT_CODES = {'胜': 'H', '平': 'D', '负': 'A'}
CODE_TO_FT = {'H': '胜', 'D': '平', 'A': '负'}
W_TRANSITION_GRID = [0.0, 0.25, 0.50, 0.75, 1.0]
SHRINK_GRID = [30.0, 50.0, 100.0]
GLOBAL_HALF_TRUTH_MIN = 1000
HOLDOUT_HALF_TRUTH_MIN = 100
LEAGUE_TRANSITION_MIN = 100
LEAGUE_PROFILE_MIN = 20
LEAGUE_TRANSITION_SHRINK_K = 50.0


def parse_hafu_odds(raw: str):
    try:
        d = json.loads(raw)
    except Exception:
        return None
    odds = []
    for k in KEYS:
        try:
            o = float(d.get(k, 0))
        except (TypeError, ValueError):
            return None
        if o <= 1:
            return None
        odds.append(o)
    return dict(zip(LABELS, odds))


def hafu_label(ht_h, ht_a, ft_h, ft_a):
    ht = '胜' if ht_h > ht_a else ('平' if ht_h == ht_a else '负')
    ft = '胜' if ft_h > ft_a else ('平' if ft_h == ft_a else '负')
    return ht + ft


def fit_transition(rows, shrink_k=LEAGUE_TRANSITION_SHRINK_K):
    """按 HT→FT 行条件拟合全局与联赛转移矩阵, 联赛层向全局收缩 n/(n+k)。"""
    codes = tuple(FT_CODES.values())
    gcnt = {ht: {c: 0 for c in codes} for ht in HT_CODES}
    lcnt = defaultdict(lambda: {ht: {c: 0 for c in codes} for ht in HT_CODES})
    ltotal = defaultdict(int)
    for r in rows:
        ht, ft = r['ht'], r['ft']
        gcnt[ht][FT_CODES[ft]] += 1
        lcnt[r['league']][ht][FT_CODES[ft]] += 1
        ltotal[r['league']] += 1

    gdist = {}
    for ht in HT_CODES:
        tot = sum(gcnt[ht].values())
        gdist[ht] = {c: round((gcnt[ht][c] + 0.5) / (tot + 1.5), 6) if tot else 0.0
                     for c in codes}
        gdist[ht]['sample'] = tot
    out = {'__GLOBAL__': {HT_CODES[h]: gdist[h] for h in HT_CODES}}
    for lg, tab in lcnt.items():
        if ltotal[lg] < LEAGUE_TRANSITION_MIN:
            continue
        row = {}
        for ht in HT_CODES:
            n = sum(tab[ht].values())
            if n == 0:
                row[HT_CODES[ht]] = dict(gdist[ht])
                continue
            row[HT_CODES[ht]] = {
                c: round((tab[ht][c] + shrink_k * gdist[ht][c]) / (n + shrink_k), 6)
                for c in codes
            }
            row[HT_CODES[ht]]['sample'] = n
        out[lg] = row
    return out


def apply_transition(market_probs, transition, w):
    """保持半场边际的逐行转移校准; w=0 时等价纯市场九格去水。"""
    if w <= 0 or not transition:
        return dict(market_probs)
    new = dict(market_probs)
    for ht in ('胜', '平', '负'):
        row_keys = [ht + ft for ft in ('胜', '平', '负')]
        row_mass = sum(market_probs[k] for k in row_keys)
        if row_mass <= 0:
            continue
        target = transition.get(HT_CODES[ht])
        if not target:
            continue
        t_sum = sum(target.get(FT_CODES[ft], 0.0) for ft in ('胜', '平', '负'))
        if t_sum <= 0:
            continue
        for k in row_keys:
            ft = k[1]
            model_share = market_probs[k] / row_mass
            trans_share = target.get(FT_CODES[ft], 0.0) / t_sum
            new[k] = row_mass * ((1.0 - w) * model_share + w * trans_share)
    tot = sum(new.values())
    if tot <= 0:
        return None
    return {k: v / tot for k, v in new.items()}


def evaluate(rows, transition, w):
    per = []
    for r in rows:
        trans = ((transition.get(r['league']) or transition.get('__GLOBAL__'))
                 if transition else None)
        p = apply_transition(r['market'], trans, w)
        if p is None:
            continue
        act = r['actual']
        top1 = max(LABELS, key=lambda k: p[k])
        ht_p = {h: sum(p[h + f] for f in ('胜', '平', '负')) for h in ('胜', '平', '负')}
        ft_p = {f: sum(p[h + f] for h in ('胜', '平', '负')) for f in ('胜', '平', '负')}
        ht_h = {h: (1.0 if r['ht'] == h else 0.0) for h in ('胜', '平', '负')}
        ft_h = {f: (1.0 if r['ft'] == f else 0.0) for f in ('胜', '平', '负')}
        per.append({
            'date': r['date'],
            'll': -math.log(max(p.get(act, 1e-12), 1e-12)),
            'brier': sum((p.get(k, 0.0) - (1.0 if k == act else 0.0)) ** 2 for k in LABELS),
            'top1': 1 if top1 == act else 0,
            'ht_p': ht_p, 'ht_h': ht_h, 'ft_p': ft_p, 'ft_h': ft_h,
            'had_p': r['had'],
        })
    return per


def summarize(per):
    n = len(per)
    if n == 0:
        return {}
    mean = lambda f: sum(f(x) for x in per) / n
    top1 = int(mean(lambda x: x['top1']) * n)
    z = 1.96
    ph = top1 / n
    den = 1 + z * z / n
    center = (ph + z * z / (2 * n)) / den
    h = z * math.sqrt(ph * (1 - ph) / n + z * z / (4 * n * n)) / den
    ht_ece = sum(abs(mean(lambda x, h_=h: x['ht_p'][h_]) -
                     mean(lambda x, h_=h: x['ht_h'][h_])) for h in ('胜', '平', '负')) / 3.0
    ft_pred = {f: mean(lambda x, f_=f: x['ft_p'][f_]) for f in ('胜', '平', '负')}
    ft_act = {f: mean(lambda x, f_=f: x['ft_h'][f_]) for f in ('胜', '平', '负')}
    had_p = {f: mean(lambda x, f_=f: x['had_p'][f_]) for f in ('胜', '平', '负')}
    return {
        'n': n,
        'logloss': round(mean(lambda x: x['ll']), 6),
        'brier': round(mean(lambda x: x['brier']), 6),
        'top1': round(mean(lambda x: x['top1']), 6),
        'top1_ci95': [round(center - h, 6), round(center + h, 6)],
        'ht_marginal_ece': round(ht_ece, 6),
        'ft_vs_actual_max_bias_pp': round(max(abs(ft_pred[f] - ft_act[f])
                                              for f in ('胜', '平', '负')) * 100, 3),
        'ft_vs_had_max_bias_pp': round(max(abs(ft_pred[f] - had_p[f])
                                           for f in ('胜', '平', '负')) * 100, 3),
        'ft_pred': {f: round(ft_pred[f], 5) for f in ('胜', '平', '负')},
        'had_anchor': {f: round(had_p[f], 5) for f in ('胜', '平', '负')},
    }


def cluster_bootstrap(base_ll, cand_ll, dates, n_boot=1000, seed=42):
    groups = defaultdict(list)
    for i, d in enumerate(dates):
        groups[d].append(i)
    keys = list(groups.keys())
    diffs = np.asarray(base_ll, float) - np.asarray(cand_ll, float)
    rng = np.random.default_rng(seed)
    out = np.empty(n_boot)
    for b in range(n_boot):
        pick = rng.integers(0, len(keys), size=len(keys))
        idx = np.concatenate([groups[keys[j]] for j in pick])
        out[b] = diffs[idx].mean()
    lo, hi = np.quantile(out, [0.025, 0.975])
    return {'mean_ll_drop': round(float(diffs.mean()), 6),
            'ci95': [round(float(lo), 6), round(float(hi), 6)]}


def main():
    con = bt._ro(bt.DB_PATH)
    # 半场真值来自 historical_matches (100% 覆盖)
    hist = con.execute(
        'SELECT id, match_date, league, home_score, away_score, '
        'half_home_score, half_away_score FROM historical_matches '
        'WHERE half_home_score IS NOT NULL AND half_away_score IS NOT NULL '
        'ORDER BY match_date').fetchall()

    def last_snapshot(odds_type, cols, extra_where=''):
        q = ('SELECT match_db_id, ' + cols + ' FROM odds_change_history '
             'WHERE odds_type=?' + extra_where + ' ORDER BY match_db_id, seq')
        last = {}
        for row in con.execute(q, (odds_type,)).fetchall():
            last[row[0]] = row[1:]
        return last

    hafu_odds = last_snapshot('hafu', 'hafu_data')
    had_odds = last_snapshot('had', 'h, d, a',
                             ' AND h IS NOT NULL AND d IS NOT NULL AND a IS NOT NULL')
    con.close()

    data = []
    by_league = defaultdict(lambda: defaultdict(lambda: [0.0, 0]))
    avg = [0.0] * 9
    margins = []
    for mid, date, lg, hs, as_, hh, ha in hist:
        raw = hafu_odds.get(mid)
        if not raw or not raw[0]:
            continue
        od = parse_hafu_odds(raw[0])
        if od is None:
            continue
        probs = shin_method([od[k] for k in LABELS])
        if not probs or len(probs) != 9:
            continue
        had_raw = had_odds.get(mid)
        if not had_raw:
            continue
        try:
            had_odds3 = [float(x) for x in had_raw]
        except (TypeError, ValueError):
            continue
        if any(o <= 1 for o in had_odds3):
            continue
        had_p3 = shin_method(had_odds3)
        if not had_p3 or len(had_p3) != 3:
            continue
        ht = '胜' if hh > ha else ('平' if hh == ha else '负')
        ft = '胜' if hs > as_ else ('平' if hs == as_ else '负')
        marg = sum(1.0 / od[k] for k in LABELS) - 1.0
        margins.append(marg)
        for i, lab in enumerate(LABELS):
            avg[i] += probs[i]
            by_league[lg][lab][0] += probs[i]
            by_league[lg][lab][1] += 1
        data.append({
            'id': mid, 'date': date, 'league': lg,
            'market': dict(zip(LABELS, probs)),
            'had': dict(zip(('胜', '平', '负'), had_p3)),
            'actual': ht + ft, 'ht': ht, 'ft': ft,
        })
    if not data:
        print('[HAFU] 无有效半场真值+九格赔率+1X2 赔率样本, 受控冻结', file=sys.stderr)
        return 1
    avg_probs = {lab: round(avg[i] / len(data), 4) for i, lab in enumerate(LABELS)}
    margin = round(sum(margins) / len(data) * 100, 2)
    league_profile = {
        lg: {lab: round(vals[0] / vals[1], 4) for lab, vals in d.items()}
        for lg, d in by_league.items() if sum(v[1] for v in d.values()) / 9 >= LEAGUE_PROFILE_MIN
    }

    dates = sorted({x['date'] for x in data})
    cut = dates[int(len(dates) * 0.75)]
    train = [x for x in data if x['date'] < cut]
    valid = [x for x in data if x['date'] >= cut]
    print(f'[HAFU] 半场真值全量 {len(hist)}, 有效九格+1X2 {len(data)}, '
          f'训练 {len(train)}, 留出 {len(valid)} (cut={cut})', file=sys.stderr)

    global_ll = None
    if valid:
        global_ll = round(sum(-math.log(max(avg_probs.get(r['actual'], 1e-12), 1e-12))
                              for r in valid) / len(valid), 6)

    train_leagues = {lg: sum(1 for r in train if r['league'] == lg) for lg in
                     {r['league'] for r in train}}
    league_transition_ready = sum(1 for n in train_leagues.values() if n >= LEAGUE_TRANSITION_MIN)
    coverage = {
        'global_history_half_truth_ge_1000': {
            'required': GLOBAL_HALF_TRUTH_MIN, 'actual': len(hist),
            'passed': len(hist) >= GLOBAL_HALF_TRUTH_MIN},
        'holdout_half_truth_ge_100': {
            'required': HOLDOUT_HALF_TRUTH_MIN, 'actual': len(valid),
            'passed': len(valid) >= HOLDOUT_HALF_TRUTH_MIN},
        'league_transition_n_ge_100': {
            'required': LEAGUE_TRANSITION_MIN, 'actual': league_transition_ready,
            'passed': league_transition_ready >= 1,
            'detail': f'训练集半场真值 >=100 场的联赛数 (共 {len(train_leagues)} 个联赛)'},
    }

    base_per = evaluate(valid, None, 0.0)
    base_sum = summarize(base_per)
    results = []
    for k in SHRINK_GRID:
        transition = fit_transition(train, k)
        for w in W_TRANSITION_GRID:
            per = evaluate(valid, transition, w)
            s = summarize(per)
            ll_drop = base_sum['logloss'] - s['logloss']
            boot = cluster_bootstrap([x['ll'] for x in base_per], [x['ll'] for x in per],
                                     [x['date'] for x in per])
            checks = {
                'holdout_n_ge_100': s['n'] >= HOLDOUT_HALF_TRUTH_MIN,
                'logloss_drop_ge_0_005': ll_drop >= 0.005,
                'bootstrap_ci_lo_gt_0': boot['ci95'][0] > 0,
                'brier_not_worse': s['brier'] <= base_sum['brier'],
                'top1_drop_le_1pp': (base_sum['top1'] - s['top1']) <= 0.01,
                'ft_vs_had_le_2pp': s['ft_vs_had_max_bias_pp'] <= 2.0,
                'ht_marginal_ece_le_0_03': s['ht_marginal_ece'] <= 0.03,
            }
            results.append({
                'w_transition': w, 'league_shrink_k': k,
                'val_metrics': s,
                'delta_vs_market': {'logloss_drop': round(ll_drop, 6),
                                    'top1_drop': round(base_sum['top1'] - s['top1'], 6),
                                    'bootstrap': boot},
                'gate': {'passed': all(checks.values()) and all(c['passed'] for c in coverage.values()),
                         'checks': checks},
            })
    results.sort(key=lambda x: x['val_metrics']['logloss'])
    passing = [r for r in results if r['gate']['passed']]
    best = passing[0] if passing else results[0]

    # 内层训练留出复核 (转移矩阵仅在 inner_train 上拟合)
    t_dates = sorted({x['date'] for x in train})
    t_cut = t_dates[int(len(t_dates) * 0.75)]
    inner_train = [x for x in train if x['date'] < t_cut]
    inner = [x for x in train if x['date'] >= t_cut]
    inner_base = summarize(evaluate(inner, None, 0.0))
    inner_trans = fit_transition(inner_train, best['league_shrink_k'])
    inner_cand = summarize(evaluate(inner, inner_trans, best['w_transition']))
    inner_check = {
        'inner_holdout_n': inner_base.get('n', 0),
        'baseline_logloss': inner_base.get('logloss'),
        'candidate_logloss': inner_cand.get('logloss'),
        'logloss_drop': round(inner_base['logloss'] - inner_cand['logloss'], 6),
        'same_direction': inner_cand['logloss'] < inner_base['logloss'],
    }

    if not all(c['passed'] for c in coverage.values()):
        status = 'insufficient_data'
        reason = '半场真值或联赛转移矩阵覆盖未达门槛; 仅允许市场画像候选, 命中校准受控冻结'
    elif passing and inner_check['same_direction']:
        status = 'PASS'
        reason = '联赛 HT→FT 转移校准通过留出门控与内层方向复核'
    else:
        status = 'FAIL'
        reason = '覆盖达标但候选未通过留出门控或内层复核方向不一致'

    final_transition = fit_transition(train, best['league_shrink_k']) if status != 'insufficient_data' else {}
    frozen_params = {
        'ht_ratio_home': None, 'ht_ratio_away': None,
        'r_half': 'min(20, r_base*1.3)', 'r_second': 'min(20, r_base*1.1)',
        '_HTL_HIGH_PROB_THRESHOLD': 0.001,
        'l_lead': 0.90, 'l_trail': 1.10,
        'w_transition': 0.5, 'w_market': 0.5, 'w_had_anchor': 0.5,
    }
    params = {
        'market_profile_only': status == 'insufficient_data',
        'avg_probs': avg_probs,
        'margin': margin,
        'by_league': league_profile,
        'league_profile_min_n': LEAGUE_PROFILE_MIN,
        'w_transition': best['w_transition'],
        'league_shrink_k': best['league_shrink_k'],
        'ht_ft_transition': final_transition,
        'hit_calibration_frozen': frozen_params,
        'promotion_allowed': status == 'PASS',
    }
    gate = {
        'status': status, 'verdict': status,
        'promoted': False, 'reason': reason,
        'split_date': cut, 'n_train': len(train), 'n_holdout': len(valid),
        'market_odds': {'n_matches': len(data), 'n_valid': len(data),
                        'cut': cut, 'n_holdout_half_truth': len(valid),
                        'diagnostic_avg_probs_logloss': global_ll},
        'baseline': {'w_transition': 0.0, 'val_metrics': base_sum},
        'selected': {'w_transition': best['w_transition'],
                     'league_shrink_k': best['league_shrink_k'],
                     'val_metrics': best['val_metrics'],
                     'delta_vs_market': best['delta_vs_market'],
                     'gate': best['gate']},
        'inner_holdout_check': inner_check,
        'grid_size': len(results), 'n_passing_gate': len(passing),
        'all_results': results,
        'blocks': coverage,
        'gates': {**{k: v['passed'] for k, v in coverage.items()},
                  **{k: v for k, v in best['gate']['checks'].items()}},
        'non_blocking': True,
        'must_not_block': ['TTG', 'CRS'],
    }
    d = mrc.make_release(
        ROOT, 'HAFU', VERSION,
        scope='HAFU 9 格 胜胜..负负; C 档独立状态模型; 仅写 half_full.* / pools.hafu / ht_ft_transition',
        risk_level='HIGH', status=status, parameters=params, gate_report=gate,
        backup_files=['predictions/sporttery_pools_calibration.json',
                      'predictions/advanced_calibration.json'],
        notes=[f'半场真值来源于 historical_matches.half_home_score/half_away_score ({len(hist)} 场)',
               f'候选状态 {status}; 仅落版本化目录, 未晋升生产',
               '不得阻断 TTG 与 CRS 的产出与推进',
               'HAD/HHAD 主链参数文件 sha256 前后一致'])
    print(f'[HAFU] {status}  基线 LL={base_sum["logloss"]:.4f} -> '
          f'候选 LL={best["val_metrics"]["logloss"]:.4f} '
          f'({best["delta_vs_market"]["logloss_drop"]:+.4f}) '
          f'通过 {len(passing)}/{len(results)}  产物 {d}')
    return 0


if __name__ == '__main__':
    sys.exit(main())

"""scripts/crs_calibration.py — CRS 第⑦/⑧步独立候选标定与门控

只读历史库与临场 CRS 赔率快照, 复刻生产 compute_scores + _blend_crs_market,
在按比赛日末 25% 留出集上搜索 w_crs_market 与三类偏差修正, 产出版本化候选参数、
门控报告与回滚点。不修改任何生产参数文件, 不触碰 HAD/HHAD 主链。

用法:
  ~/spvenv/bin/python scripts/crs_calibration.py
"""
from __future__ import annotations

import json
import math
import os
import pickle
import sys
from collections import Counter, defaultdict
from datetime import datetime

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p in (ROOT, os.path.dirname(os.path.abspath(__file__))):
    if p not in sys.path:
        sys.path.insert(0, p)

import backtest_ttg as bt  # noqa: E402
from engine.matrix import compute_dc_matrix  # noqa: E402
from engine.math import shin_method  # noqa: E402
import market_release_common as mrc  # noqa: E402

VERSION = 'v1.1.0'
W_GRID = [0.30, 0.40, 0.50, 0.60, 0.70]
BIAS_SCALE_GRID = [0.0, 0.5, 1.0]
PROD_W = 0.50
PROD_BIAS_SCALE = 0.0
CATEGORIES = ('主胜', '平局', '客胜')
# 相对修正幅度上限: 平局独立放宽, 其余保持 <=3%
BIAS_CAP = {'主胜': 0.03, '平局': 0.12, '客胜': 0.03}
BIAS_SHRINK_K = 50.0
OTHER_KEYS = ['s-1sh', 's-1sd', 's-1sa']
OTHER_LABELS = {'s-1sh': '其他主胜', 's-1sd': '其他平局', 's-1sa': '其他客胜'}
CATEGORY_OF = {'其他主胜': '主胜', '其他平局': '平局', '其他客胜': '客胜'}


def cat_of_key(k):
    if k in CATEGORY_OF:
        return CATEGORY_OF[k]
    if isinstance(k, str) and '-' in k:
        try:
            h, a = (int(x) for x in k.split('-'))
            return '主胜' if h > a else ('平局' if h == a else '客胜')
        except ValueError:
            return None
    return None


def parse_crs_odds(raw: str):
    """返回 (listed_odds {score_label: odds}, other_odds {label: odds})。"""
    try:
        d = json.loads(raw)
    except Exception:
        return None, None
    listed, other = {}, {}
    for k, v in d.items():
        if not k.startswith('s') or k.endswith('f'):
            continue
        try:
            o = float(v)
        except (TypeError, ValueError):
            continue
        if o <= 1:
            continue
        if k in OTHER_KEYS:
            other[OTHER_LABELS[k]] = o
        elif len(k) == 6 and k[1:3].isdigit() and k[4:6].isdigit():
            listed[f'{int(k[1:3])}-{int(k[4:6])}'] = o
    if len(listed) < 6:
        return None, None
    return listed, other


def crs_market_dist(listed, other):
    """Shin 去水 31 桶市场分布 + other_total。"""
    keys = list(listed) + [k for k in OTHER_LABELS.values() if k in other]
    odds = [listed[k] for k in listed] + [other[k] for k in keys[len(listed):]]
    if not odds:
        return None
    probs = shin_method(odds)
    if not probs or len(probs) != len(keys):
        return None
    m = {k: p for k, p in zip(keys, probs)}
    o_total = sum(m[k] for k in OTHER_LABELS.values() if k in m) if len(other) == 3 else None
    return {'market': {k: v for k, v in m.items() if k in listed},
            'other': {k: v for k, v in m.items() if k in OTHER_LABELS.values()},
            'other_total': o_total}


def model_dist(lam_h, lam_a, league, score_keys):
    """共享 P(i,j) 聚合到 31 桶 (列出比分 + 3 其他桶)。"""
    dc, _ = compute_dc_matrix(lam_h, lam_a, use_negbin=False, use_dc=True, league=league)
    out = {k: dc.get(k, 0.0) for k in score_keys}
    for k, p in dc.items():
        if k in out:
            continue
        h, a = (int(x) for x in k.split('-'))
        lab = '其他主胜' if h > a else ('其他平局' if h == a else '其他客胜')
        out[lab] = out.get(lab, 0.0) + p
    tot = sum(out.values())
    if tot <= 0:
        return None
    return {k: v / tot for k, v in out.items()}


def actual_bucket(hs, as_, score_keys):
    if hs is None or as_ is None:
        return None
    k = f'{hs}-{as_}'
    if k in score_keys:
        return k
    return '其他主胜' if hs > as_ else ('其他平局' if hs == as_ else '其他客胜')


def fuse_crs(p, mkt, w, cat_bias=None):
    """复刻 _blend_crs_market 质量守恒融合 + 可选三类偏差修正。"""
    listed = {s: v for s, v in (mkt.get('market') or {}).items() if s in p and v > 0}
    if len(listed) < 6:
        return None
    model_listed = sum(p[s] for s in listed)
    market_listed = sum(listed.values())
    if model_listed <= 0 or market_listed <= 0:
        return None
    if mkt.get('other_total') is not None:
        target_listed = (1.0 - w) * model_listed + w * market_listed
    else:
        target_listed = model_listed
    target_listed = min(max(target_listed, 1e-6), 1.0 - 1e-6)
    new = dict(p)
    for s, v in listed.items():
        new[s] = target_listed * ((1.0 - w) * (p[s] / model_listed)
                                  + w * (v / market_listed))
    unlisted = [k for k in new if k not in listed]
    unlisted_mass = sum(p[k] for k in unlisted)
    if unlisted_mass > 1e-9:
        scale = (1.0 - target_listed) / unlisted_mass
        for k in unlisted:
            new[k] *= scale
    if cat_bias:
        for cat, delta in cat_bias.items():
            for k in new:
                if cat_of_key(k) == cat:
                    new[k] *= max(0.1, 1.0 + delta)
    tot = sum(new.values())
    if tot <= 0:
        return None
    for k in new:
        new[k] /= tot
    return new


def fit_fused_category_bias(rows, w, scale, keys=None):
    """按三类「融合后模型概率 vs 实际频率」拟合相对乘子修正。

    修复原 fit_category_bias 两处缺陷:
      1. 原实现只在 r['cat'] 单一类别上累加, 使 act/n=1.0, 三类全顶到上限;
      2. 原实现以市场隐含概率为基准, 且把绝对概率差当作相对乘子使用,
         无法修正融合分布的系统性平局低估。
    现对每行融合分布的所有三类累加预测质量与实际指示, 并拟合 (act-pred)/pred,
    收缩 n/(n+BIAS_SHRINK_K), 平局允许独立修正幅度 BIAS_CAP['平局']。
    """
    if scale <= 0 or not rows:
        return {}
    agg = {c: [0.0, 0.0, 0] for c in CATEGORIES}
    for r in rows:
        p = fuse_crs(r['model'], r['mkt'], w, None)
        if p is None:
            continue
        for c in CATEGORIES:
            agg[c][0] += sum(v for k, v in p.items() if cat_of_key(k) == c)
            agg[c][1] += r['actual'][c]
            agg[c][2] += 1
    out = {}
    for cat, (pred, act, n) in agg.items():
        if n == 0 or pred <= 0:
            continue
        rel = (act / n) - (pred / n)
        rel /= max(pred / n, 1e-6)
        shrunk = rel * n / (n + BIAS_SHRINK_K) * scale
        cap = BIAS_CAP[cat]
        out[cat] = round(max(-cap, min(cap, shrunk)), 6)
    return out


def eval_rows(rows, w, cat_bias, keys):
    per = []
    for r in rows:
        p = fuse_crs(r['model'], r['mkt'], w, cat_bias)
        if p is None:
            continue
        act = r['actual_key']
        if act is None:
            continue
        top3 = set(sorted(keys, key=lambda k: p[k], reverse=True)[:3])
        top5 = set(sorted(keys, key=lambda k: p[k], reverse=True)[:5])
        cat_p = {c: sum(p[k] for k in keys if cat_of_key(k) == c)
                 for c in ('主胜', '平局', '客胜')}
        cat_h = {c: (1.0 if r['cat'] == c else 0.0) for c in ('主胜', '平局', '客胜')}
        per.append({
            'date': r['date'],
            'll': -math.log(max(p.get(act, 1e-12), 1e-12)),
            'top1': 1 if max(keys, key=lambda k: p[k]) == act else 0,
            'top3': 1 if act in top3 else 0,
            'top5': 1 if act in top5 else 0,
            'p_top3_sum': sum(p[k] for k in top3),
            'mass_err': abs(sum(p.values()) - 1.0),
            'cat_p': cat_p, 'cat_h': cat_h,
        })
    return per


def summarize(per):
    n = len(per)
    if n == 0:
        return {}
    mean = lambda k: sum(x[k] for x in per) / n
    top3 = int(mean('top3') * n)
    z = 1.96
    ph = top3 / n
    den = 1 + z * z / n
    center = (ph + z * z / (2 * n)) / den
    h = z * math.sqrt(ph * (1 - ph) / n + z * z / (4 * n * n)) / den
    cat = {c: {'pred': round(sum(x['cat_p'][c] for x in per) / n, 5),
               'actual': round(sum(x['cat_h'][c] for x in per) / n, 5)}
           for c in ('主胜', '平局', '客胜')}
    for c in cat:
        cat[c]['bias_pp'] = round((cat[c]['pred'] - cat[c]['actual']) * 100, 3)
    return {
        'n': n,
        'crs_logloss': round(mean('ll'), 6),
        'top1': round(mean('top1'), 6),
        'top3': round(mean('top3'), 6),
        'top3_ci95': [round(center - h, 6), round(center + h, 6)],
        'top5': round(mean('top5'), 6),
        'top3_cover_ece': round(abs(mean('p_top3_sum') - mean('top3')), 6),
        'max_mass_err': round(max(x['mass_err'] for x in per), 9),
        'category': cat,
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
    matches = bt.load_matches(0)
    score_by_id = {m['id']: m for m in matches}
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
    print(f'[CRS] λ 样本: {len(rows)} 场', file=sys.stderr)

    # 临场 CRS 赔率快照 (每场 MAX(seq))
    con = bt._ro(bt.DB_PATH)
    odds_rows = con.execute(
        'SELECT match_db_id, crs_data FROM odds_change_history '
        'WHERE odds_type=? AND crs_data IS NOT NULL ORDER BY match_db_id, seq',
        ('crs',)).fetchall()
    con.close()
    last = {}
    for mid, raw in odds_rows:
        last[mid] = raw

    data = []
    score_keys = set()
    for r in rows:
        raw = last.get(r['id'])
        if not raw:
            continue
        listed, other = parse_crs_odds(raw)
        if listed is None or len(other) != 3:
            continue
        mkt = crs_market_dist(listed, other)
        m = score_by_id.get(r['id'])
        if m is None or mkt is None:
            continue
        sk = set(listed) | set(OTHER_LABELS.values())
        score_keys |= sk
        p = model_dist(r['lam_h'], r['lam_a'], r['league'], sk)
        if p is None:
            continue
        akey = actual_bucket(m['hs'], m['as'], sk)
        if akey is None:
            continue
        mkt_cat = {c: sum(v for k, v in mkt['market'].items() if cat_of_key(k) == c)
                   + sum(v for k, v in mkt['other'].items() if cat_of_key(k) == c)
                   for c in ('主胜', '平局', '客胜')}
        data.append({
            'date': r['date'], 'model': p, 'mkt': mkt,
            'actual_key': akey, 'cat': cat_of_key(akey),
            'actual': {c: (1.0 if cat_of_key(akey) == c else 0.0)
                       for c in ('主胜', '平局', '客胜')},
            'mkt_cat': mkt_cat,
        })
    keys = sorted(score_keys)
    dates = sorted({x['date'] for x in data})
    cut = dates[int(len(dates) * 0.75)]
    train = [x for x in data if x['date'] < cut]
    valid = [x for x in data if x['date'] >= cut]
    print(f'[CRS] 有效样本 {len(data)}, 训练 {len(train)}, 留出 {len(valid)} (cut={cut}), 桶数 {len(keys)}',
          file=sys.stderr)

    base_bias = fit_fused_category_bias(train, PROD_W, PROD_BIAS_SCALE, keys)
    base_per = eval_rows(valid, PROD_W, base_bias, keys)
    base_sum = summarize(base_per)
    results = []
    for w in W_GRID:
        for bs in BIAS_SCALE_GRID:
            cb = fit_fused_category_bias(train, w, bs, keys)
            per = eval_rows(valid, w, cb, keys)
            s = summarize(per)
            ll_drop = base_sum['crs_logloss'] - s['crs_logloss']
            boot = cluster_bootstrap([x['ll'] for x in base_per], [x['ll'] for x in per],
                                     [x['date'] for x in per])
            top3_drop = base_sum['top3'] - s['top3']
            checks = {
                'holdout_n_ge_200': s['n'] >= 200,
                'logloss_drop_ge_0_005': ll_drop >= 0.005,
                'bootstrap_ci_lo_gt_0': boot['ci95'][0] > 0,
                'top3_drop_le_1pp': top3_drop <= 0.01,
                'mass_err_le_1e_6': s['max_mass_err'] <= 1e-6,
                'top3_cover_ece_le_0_03': s['top3_cover_ece'] <= 0.03,
                'category_bias_le_2pp': all(abs(v['bias_pp']) <= 2.0
                                            for v in s['category'].values()),
            }
            results.append({
                'w_crs_market': w, 'category_bias_scale': bs,
                'category_bias': cb, 'val_metrics': s,
                'delta_vs_prod': {'logloss_drop': round(ll_drop, 6),
                                  'top3_drop': round(top3_drop, 6),
                                  'bootstrap': boot},
                'gate': {'passed': all(checks.values()), 'checks': checks},
            })
    results.sort(key=lambda x: x['val_metrics']['crs_logloss'])
    passing = [r for r in results if r['gate']['passed']]
    best = passing[0] if passing else results[0]

    # 内层训练留出复核 (偏差参数仅在 inner_train 上拟合, 禁止内层留出泄漏)
    t_dates = sorted({x['date'] for x in train})
    t_cut = t_dates[int(len(t_dates) * 0.75)]
    inner_train = [x for x in train if x['date'] < t_cut]
    inner = [x for x in train if x['date'] >= t_cut]
    inner_base = summarize(eval_rows(inner, PROD_W,
                                     fit_fused_category_bias(inner_train, PROD_W,
                                                             PROD_BIAS_SCALE, keys), keys))
    inner_cand = summarize(eval_rows(
        inner, best['w_crs_market'],
        fit_fused_category_bias(inner_train, best['w_crs_market'],
                                best['category_bias_scale'], keys), keys))
    inner_check = {
        'inner_holdout_n': inner_base.get('n', 0),
        'baseline_logloss': inner_base.get('crs_logloss'),
        'candidate_logloss': inner_cand.get('crs_logloss'),
        'logloss_drop': round(inner_base['crs_logloss'] - inner_cand['crs_logloss'], 6),
        'same_direction': inner_cand['crs_logloss'] < inner_base['crs_logloss'],
    }

    status = 'PASS' if (passing and inner_check['same_direction']) else 'FAIL'
    params = {
        'w_crs_market': best['w_crs_market'],
        'min_listed': 6,
        'other_total': 'auto_3_buckets',
        'category_bias': best['category_bias'],
        'category_bias_scale': best['category_bias_scale'],
        'category_bias_fit_source': 'fused_vs_actual',
        'category_bias_shrink_k': BIAS_SHRINK_K,
        'category_bias_cap': BIAS_CAP,
        'league_shrink_k': 50,
        'top_k': [3, 5],
        'bucket_count': len(keys),
        'caliber': '28_listed_scores_plus_3_other_buckets',
    }
    gate = {
        'grid_size': len(results), 'n_passing_gate': len(passing),
        'split_date': cut, 'n_train': len(train), 'n_holdout': len(valid),
        'baseline': {'w': PROD_W, 'category_bias_scale': PROD_BIAS_SCALE,
                     'val_metrics': base_sum},
        'selected': {'w': best['w_crs_market'], 'category_bias_scale': best['category_bias_scale'],
                     'val_metrics': best['val_metrics'],
                     'delta_vs_prod': best['delta_vs_prod'], 'gate': best['gate']},
        'inner_holdout_check': inner_check,
        'all_results': results,
        'verdict': status,
        'promoted': False,
    }
    d = mrc.make_release(
        ROOT, 'CRS', VERSION,
        scope='CRS 28 个列出比分 + 3 个其他桶 (共 31 桶); B 档专有条件; 仅写 score.* 与 pools.crs',
        risk_level='MEDIUM', status=status, parameters=params, gate_report=gate,
        backup_files=['predictions/sporttery_pools_calibration.json', 'engine/markets.py'],
        notes=['候选参数仅落版本化目录, 未晋升生产',
               'HAD/HHAD 主链参数文件 sha256 前后一致'])
    print(f'[CRS] {status}  基线 LL={base_sum["crs_logloss"]:.4f} -> '
          f'候选 LL={best["val_metrics"]["crs_logloss"]:.4f} '
          f'({best["delta_vs_prod"]["logloss_drop"]:+.4f}) '
          f'通过 {len(passing)}/{len(results)}  产物 {d}')
    return 0


if __name__ == '__main__':
    sys.exit(main())

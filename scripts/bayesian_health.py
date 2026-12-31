#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""贝叶斯健康度巡检 (B-P2-4, 只读)

把"贝叶斯"相关指标从"写了没人看"变为可持续监控, 输出四块:
  1) posterior_ci 覆盖率: pred_*.json 中 had.posterior_ci 是否包含 final
     (向量覆盖=三个方向同时包含; 分方向覆盖), 按 n_eff 分箱; 并用当前
     dirichlet 参数重算 CI 覆盖率作为对照 (存量文件可能生成于 B-P0-1 之前);
  2) 反馈触发分布: 基于 regression.db verify_history 的全局命中率设定层次先验,
     计算各联赛 / 各方向 / 高置信组 (>=4.0★) 的 Beta 后验与阈值距离
     (P(θ_group < θ_global) 对 prob_below_global, 高置信 P(θ<0.5/0.45/0.40)
     对 warning/severe 阈值), 以及按 engine.feedback_rules 是否触发/扣星;
  3) HHAD 先验权重与 scope 分布: pred_*.json 中 prob_state.hhad.matrix_sources
     的 line_prior 落盘率; 并用 historical_odds.db 最近样本按当前 HHAD 先验
     实现重算 scope (exact/side/none) 与 n_eff / w_prior 分布;
  4) skill_state.json 与 verify_history 的 bayes 一致性: 用同一层次先验口径
     从 verify_history 重算整体 bayesian_hit_rate, 与 skill_state['bayes'] 对比。

本脚本只读 (SQLite mode=ro, JSON 只读), 不写库、不改任何生产文件。

用法:
  python scripts/bayesian_health.py
  python scripts/bayesian_health.py --json
  python scripts/bayesian_health.py --files 20 --hhad-sample 80
"""
import argparse
import glob
import json
import math
import os
import sqlite3
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from data.feedback import _load_feedback_agg  # noqa: E402
from engine.bma_weights import dirichlet_ci_from_sources  # noqa: E402
from engine.bayesian_config import load_bayesian_params  # noqa: E402
from engine.feedback_rules import get_feedback_rules  # noqa: E402
from engine.market_data import build_hhad_prior  # noqa: E402
from verification.db_utils import latest_verified_history_filter  # noqa: E402
from verification.stats import bayesian_hit_rate, beta_cdf  # noqa: E402

NEFF_BANDS = [
    ('<50', 0.0, 50.0),
    ('50-150', 50.0, 150.0),
    ('150-500', 150.0, 500.0),
    ('>=500', 500.0, float('inf')),
]


def _percentile(values, q):
    if not values:
        return None
    vals = sorted(values)
    pos = (len(vals) - 1) * q
    lo = int(math.floor(pos))
    hi = min(lo + 1, len(vals) - 1)
    out = vals[lo] + (vals[hi] - vals[lo]) * (pos - lo)
    return round(out, 3)


def _dist(values, digits=3):
    if not values:
        return {'n': 0}
    return {'n': len(values),
            'p10': _percentile(values, 0.10),
            'p50': _percentile(values, 0.50),
            'p90': _percentile(values, 0.90),
            'mean': round(sum(values) / len(values), digits)}


def _iter_pred_records(pred_dir, max_files=0):
    files = sorted(glob.glob(os.path.join(pred_dir, 'pred_*.json')))
    if max_files and max_files > 0:
        files = files[-max_files:]
    for fn in files:
        try:
            with open(fn, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except Exception:
            continue
        res = data.get('results') or {}
        items = res.values() if isinstance(res, dict) else res
        for m in items:
            if isinstance(m, dict):
                yield fn, m


# ---------------------------------------------------------------- 1) posterior_ci
def posterior_ci_section(pred_dir, params, max_files=0):
    files = sorted(glob.glob(os.path.join(pred_dir, 'pred_*.json')))
    if max_files and max_files > 0:
        files = files[-max_files:]
    n_records = 0
    n_with_ci = 0
    vec_cov = 0
    dim_total = 0
    dim_cov = 0
    bins = {label: {'n': 0, 'covered': 0, 'halfwidths': []}
            for label, _lo, _hi in NEFF_BANDS}
    re_records = 0
    re_cov = 0
    dcfg = params.get('dirichlet') or {}
    for _fn, m in _iter_pred_records(pred_dir, max_files):
        n_records += 1
        had = ((m.get('prob_state') or {}).get('had') or {})
        ci = had.get('posterior_ci')
        final = had.get('final')
        sources = had.get('sources') or {}
        if ci and final and len(final) == 3 and len(ci.get('ci_95') or []) == 3:
            n_with_ci += 1
            ok_flags = [lo <= x <= hi for (lo, hi), x in zip(ci['ci_95'], final)]
            all_ok = all(ok_flags)
            vec_cov += 1 if all_ok else 0
            dim_total += 3
            dim_cov += sum(1 for f in ok_flags if f)
            n_eff = ci.get('n_eff')
            if n_eff is not None:
                for label, lo_n, hi_n in NEFF_BANDS:
                    if lo_n <= float(n_eff) < hi_n:
                        ent = bins[label]
                        ent['n'] += 1
                        ent['covered'] += 1 if all_ok else 0
                        ent['halfwidths'].append(
                            sum((hi - lo) for lo, hi in ci['ci_95']) / 6.0)
                        break
        srcs = [sources[k] for k in ('market', 'power', 'poisson', 'elo')
                if isinstance(sources.get(k), list) and len(sources[k]) == 3]
        if final and len(final) == 3 and len(srcs) >= 2:
            re = dirichlet_ci_from_sources(srcs, final, params=dcfg)
            if re:
                re_records += 1
                if all(lo <= x <= hi for (lo, hi), x in zip(re['ci'], final)):
                    re_cov += 1

    by_band = []
    for label, _lo, _hi in NEFF_BANDS:
        ent = bins[label]
        by_band.append({
            'band': label, 'n': ent['n'], 'covered': ent['covered'],
            'rate': round(ent['covered'] / ent['n'], 4) if ent['n'] else None,
            'median_halfwidth': _percentile(ent['halfwidths'], 0.5),
        })
    out = {
        'files': len(files),
        'records': n_records,
        'with_ci': n_with_ci,
        'missing_ci': n_records - n_with_ci,
        'vector_coverage': {
            'covered': vec_cov, 'n': n_with_ci,
            'rate': round(vec_cov / n_with_ci, 4) if n_with_ci else None,
        },
        'dim_coverage': {
            'covered': dim_cov, 'n': dim_total,
            'rate': round(dim_cov / dim_total, 4) if dim_total else None,
        },
        'by_n_eff': by_band,
        'recomputed_current_params': {
            'covered': re_cov, 'n': re_records,
            'rate': round(re_cov / re_records, 4) if re_records else None,
            'correlation_discount': dcfg.get('correlation_discount'),
        },
    }
    if n_with_ci and vec_cov < n_with_ci:
        out['note'] = ('存量 pred_*.json 可能生成于 B-P0-1 修复前 (CI 中心为 α 均值); '
                       '按当前 dirichlet 参数重算的覆盖率见 recomputed_current_params')
    return out


# ---------------------------------------------------------------- 2) 反馈触发
def _group_feedback(hits, rules, global_rate, prior_alpha, prior_beta,
                    samples_key, prob_key):
    n = len(hits)
    h = sum(1 for x in hits if x)
    b = bayesian_hit_rate(h, n, prior_alpha, prior_beta)
    p_below = beta_cdf(global_rate, b['post_alpha'], b['post_beta'])
    return {
        'n': n, 'hits': h,
        'hit_rate': round(h / n, 4) if n else None,
        'posterior_mean': b['posterior_mean'],
        'ci95': [b['ci_lower'], b['ci_upper']],
        'p_below_global': round(p_below, 4),
        samples_key: n, prob_key: round(p_below, 4),
    }


def feedback_section(reg_db, rules):
    if not os.path.exists(reg_db):
        return {'error': f'regression.db 不存在: {reg_db}'}
    agg = _load_feedback_agg(reg_db)
    if not agg:
        return {'error': '有效样本不足 (<3), 无法计算反馈分布'}
    all_hits = agg['all_hits']
    total = len(all_hits)
    hits = sum(1 for x in all_hits if x)
    global_rate = hits / total if total else 0.0
    ps = float(rules.get('prior_strength', 5.0))
    prior_alpha = global_rate * ps
    prior_beta = (1.0 - global_rate) * ps
    threshold = float(rules['prob_below_global'])
    ms = rules['min_samples']

    leagues = []
    for lg, hits_list in agg['by_league'].items():
        item = _group_feedback(hits_list, rules, global_rate,
                               prior_alpha, prior_beta,
                               'league_samples', 'league_p_below_global')
        item['league'] = lg or '未知'
        item['threshold'] = threshold
        item['min_samples'] = int(ms['league'])
        item['distance_to_trigger'] = round(item['p_below_global'] - threshold, 4)
        item['would_trigger'] = bool(item['n'] >= ms['league']
                                     and item['p_below_global'] >= threshold)
        item['samples_short'] = max(0, int(ms['league']) - item['n'])
        leagues.append(item)
    leagues.sort(key=lambda x: (-x['n'], x['league']))

    directions = []
    for d, hits_list in agg['by_dir'].items():
        item = _group_feedback(hits_list, rules, global_rate,
                               prior_alpha, prior_beta,
                               'direction_samples', 'direction_p_below_global')
        item['direction'] = d
        item['threshold'] = threshold
        item['min_samples'] = int(ms['direction'])
        item['distance_to_trigger'] = round(item['p_below_global'] - threshold, 4)
        item['would_trigger'] = bool(item['n'] >= ms['direction']
                                     and item['p_below_global'] >= threshold)
        item['samples_short'] = max(0, int(ms['direction']) - item['n'])
        directions.append(item)
    directions.sort(key=lambda x: -x['n'])

    hc = agg['high_conf']
    hc_n = len(hc)
    hc_hits = sum(1 for x in hc if x)
    hc_b = bayesian_hit_rate(hc_hits, hc_n, prior_alpha, prior_beta)
    lv = (float(rules['high_conf_warning_level']),
          float(rules['high_conf_severe_level']),
          float(rules['high_conf_cap_level']))
    p50 = beta_cdf(lv[0], hc_b['post_alpha'], hc_b['post_beta'])
    p45 = beta_cdf(lv[1], hc_b['post_alpha'], hc_b['post_beta'])
    p40 = beta_cdf(lv[2], hc_b['post_alpha'], hc_b['post_beta'])
    warn_p = float(rules['warning_prob'])
    sev_p = float(rules['severe_prob'])
    triggers = []
    if hc_n >= ms['high_conf']:
        if p50 >= warn_p:
            triggers.append('calibration_warning')
        if p45 >= sev_p:
            triggers.append('high_conf_45')
        if p40 >= sev_p:
            triggers.append('high_conf_40')
    penalty = min(len(triggers) * float(rules['penalty_per_trigger']),
                  float(rules['max_penalty_per_match']))
    high_conf = {
        'n': hc_n, 'hits': hc_hits,
        'hit_rate': round(hc_hits / hc_n, 4) if hc_n else None,
        'posterior_mean': hc_b['posterior_mean'],
        'ci95': [hc_b['ci_lower'], hc_b['ci_upper']],
        'p_below_50': round(p50, 4), 'p_below_45': round(p45, 4),
        'p_below_40': round(p40, 4),
        'thresholds': {'warning_prob': warn_p, 'severe_prob': sev_p,
                       'levels': {'warning': lv[0], 'severe': lv[1],
                                  'cap': lv[2]},
                       'min_samples': int(ms['high_conf'])},
        'distance': {
            'p_below_50_to_warning': round(p50 - warn_p, 4),
            'p_below_45_to_severe': round(p45 - sev_p, 4),
            'p_below_40_to_severe': round(p40 - sev_p, 4),
        },
        'triggers': triggers,
        'penalty_stars': round(penalty, 2),
        'cap_score': float(rules['cap_score']) if 'high_conf_40' in triggers else None,
        'samples_short': max(0, int(ms['high_conf']) - hc_n),
    }

    return {
        'overall': {'n': total, 'hits': hits,
                    'rate': round(global_rate, 4)},
        'hier_prior': {'prior_strength': ps,
                       'prior_alpha': round(prior_alpha, 4),
                       'prior_beta': round(prior_beta, 4)},
        'rules': {'prob_below_global': threshold,
                  'min_samples': ms,
                  'penalty_per_trigger': rules['penalty_per_trigger'],
                  'max_penalty_per_match': rules['max_penalty_per_match']},
        'leagues': leagues,
        'directions': directions,
        'high_conf': high_conf,
        'trigger_counts': {
            'leagues_would_trigger': sum(1 for x in leagues if x['would_trigger']),
            'leagues_total': len(leagues),
            'directions_would_trigger': sum(1 for x in directions if x['would_trigger']),
            'directions_total': len(directions),
            'high_conf_triggers': len(triggers),
        },
    }


# ---------------------------------------------------------------- 3) HHAD 先验
def hhad_prior_section(pred_dir, hist_db, params, max_files=0,
                       sample_n=120, days=180):
    # 3a) 落盘率 (存量 pred 文件)
    records = matrix_src = line_prior = 0
    key_counts = {}
    for _fn, m in _iter_pred_records(pred_dir, max_files):
        records += 1
        ms = ((m.get('prob_state') or {}).get('hhad') or {}).get('matrix_sources')
        if isinstance(ms, dict) and ms:
            matrix_src += 1
            for k in ms:
                key_counts[k] = key_counts.get(k, 0) + 1
            if 'line_prior' in ms:
                line_prior += 1

    # 3b) 用 historical_odds.db 最近样本重算 scope / n_eff / w_prior
    cfg = dict(params.get('hhad_prior') or {})
    out_est = {'available': False, 'reason': ''}
    if not os.path.exists(hist_db):
        out_est['reason'] = f'历史库不存在: {hist_db}'
        return {'persisted': {'records': records, 'with_matrix_sources': matrix_src,
                              'with_line_prior': line_prior,
                              'source_key_counts': key_counts},
                'estimated': out_est}
    conn = sqlite3.connect(f'file:{hist_db}?mode=ro', uri=True)
    try:
        row = conn.execute(
            'SELECT MAX(match_date) FROM historical_matches '
            'WHERE sp_goal_line IS NOT NULL AND home_score IS NOT NULL').fetchone()
        max_date = row[0] if row else None
        if not max_date:
            out_est['reason'] = 'historical_matches 无可用样本'
            return {'persisted': {'records': records,
                                  'with_matrix_sources': matrix_src,
                                  'with_line_prior': line_prior,
                                  'source_key_counts': key_counts},
                    'estimated': out_est}
        cutoff = max_date
        min_date = (time.strftime(
            '%Y-%m-%d',
            time.localtime(time.mktime(time.strptime(cutoff, '%Y-%m-%d'))
                           - days * 86400)))
        candidates = conn.execute(
            'SELECT match_date, league, sp_goal_line FROM historical_matches '
            "WHERE sp_goal_line IS NOT NULL AND league IS NOT NULL AND league != '' "
            'AND match_date >= ? AND match_date <= ? '
            'ORDER BY match_date DESC, id DESC', (min_date, cutoff)).fetchall()
        if not candidates:
            out_est['reason'] = f'{min_date}..{cutoff} 无带盘口样本'
            return {'persisted': {'records': records,
                                  'with_matrix_sources': matrix_src,
                                  'with_line_prior': line_prior,
                                  'source_key_counts': key_counts},
                    'estimated': out_est}
        stride = max(1, int(math.ceil(len(candidates) / float(sample_n))))
        picked = candidates[::stride][:sample_n]

        def _conn():
            return sqlite3.connect(f'file:{hist_db}?mode=ro', uri=True)

        scopes = {'exact': 0, 'side': 0, 'none': 0}
        neff_all, neff_exact, neff_side = [], [], []
        w_all, w_exact, w_side = [], [], []
        w_cap = float(cfg.get('weight_cap', 0.15))
        k_shrink = float(cfg.get('k_shrink', 150.0))
        side_disc = float(cfg.get('side_weight_discount', 0.5))
        for mdate, league, gl in picked:
            res = build_hhad_prior(float(gl), league, mdate, _conn, params=cfg)
            if res is None:
                scopes['none'] += 1
                continue
            scope = res['scope']
            scopes[scope] = scopes.get(scope, 0) + 1
            n_eff = float(res.get('n_eff') or 0.0)
            w = w_cap * n_eff / (n_eff + k_shrink) if n_eff > 0 else 0.0
            if scope == 'side':
                w *= side_disc
            w = max(0.0, min(w_cap, w))
            neff_all.append(n_eff)
            w_all.append(w)
            (neff_exact if scope == 'exact' else neff_side).append(n_eff)
            (w_exact if scope == 'exact' else w_side).append(w)
        total = len(picked)
        out_est = {
            'available': True,
            'window': [min_date, cutoff],
            'sampled': total,
            'stride': stride,
            'candidates': len(candidates),
            'scope_distribution': {
                k: {'n': v, 'rate': round(v / total, 4) if total else None}
                for k, v in scopes.items()
            },
            'n_eff': {k: _dist(v) for k, v in (
                ('all', neff_all), ('exact', neff_exact), ('side', neff_side))},
            'w_prior': {k: _dist(v) for k, v in (
                ('all', w_all), ('exact', w_exact), ('side', w_side))},
            'params': {'weight_cap': w_cap, 'k_shrink': k_shrink,
                       'side_weight_discount': side_disc,
                       'min_n': cfg.get('min_n'),
                       'half_life_days': cfg.get('half_life_days')},
        }
    finally:
        conn.close()
    return {
        'persisted': {'records': records, 'with_matrix_sources': matrix_src,
                      'with_line_prior': line_prior,
                      'source_key_counts': key_counts},
        'estimated': out_est,
    }


# ---------------------------------------------------------------- 4) skill_state
def skill_state_section(pred_dir, reg_db, rules):
    path = os.path.join(pred_dir, 'skill_state.json')
    out = {'path': path, 'exists': os.path.exists(path)}
    if not out['exists']:
        out['reason'] = 'skill_state.json 不存在 (尚未运行验证写出)'
        return out
    try:
        with open(path, 'r', encoding='utf-8') as f:
            st = json.load(f)
    except Exception as exc:
        out['reason'] = f'skill_state.json 读取失败: {exc}'
        return out
    out['generated_at'] = st.get('generated_at')
    out['verify_date'] = st.get('verify_date')
    out['n_verified'] = st.get('n_verified')
    saved = st.get('bayes')
    out['skill_bayes'] = saved
    if not os.path.exists(reg_db):
        out['reason'] = f'regression.db 不存在: {reg_db}'
        return out
    vd = out['verify_date']
    conn = sqlite3.connect(f'file:{reg_db}?mode=ro', uri=True)
    try:
        latest = latest_verified_history_filter()
        # 与 v215_verify.write_skill_state 同口径: 该次 verify 批次 (verify_date 当日)
        # 的有效预测样本 + 均匀先验 Beta(1,1)
        row = conn.execute(
            'SELECT COUNT(*), SUM(had_hit) FROM verify_history '
            "WHERE pred_had_dir != '' AND pred_had_dir != '无预测' "
            'AND had_hit IS NOT NULL AND verify_date = ?', (vd,)).fetchone()
        day_total = int(row[0] or 0)
        day_hits = int(row[1] or 0)
        # 累计快照 (仅作背景参考; 生产反馈查询走层次先验)
        crow = conn.execute(
            'SELECT COUNT(*), SUM(had_hit) FROM verify_history '
            "WHERE pred_had_dir != '' AND pred_had_dir != '无预测' "
            'AND had_hit IS NOT NULL AND ' + latest).fetchone()
        cum_total = int(crow[0] or 0)
        cum_hits = int(crow[1] or 0)
        max_vd = conn.execute(
            'SELECT MAX(verify_date) FROM verify_history').fetchone()[0]
    finally:
        conn.close()
    out['verify_history_latest_date'] = max_vd
    out['cumulative'] = {
        'n': cum_total, 'hits': cum_hits,
        'rate': round(cum_hits / cum_total, 4) if cum_total else None,
    }
    if day_total == 0:
        out['reason'] = f'verify_history 无 verify_date={vd} 的有效已验证样本'
        out['consistent'] = None
        return out
    b = bayesian_hit_rate(day_hits, day_total)
    out['recomputed'] = {
        'scope': 'verify_date 当日批次 (均匀先验, 同 v215_verify)',
        'verify_date': vd,
        'n': day_total, 'hits': day_hits,
        'posterior_mean': b['posterior_mean'],
        'post_alpha': b['post_alpha'],
        'post_beta': b['post_beta'],
        'ci95': [b['ci_lower'], b['ci_upper']],
    }
    diffs = {}
    if isinstance(saved, dict):
        for key, tol in (('posterior_mean', 5e-4), ('post_alpha', 5e-3),
                         ('post_beta', 5e-3), ('n', 0)):
            sv = saved.get(key)
            rv = b.get(key) if key != 'n' else day_total
            if isinstance(sv, (int, float)) and isinstance(rv, (int, float)):
                d = abs(float(sv) - float(rv))
                if d > tol:
                    diffs[key] = {'skill_state': sv, 'recomputed': rv,
                                  'diff': round(d, 4)}
            elif sv != rv:
                diffs[key] = {'skill_state': sv, 'recomputed': rv}
    else:
        diffs['bayes'] = {'skill_state': saved, 'recomputed': b}
    out['diffs'] = diffs
    out['consistent'] = not diffs
    if diffs:
        out['note'] = ('已按 skill_state.verify_date 当日批次 + 均匀先验对比; '
                       '若该日 verify_history 已重算/覆盖, 差异可解释')
    return out


# ---------------------------------------------------------------- 输出
def build_report(args):
    params = load_bayesian_params()
    rules = get_feedback_rules()
    return {
        'schema': 'bayesian_health.v1',
        'generated_at': time.strftime('%Y-%m-%d %H:%M:%S'),
        'posterior_ci': posterior_ci_section(args.pred_dir, params, args.files),
        'feedback': feedback_section(args.reg_db, rules),
        'hhad_prior': hhad_prior_section(args.pred_dir, args.hist_db, params,
                                         args.files, args.hhad_sample,
                                         args.hhad_days),
        'skill_state': skill_state_section(args.pred_dir, args.reg_db, rules),
    }


def _fmt_rate(v):
    return 'n/a' if v is None else f'{v * 100:.1f}%'


def print_report(rep):
    print('=== 贝叶斯健康度巡检 (只读) ===')
    pc = rep['posterior_ci']
    print('\n[1] posterior_ci 覆盖率')
    print(f"  文件 {pc['files']} 个 / 预测记录 {pc['records']} 条 / 含 CI {pc['with_ci']} 条"
          f" (缺 CI {pc['missing_ci']} 条)")
    vc = pc['vector_coverage']
    dc = pc['dim_coverage']
    print(f"  存量 CI 覆盖: 向量 {vc['covered']}/{vc['n']} ({_fmt_rate(vc['rate'])})"
          f" | 分方向 {dc['covered']}/{dc['n']} ({_fmt_rate(dc['rate'])})")
    for b in pc['by_n_eff']:
        if b['n']:
            print(f"    n_eff {b['band']:>8}: n={b['n']:4d} 覆盖 {_fmt_rate(b['rate'])}"
                  f" 中位半宽 {b['median_halfwidth']}")
    rc = pc['recomputed_current_params']
    print(f"  按当前参数 (discount={rc['correlation_discount']}) 重算: "
          f"{rc['covered']}/{rc['n']} ({_fmt_rate(rc['rate'])})")
    if pc.get('note'):
        print(f"  注: {pc['note']}")

    fb = rep['feedback']
    print('\n[2] 历史反馈触发分布 (层次先验 Beta)')
    if 'error' in fb:
        print(f"  不可用: {fb['error']}")
    else:
        ov = fb['overall']
        hp = fb['hier_prior']
        print(f"  全局: n={ov['n']} 命中={ov['hits']} 命中率={_fmt_rate(ov['rate'])}"
              f" | 先验 Beta({hp['prior_alpha']:.2f},{hp['prior_beta']:.2f})"
              f" strength={hp['prior_strength']}")
        thr = fb['rules']['prob_below_global']
        print(f"  联赛组 (阈值 P(θ组<θ全局)>={thr}, 最小样本 {fb['rules']['min_samples']['league']}):")
        for x in fb['leagues'][:12]:
            flag = '触发' if x['would_trigger'] else (
                f"样本差{x['samples_short']}" if x['samples_short'] > 0 else '正常')
            print(f"    {x['league'][:8]:<8} n={x['n']:3d} 命中率={_fmt_rate(x['hit_rate']):>6}"
                  f" 后验={_fmt_rate(x['posterior_mean']):>6} p_below={x['p_below_global']:.3f}"
                  f" 距阈值{x['distance_to_trigger']:+.3f} {flag}")
        rest = fb['leagues'][12:]
        if rest:
            trig_rest = sum(1 for x in rest if x['would_trigger'])
            print(f"    …其余 {len(rest)} 个联赛 (触发 {trig_rest} 个, 详见 --json)")
        print(f"  方向组 (阈值 {thr}, 最小样本 {fb['rules']['min_samples']['direction']}):")
        for x in fb['directions']:
            flag = '触发' if x['would_trigger'] else (
                f"样本差{x['samples_short']}" if x['samples_short'] > 0 else '正常')
            print(f"    {x['direction']:<4} n={x['n']:3d} 命中率={_fmt_rate(x['hit_rate']):>6}"
                  f" 后验={_fmt_rate(x['posterior_mean']):>6} p_below={x['p_below_global']:.3f}"
                  f" 距阈值{x['distance_to_trigger']:+.3f} {flag}")
        hc = fb['high_conf']
        print(f"  高置信(>=4.0★): n={hc['n']} 命中率={_fmt_rate(hc['hit_rate'])}"
              f" 后验={_fmt_rate(hc['posterior_mean'])}"
              f" P(θ<0.50)={hc['p_below_50']:.3f} P(θ<0.45)={hc['p_below_45']:.3f}"
              f" P(θ<0.40)={hc['p_below_40']:.3f}")
        print(f"    距阈值(警告/严重): {hc['distance']['p_below_50_to_warning']:+.3f} / "
              f"{hc['distance']['p_below_45_to_severe']:+.3f} / "
              f"{hc['distance']['p_below_40_to_severe']:+.3f}"
              f" | 触发={hc['triggers'] or '无'} 扣星={hc['penalty_stars']}"
              f" cap={hc['cap_score']}")

    hp = rep['hhad_prior']
    print('\n[3] HHAD 先验 (line_prior) 权重与 scope 分布')
    ps = hp['persisted']
    print(f"  落盘: pred 记录 {ps['records']} 条, 有 matrix_sources {ps['with_matrix_sources']} 条,"
          f" 含 line_prior {ps['with_line_prior']} 条"
          f" | 源键计数={ps['source_key_counts']}")
    est = hp['estimated']
    if not est.get('available'):
        print(f"  重算估计不可用: {est.get('reason')}")
    else:
        sc = est['scope_distribution']
        print(f"  最近样本估计: 窗口 {est['window'][0]}..{est['window'][1]}, "
              f"候选 {est['candidates']} 抽样 {est['sampled']} (步长 {est['stride']})")
        print("    scope: " + ' '.join(
            f"{k}={v['n']}({_fmt_rate(v['rate'])})" for k, v in sc.items()))
        for name in ('n_eff', 'w_prior'):
            d = est[name]
            line = f"    {name}: "
            for scope in ('all', 'exact', 'side'):
                x = d[scope]
                if x.get('n'):
                    line += (f"{scope}[n={x['n']} p10={x['p10']} p50={x['p50']}"
                             f" p90={x['p90']}] ")
            print(line.rstrip())
        pr = est['params']
        print(f"    参数: weight_cap={pr['weight_cap']} k_shrink={pr['k_shrink']}"
              f" side_discount={pr['side_weight_discount']} min_n={pr['min_n']}"
              f" half_life_days={pr['half_life_days']}")

    sk = rep['skill_state']
    print('\n[4] skill_state.json 与 verify_history 的 bayes 一致性')
    if not sk.get('exists'):
        print(f"  {sk.get('reason')}")
    elif 'recomputed' not in sk:
        print(f"  {sk.get('reason', '不可用')}")
    else:
        rc = sk['recomputed']
        cu = sk.get('cumulative') or {}
        print(f"  skill_state: verify_date={sk.get('verify_date')} "
              f"generated_at={sk.get('generated_at')} n_verified={sk.get('n_verified')}")
        print(f"  重算 verify_date 当日批次: n={rc['n']} 命中={rc['hits']} "
              f"均值={rc['posterior_mean']} α={rc['post_alpha']} β={rc['post_beta']}"
              f" | 累计: n={cu.get('n')} 命中={cu.get('hits')} 率={_fmt_rate(cu.get('rate'))}")
        if sk.get('consistent'):
            print("  ✓ [OK] 当日批次 bayes 一致")
        else:
            print(f"  ⚠ [DIFF] {json.dumps(sk.get('diffs'), ensure_ascii=False)}")
            if sk.get('note'):
                print(f"    注: {sk['note']}")


def main(argv=None):
    ap = argparse.ArgumentParser(description='贝叶斯健康度巡检 (只读)')
    ap.add_argument('--pred-dir', default=os.path.join(ROOT, 'predictions'))
    ap.add_argument('--reg-db', default=os.path.join(ROOT, 'predictions', 'regression.db'))
    ap.add_argument('--hist-db', default=os.path.join(ROOT, 'predictions', 'historical_odds.db'))
    ap.add_argument('--files', type=int, default=0, help='只取最近 N 个 pred_*.json (0=全部)')
    ap.add_argument('--hhad-sample', type=int, default=120,
                    help='HHAD 先验重算抽样场数 (默认 120)')
    ap.add_argument('--hhad-days', type=int, default=180,
                    help='HHAD 先验重算取样窗口天数 (默认 180)')
    ap.add_argument('--json', action='store_true', help='仅输出 JSON')
    ap.add_argument('--out', default='', help='可选: 将 JSON 报告写入指定路径')
    args = ap.parse_args(argv)
    rep = build_report(args)
    if args.out:
        with open(args.out, 'w', encoding='utf-8') as f:
            json.dump(rep, f, ensure_ascii=False, indent=1)
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=1))
    else:
        print_report(rep)
    return 0


if __name__ == '__main__':
    sys.exit(main())

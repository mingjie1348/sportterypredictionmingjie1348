#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""backtest_xg.py — xG 输入口径只读回测与严格 as-of 影子 A/B。

库内 team_xg = W*射门回归代理 + (1-W)*实际进球，默认 W=0.5、窗口 40 场。
旧存储代理可能由跨切分数据的回归/联赛校准生成，不能直接当作时间外证据。

--strict-asof 会按每个历史比赛日之前的数据重新拟合射门回归和联赛校准，
并在冻结特征上执行同一 λ 链路。调参只看 [valid-from, split)，确认只看
[split, valid-to)；主 A/B 固定 W=0.5、等权，比较旧存储代理与严格代理。
--overperf-ab 固定 W=0.5、等权，在 [valid-from, valid-to) 比较正超额回调开/关。

该脚本不包含 HAD/HHAD 市场锚和最终选场策略，结论仅作影子参考，不自动上线。

用法
----
  python scripts/backtest_xg.py --strict-asof
  python scripts/backtest_xg.py --strict-asof --json
  python scripts/backtest_xg.py --strict-asof --overperf-ab --valid-from 2024-01-01 --json
"""
import argparse
import bisect
import json
import math
import os
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime, timezone

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from engine.lambda_model import opponent_adjusted_lambdas  # noqa: E402
from engine.rule_gates import FORWARD_MIN_N  # noqa: E402
from scripts.xg_asof import XgRow, reconstruct_asof  # noqa: E402

DEFAULT_DB = os.path.join(ROOT, 'predictions', 'historical_odds.db')
MAXG = 8
W_GRID = (0.30, 0.40, 0.50, 0.60, 0.70)
HL_GRID = (0, 3, 5, 7, 10)
MIN_LEAGUE_N = 200
MIN_EFFECT = 0.005


def connect_ro(path):
    uri = 'file:%s?mode=ro&immutable=1' % path.replace('\\', '/')
    return sqlite3.connect(uri, uri=True)


def load_rows(conn):
    rows = conn.cursor().execute('''
        SELECT match_date, league, home_team, away_team, home_goals, away_goals,
               home_xg, away_xg, home_xg_shot, away_xg_shot, source,
               home_shots, away_shots, home_sot, away_sot
        FROM team_xg
        WHERE home_xg IS NOT NULL AND away_xg IS NOT NULL
          AND home_xg_shot IS NOT NULL AND away_xg_shot IS NOT NULL
          AND home_xg_shot >= 0 AND away_xg_shot >= 0
          AND home_goals IS NOT NULL AND away_goals IS NOT NULL
          AND home_shots IS NOT NULL AND away_shots IS NOT NULL
          AND home_sot IS NOT NULL AND away_sot IS NOT NULL
          AND home_goals >= 0 AND away_goals >= 0
          AND home_shots >= 0 AND away_shots >= 0
          AND home_sot >= 0 AND away_sot >= 0
          AND home_sot <= home_shots AND away_sot <= away_shots
          AND source IS NOT NULL
        ORDER BY match_date, source, home_team, away_team
    ''').fetchall()
    return [XgRow(*row) for row in rows]


def build_timeline(rows):
    """每队按日期排序: (date, league, gf, ga, shot_for, shot_against)。"""
    timeline = defaultdict(list)
    for row in rows:
        timeline[row.home].append((row.date, row.league, row.home_goals, row.away_goals,
                                   row.home_xg_shot, row.away_xg_shot))
        timeline[row.away].append((row.date, row.league, row.away_goals, row.home_goals,
                                   row.away_xg_shot, row.home_xg_shot))
    out = {}
    for team, seq in timeline.items():
        seq.sort(key=lambda item: item[0])
        out[team] = (seq, [item[0] for item in seq])
    return out


def team_stats(timeline, team, date, league, window, halflife):
    """近 window 场统计；同联赛不足 3 场回退全赛事，与生产一致。"""
    item = timeline.get(team)
    if not item:
        return None
    seq, dates = item
    end = bisect.bisect_left(dates, date)
    pool = seq[max(0, end - window):end]
    lg_pool = [row for row in pool if row[1] == league]
    if len(lg_pool) >= 3:
        pool = lg_pool
    if not pool:
        return None
    n = len(pool)
    if halflife:
        ws = [0.5 ** (age / halflife) for age in range(n - 1, -1, -1)]
    else:
        ws = [1.0] * n
    tw = sum(ws)

    def wmean(index):
        return sum(weight * row[index] for weight, row in zip(ws, pool)) / tw

    return {
        'avg_goals_for': wmean(2), 'avg_goals_against': wmean(3),
        'avg_shot_for': wmean(4), 'avg_shot_against': wmean(5),
        'n_games': n,
    }


def blend(stats, w):
    """任意 W 的混合 xG: goals + W*(shot-goals)。"""
    gf = stats['avg_goals_for'] + w * (stats['avg_shot_for'] - stats['avg_goals_for'])
    ga = stats['avg_goals_against'] + w * (stats['avg_shot_against'] - stats['avg_goals_against'])
    return round(gf, 2), round(ga, 2)


def apply_overperf(lam, op, th=0.3, extra=0.05):
    """复刻生产超额回调；生产先保留两位小数再判断阈值。"""
    op = round(op, 2)
    if op <= th:
        return lam
    adj = min(0.10, op * 0.05)
    if op > 0.5:
        adj += extra
    return lam * (1 - adj)


def poisson_pmf(lam):
    ps = [math.exp(-lam) * lam ** k / math.factorial(k) for k in range(MAXG + 1)]
    return ps, max(0.0, 1.0 - sum(ps))


def wdl_ttg(lam_h, lam_a):
    ph, rh = poisson_pmf(lam_h)
    pa, ra = poisson_pmf(lam_a)
    ph.append(rh)
    pa.append(ra)
    pw = pd = 0.0
    ttg = [0.0] * 8
    for i, pi in enumerate(ph):
        for j, pj in enumerate(pa):
            p = pi * pj
            if i > j:
                pw += p
            elif i == j:
                pd += p
            total = i + j
            ttg[7 if total >= 7 else total] += p
    total = pw + pd + sum(ph[i] * pa[j] for i in range(len(ph)) for j in range(len(pa)) if i < j)
    return (pw / total, pd / total, 1 - (pw + pd) / total), ttg


def match_scores(probs, ttg, hg, ag):
    obs = 0 if hg > ag else (1 if hg == ag else 2)
    nll = -math.log(max(probs[obs], 1e-12))
    o1 = 1.0 if obs <= 0 else 0.0
    o2 = 1.0 if obs <= 1 else 0.0
    rps = ((probs[0] - o1) ** 2 + (probs[0] + probs[1] - o2) ** 2) / 2
    ll = -math.log(max(ttg[min(hg + ag, 7)], 1e-12))
    return nll, rps, ll


def iter_predictions(rows, timeline, league_base, d0, d1, window, halflife, w_of_league,
                     positive_overperf=True, home_adv=None):
    for row in rows:
        if not (d0 <= row.date < d1):
            continue
        sh = team_stats(timeline, row.home, row.date, row.league, window, halflife)
        sa = team_stats(timeline, row.away, row.date, row.league, window, halflife)
        if not sh or not sa:
            continue
        w = w_of_league.get(row.league, 0.5)
        xfh, xga_h = blend(sh, w)
        xfa, xga_a = blend(sa, w)
        base = league_base.get(row.league, 1.3)
        xh = {'avg_xg_for': xfh, 'avg_xg_against': xga_h, 'n_games': sh['n_games']}
        xa = {'avg_xg_for': xfa, 'avg_xg_against': xga_a, 'n_games': sa['n_games']}
        lam_h, lam_a, _ = opponent_adjusted_lambdas(xh, xa, base)
        op_h = round(sh['avg_goals_for'] - xfh, 2)
        op_a = round(sa['avg_goals_for'] - xfa, 2)
        if positive_overperf:
            lam_h = apply_overperf(lam_h, op_h)
            lam_a = apply_overperf(lam_a, op_a)
        if home_adv is not None:
            adv = home_adv.get(row.league, 1.15)
            lam_h *= adv
            lam_a /= adv
        probs, ttg = wdl_ttg(max(0.05, lam_h), max(0.05, lam_a))
        detail = {
            'overperformance_home': op_h,
            'overperformance_away': op_a,
            'triggered': op_h > 0.3 or op_a > 0.3,
            'strong_triggered': op_h > 0.5 or op_a > 0.5,
        }
        yield row.key, row, probs, ttg, detail


def evaluate(rows, timeline, league_base, d0, d1, window, halflife, w_of_league):
    """返回 (n, NLL, RPS, TTG-LL) 与分联赛明细。"""
    tot = [0, 0.0, 0.0, 0.0]
    per_lg = defaultdict(lambda: [0, 0.0, 0.0, 0.0])
    for _key, row, probs, ttg, _detail in iter_predictions(
            rows, timeline, league_base, d0, d1, window, halflife, w_of_league):
        scores = match_scores(probs, ttg, row.home_goals, row.away_goals)
        for index in range(3):
            tot[index + 1] += scores[index]
            per_lg[row.league][index + 1] += scores[index]
        tot[0] += 1
        per_lg[row.league][0] += 1
    return tot, per_lg


def metrics(tot):
    n = tot[0]
    if not n:
        return {'n': 0, 'nll': None, 'rps': None, 'ttg_logloss': None}
    return {
        'n': n,
        'nll': round(tot[1] / n, 6),
        'rps': round(tot[2] / n, 6),
        'ttg_logloss': round(tot[3] / n, 6),
    }


def _empty_paired_metrics():
    return {name: {'baseline': None, 'candidate': None,
                   'delta_candidate_minus_baseline': None, 'delta_ci95': None}
            for name in ('nll', 'rps', 'ttg_logloss')}


def paired_metric(base_scores, candidate_scores, bootstrap, seed):
    if len(base_scores) == 0:
        return _empty_paired_metrics()
    base = np.asarray(base_scores, dtype=float)
    candidate = np.asarray(candidate_scores, dtype=float)
    delta = candidate - base
    out = {}
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, len(delta), size=(bootstrap, len(delta)))
    for index, name in enumerate(('nll', 'rps', 'ttg_logloss')):
        differences = delta[:, index]
        if np.max(differences) - np.min(differences) < 1e-12:
            lo = hi = None
        else:
            boots = differences[idx].mean(axis=1)
            lo, hi = np.quantile(boots, [0.025, 0.975])
        out[name] = {
            'baseline': round(float(base[:, index].mean()), 6),
            'candidate': round(float(candidate[:, index].mean()), 6),
            'delta_candidate_minus_baseline': round(float(differences.mean()), 6),
            'delta_ci95': [
                round(float(lo), 6) if lo is not None else None,
                round(float(hi), 6) if hi is not None else None,
            ],
        }
    return out


def _group_delta(keys, base_scores, candidate_scores, rows_by_key, field):
    groups = defaultdict(list)
    for index, key in enumerate(keys):
        groups[getattr(rows_by_key[key], field)].append(index)
    out = {}
    for name, indexes in sorted(groups.items()):
        if not indexes:
            continue
        base_nll = sum(base_scores[i][0] for i in indexes) / len(indexes)
        candidate_nll = sum(candidate_scores[i][0] for i in indexes) / len(indexes)
        out[name] = {'n': len(indexes), 'delta_nll': round(candidate_nll - base_nll, 6)}
    return out


def paired_ab(baseline_rows, candidate_rows, league_base, *, split, valid_to, window,
              min_pairs, min_effect, bootstrap):
    """同一批比赛上比较旧存储代理与严格代理；Δ<0 表示候选更好。"""
    baseline_timeline = build_timeline(baseline_rows)
    candidate_timeline = build_timeline(candidate_rows)
    base_pred = {
        key: (row, match_scores(probs, ttg, row.home_goals, row.away_goals))
        for key, row, probs, ttg, _detail in iter_predictions(
            baseline_rows, baseline_timeline, league_base, split, valid_to, window, 0, {})
    }
    candidate_pred = {
        key: (row, match_scores(probs, ttg, row.home_goals, row.away_goals))
        for key, row, probs, ttg, _detail in iter_predictions(
            candidate_rows, candidate_timeline, league_base, split, valid_to, window, 0, {})
    }
    keys = sorted(set(base_pred) & set(candidate_pred))
    rows_by_key = {key: candidate_pred[key][0] for key in keys}
    base_scores = [base_pred[key][1] for key in keys]
    candidate_scores = [candidate_pred[key][1] for key in keys]
    result = paired_metric(base_scores, candidate_scores, bootstrap, 42)

    nll = result['nll']
    ci = nll['delta_ci95']
    if len(keys) < min_pairs:
        verdict = 'insufficient_sample'
        text = f'样本不足 n={len(keys)}<{min_pairs}: 只记录，不上线'
    elif ci is None or ci[0] is None:
        verdict = 'zero_variance'
        text = '配对差异无方差: 只记录，不上线'
    elif ci[1] < 0 and nll['delta_candidate_minus_baseline'] <= -min_effect:
        verdict = 'candidate_better_shadow_only'
        text = '严格代理 NLL 显著改善: 仅影子结论，仍需完整市场锚链路复核'
    elif ci[0] > 0 and nll['delta_candidate_minus_baseline'] >= min_effect:
        verdict = 'candidate_worse'
        text = '严格代理 NLL 显著变差: 维持旧口径，不切换'
    else:
        verdict = 'no_significant_difference'
        text = '严格代理未达到显著改善门槛: 维持旧口径，不切换'

    return {
        'baseline': 'legacy_stored_shot_proxy',
        'candidate': 'strict_asof_shot_proxy',
        'n': len(keys),
        'min_pairs': min_pairs,
        'min_effect_nll': min_effect,
        'metrics': result,
        'by_league': _group_delta(keys, base_scores, candidate_scores, rows_by_key, 'league'),
        'by_source': _group_delta(keys, base_scores, candidate_scores, rows_by_key, 'source'),
        'verdict': verdict,
        'verdict_text': text,
        'production_action': 'none_shadow_only',
    }


def _score_summary(base_scores, candidate_scores):
    if not base_scores:
        return {'n': 0, 'delta_nll': None, 'delta_rps': None, 'delta_ttg_logloss': None}
    out = {'n': len(base_scores)}
    for index, name in enumerate(('nll', 'rps', 'ttg_logloss')):
        delta = sum(candidate[index] - base[index]
                    for base, candidate in zip(base_scores, candidate_scores)) / len(base_scores)
        out[f'delta_{name}'] = round(delta, 6)
    return out


def _overperf_groups(keys, base_scores, candidate_scores, rows_by_key, details_by_key, label_fn):
    groups = defaultdict(list)
    for index, key in enumerate(keys):
        groups[label_fn(rows_by_key[key], details_by_key[key])].append(index)
    out = {}
    for label, indexes in sorted(groups.items()):
        value = _score_summary([base_scores[i] for i in indexes],
                               [candidate_scores[i] for i in indexes])
        value['affected_n'] = sum(details_by_key[keys[i]]['triggered'] for i in indexes)
        out[label] = value
    return out


def overperf_ab(rows, timeline, league_base, home_adv_map, *, valid_from, valid_to, window,
                min_pairs=FORWARD_MIN_N, min_effect=MIN_EFFECT, bootstrap=1000):
    """同一严格特征上比较正超额回调开/关；候选关闭回调，仅作影子结论。"""
    predictions = {}
    for name, enabled in (('baseline', True), ('candidate', False)):
        predictions[name] = {
            key: (row, detail, match_scores(probs, ttg, row.home_goals, row.away_goals))
            for key, row, probs, ttg, detail in iter_predictions(
                rows, timeline, league_base, valid_from, valid_to, window, 0, {},
                positive_overperf=enabled, home_adv=home_adv_map)
        }
    keys = sorted(set(predictions['baseline']) & set(predictions['candidate']))
    rows_by_key = {key: predictions['baseline'][key][0] for key in keys}
    details_by_key = {key: predictions['baseline'][key][1] for key in keys}
    base_scores = [predictions['baseline'][key][2] for key in keys]
    candidate_scores = [predictions['candidate'][key][2] for key in keys]
    affected = [i for i, key in enumerate(keys) if details_by_key[key]['triggered']]
    all_metrics = paired_metric(base_scores, candidate_scores, bootstrap, 42)
    affected_metrics = paired_metric(
        [base_scores[i] for i in affected], [candidate_scores[i] for i in affected], bootstrap, 42)

    primary = affected_metrics['nll']
    ci = primary['delta_ci95']
    if len(affected) < min_pairs:
        verdict = 'insufficient_sample'
        text = f'受影响样本不足 n={len(affected)}<{min_pairs}: 只记录，不上线'
    elif ci is None or ci[0] is None:
        verdict = 'zero_variance'
        text = '受影响配对差异无方差: 只记录，不上线'
    elif ci[1] < 0 and primary['delta_candidate_minus_baseline'] <= -min_effect:
        verdict = 'candidate_better_shadow_only'
        text = '关闭正超额回调后 NLL 显著改善: 仅影子结论，不改生产'
    elif ci[0] > 0 and primary['delta_candidate_minus_baseline'] >= min_effect:
        verdict = 'candidate_worse'
        text = '关闭正超额回调后 NLL 显著变差: 维持生产回调，不切换'
    else:
        verdict = 'no_significant_difference'
        text = '关闭正超额回调未达到显著门槛: 维持生产回调，不切换'

    return {
        'baseline': 'positive_overperformance_callback_on',
        'candidate': 'positive_overperformance_callback_off',
        'n': len(keys),
        'affected_n': len(affected),
        'min_affected_pairs': min_pairs,
        'min_effect_nll': min_effect,
        'verdict_scope': 'affected_pairs',
        'window': window,
        'w': 0.5,
        'halflife': 0,
        'trigger_threshold': 0.3,
        'strong_trigger_threshold': 0.5,
        'metrics_all_pairs': all_metrics,
        'metrics_affected_pairs': affected_metrics,
        'by_month': _overperf_groups(
            keys, base_scores, candidate_scores, rows_by_key, details_by_key,
            lambda row, _detail: row.date[:7]),
        'by_trigger': _overperf_groups(
            keys, base_scores, candidate_scores, rows_by_key, details_by_key,
            lambda _row, detail: ('strong' if detail['strong_triggered'] else
                                  ('moderate' if detail['triggered'] else 'none'))),
        'by_league': _overperf_groups(
            keys, base_scores, candidate_scores, rows_by_key, details_by_key,
            lambda row, _detail: row.league),
        'verdict': verdict,
        'verdict_text': text,
        'production_action': 'none_shadow_only',
        'limitations': [
            '严格代理、联赛基线与主场优势均只用评估期之前的数据；球队滚动严格早于比赛日',
            '固定 W=0.5、等权，仅比较正超额回调开关，不调参',
            'λ-only pre-market；未包含近况、O/U 盘口校准、HAD/HHAD 市场锚和最终选场',
            '当前为射门代理 xG，结论不可外推真实 xG',
        ],
    }


def league_bases(rows, cutoff):
    acc = defaultdict(lambda: [0, 0.0])
    for row in rows:
        if row.date < cutoff:
            acc[row.league][0] += 2
            acc[row.league][1] += row.home_goals + row.away_goals
    return {league: value[1] / value[0] for league, value in acc.items() if value[0] > 0}


def league_home_advantage(rows, cutoff):
    acc = defaultdict(lambda: [0, 0, 0])
    for row in rows:
        if row.date < cutoff:
            acc[row.league][0] += 1
            acc[row.league][1] += row.home_goals
            acc[row.league][2] += row.away_goals
    out = {}
    for league, (n, home_goals, away_goals) in acc.items():
        if n >= 20 and home_goals > 0 and away_goals > 0:
            out[league] = max(1.0, min(1.30, math.sqrt(home_goals / away_goals)))
    return out


def run_analysis(args):
    conn = connect_ro(args.db)
    try:
        baseline_rows = load_rows(conn)
    finally:
        conn.close()

    rows = baseline_rows
    asof_diagnostics = None
    overperf_mode = getattr(args, 'overperf_ab', False)
    if args.strict_asof:
        rows, asof_diagnostics = reconstruct_asof(
            baseline_rows,
            min_fit_matches=args.min_fit_matches,
            min_scale_matches=args.min_scale_matches,
        )
    timeline = build_timeline(rows)
    league_base = league_bases(baseline_rows, args.valid_from)
    report = {
        'generated_at': datetime.now(timezone.utc).isoformat(),
        'db': os.path.abspath(args.db),
        'read_only': True,
        'production_changed': False,
        'market_anchor_included': False,
        'feature_mode': 'strict_asof' if args.strict_asof else 'legacy_stored_not_strict',
        'asof_diagnostics': asof_diagnostics,
        'period': {
            'train_from': args.valid_from,
            'split': args.split,
            'confirm_to': args.valid_to,
            'selection_scope': 'fixed_no_tuning' if overperf_mode else 'train_only',
        },
        'window': args.window,
        'input_rows': len(baseline_rows),
        'evaluation_rows': len(rows),
        'limitations': [
            'λ-only pre-market shadow；未包含 HAD/HHAD 市场锚与最终选场策略',
            '严格代理按每个历史比赛日冻结；不是生产部署候选',
            '旧存储代理可能使用跨切分回归参数或联赛校准',
        ],
    }

    if overperf_mode:
        report['overperf_ab'] = overperf_ab(
            rows, timeline, league_base, league_home_advantage(baseline_rows, args.valid_from),
            valid_from=args.valid_from, valid_to=args.valid_to, window=args.window,
            min_pairs=args.min_pairs, min_effect=args.min_effect, bootstrap=args.bootstrap,
        )
        return report

    step2 = {}
    for hl in HL_GRID:
        train_tot, _ = evaluate(rows, timeline, league_base, args.valid_from, args.split,
                                args.window, hl, {})
        confirm_tot, _ = evaluate(rows, timeline, league_base, args.split, args.valid_to,
                                  args.window, hl, {})
        step2[hl] = {'train': metrics(train_tot), 'confirmation': metrics(confirm_tot)}
    eligible_hl = [hl for hl in HL_GRID if step2[hl]['train']['n']]
    hl_best = min(eligible_hl, key=lambda hl: step2[hl]['train']['nll']) if eligible_hl else 0
    report['step2_halflife'] = {'selected': hl_best, 'grid': step2}

    step3 = {}
    all_league_w = lambda w: {league: w for league in league_base}  # noqa: E731
    for w in W_GRID:
        train_tot, _ = evaluate(rows, timeline, league_base, args.valid_from, args.split,
                                args.window, hl_best, all_league_w(w))
        confirm_tot, _ = evaluate(rows, timeline, league_base, args.split, args.valid_to,
                                  args.window, hl_best, all_league_w(w))
        step3[w] = {'train': metrics(train_tot), 'confirmation': metrics(confirm_tot)}
    eligible_w = [w for w in W_GRID if step3[w]['train']['n']]
    w_best = min(eligible_w, key=lambda w: step3[w]['train']['nll']) if eligible_w else 0.5
    report['step3_global_w'] = {'selected': w_best, 'grid': step3}

    train_by_w = {}
    for w in W_GRID:
        _tot, per_lg = evaluate(rows, timeline, league_base, args.valid_from, args.split,
                                args.window, hl_best, all_league_w(w))
        train_by_w[w] = per_lg
    picks = {}
    pick_details = {}
    for league in sorted(league_base):
        candidates = []
        for w in W_GRID:
            tot = train_by_w[w][league]
            if tot[0]:
                candidates.append((tot[1] / tot[0], w, tot[0]))
        if not candidates:
            continue
        best_nll, best_w, best_n = min(candidates)
        if best_n >= MIN_LEAGUE_N:
            picks[league] = best_w
        pick_details[league] = {
            'selected_w': best_w,
            'train_n': best_n,
            'train_nll': round(best_nll, 6),
            'eligible': league in picks,
        }
    league_confirm, _ = evaluate(rows, timeline, league_base, args.split, args.valid_to,
                                 args.window, hl_best, picks)
    default_confirm, _ = evaluate(rows, timeline, league_base, args.split, args.valid_to,
                                  args.window, hl_best, {})
    report['step3_league_w'] = {
        'selected': picks,
        'details': pick_details,
        'confirmation_selected': metrics(league_confirm),
        'confirmation_default_w050': metrics(default_confirm),
        'min_league_n': MIN_LEAGUE_N,
        'min_effect_nll': MIN_EFFECT,
    }

    if args.strict_asof:
        candidate_keys = {row.key for row in rows}
        paired_baseline = [row for row in baseline_rows if row.key in candidate_keys]
        report['paired_ab'] = paired_ab(
            paired_baseline, rows, league_base,
            split=args.split, valid_to=args.valid_to, window=args.window,
            min_pairs=args.min_pairs, min_effect=args.min_effect, bootstrap=args.bootstrap,
        )
    else:
        report['paired_ab'] = None
    return report


def print_report(report):
    period = report['period']
    print('样本 %d 场 | 严格特征 %d 场 | 训练 [%s,%s) | 确认 [%s,%s) | window=%d' % (
        report['input_rows'], report['evaluation_rows'], period['train_from'], period['split'],
        period['split'], period['confirm_to'], report['window']))
    if report['feature_mode'] != 'strict_asof':
        print('⚠️ 当前为旧存储代理，参数跨切分；不能作为严格时间外结论。')
    else:
        print('严格 as-of 特征: 同日/未来 excluded，回归与联赛 scale 均逐日冻结。')
        diag = report['asof_diagnostics']
        print('  输出 %d 行（%s）；跳过 拟合不足=%d / 校准不足=%d / 非法原始统计=%d' % (
            diag['output_rows'], diag['output_by_source'], diag['skipped_fit_unavailable'],
            diag['skipped_scale_unavailable'], diag['skipped_invalid_raw']))

    hdr = '%-22s %6s %8s %8s %8s' % ('口径', 'n', 'NLL', 'RPS', 'TTG-LL')
    print('\n== Step 2: 时间衰减（仅训练段选择） ==')
    print(hdr)
    for hl, values in report['step2_halflife']['grid'].items():
        for scope in ('train', 'confirmation'):
            value = values[scope]
            if value['n']:
                tag = '半衰期=%s/%s' % ('等权' if hl == 0 else hl, scope)
                print('%-22s %6d %8.4f %8.4f %8.4f' % (
                    tag, value['n'], value['nll'], value['rps'], value['ttg_logloss']))
    print('→ 训练段选择: %s' % ('等权' if report['step2_halflife']['selected'] == 0
                                else report['step2_halflife']['selected']))

    print('\n== Step 3: 全局 W（仅训练段选择） ==')
    print(hdr)
    for w, values in report['step3_global_w']['grid'].items():
        for scope in ('train', 'confirmation'):
            value = values[scope]
            if value['n']:
                print('%-22s %6d %8.4f %8.4f %8.4f' % (
                    'W=%.2f/%s' % (w, scope), value['n'],
                    value['nll'], value['rps'], value['ttg_logloss']))
    print('→ 训练段选择 W=%.2f' % report['step3_global_w']['selected'])

    league = report['step3_league_w']
    print('\n-- 后段确认: 分联赛W vs 默认W=0.50 --')
    print(hdr)
    for tag, key in (('分联赛W', 'confirmation_selected'),
                     ('默认W=0.50', 'confirmation_default_w050')):
        value = league[key]
        if value['n']:
            print('%-22s %6d %8.4f %8.4f %8.4f' % (
                tag, value['n'], value['nll'], value['rps'], value['ttg_logloss']))
    print('判定线: 前段n>=%d 且后段NLL改善>=%.3f 才进入人工复核，不自动落地。' % (
        league['min_league_n'], league['min_effect_nll']))

    ab = report['paired_ab']
    if ab:
        print('\n== 影子 A/B: 旧存储代理 vs 严格 as-of 代理（W=0.50, 等权） ==')
        print('配对 n=%d | Δ=候选-基线，负值更好 | %s' % (ab['n'], ab['verdict_text']))
        for name, value in ab['metrics'].items():
            if value['baseline'] is None:
                print('  %-12s 无共同有效配对' % name)
                continue
            print('  %-12s baseline=%.6f candidate=%.6f Δ=%+.6f CI95=%s' % (
                name, value['baseline'], value['candidate'],
                value['delta_candidate_minus_baseline'], value['delta_ci95']))
        if ab['by_source']:
            print('  分来源 ΔNLL: ' + ', '.join(
                '%s n=%d Δ=%+.6f' % (name, value['n'], value['delta_nll'])
                for name, value in ab['by_source'].items()))
    print('\n只读影子评估完成：未改生产数据库、模型、阈值或数据源优先级。')


def print_overperf_report(report):
    ab = report['overperf_ab']
    diag = report['asof_diagnostics']
    print('严格 as-of 输出 %d 行；评估 [%s,%s) | W=%.2f | 等权 | window=%d' % (
        diag['output_rows'], report['period']['train_from'], report['period']['confirm_to'],
        ab['w'], ab['window']))
    print('配对 n=%d，回调受影响 n=%d；Δ=关闭回调-保留回调，负值更好' % (
        ab['n'], ab['affected_n']))
    print('判定: %s' % ab['verdict_text'])
    for label, key in (('全部配对', 'metrics_all_pairs'), ('受影响配对', 'metrics_affected_pairs')):
        print('\n%s' % label)
        for name, value in ab[key].items():
            if value['baseline'] is None:
                print('  %-12s 无可用配对' % name)
                continue
            print('  %-12s baseline=%.6f candidate=%.6f Δ=%+.6f CI95=%s' % (
                name, value['baseline'], value['candidate'],
                value['delta_candidate_minus_baseline'], value['delta_ci95']))
    print('\n触发强度 ΔNLL: ' + ', '.join(
        '%s n=%d Δ=%+.6f' % (name, value['n'], value['delta_nll'])
        for name, value in ab['by_trigger'].items()))
    months = list(ab['by_month'].items())
    print('\n最近月份稳定性（完整明细见 --json）:')
    for name, value in months[-6:]:
        print('  %s n=%d 受影响=%d ΔNLL=%+.6f ΔRPS=%+.6f ΔTTG-LL=%+.6f' % (
            name, value['n'], value['affected_n'], value['delta_nll'],
            value['delta_rps'], value['delta_ttg_logloss']))
    print('\n只读影子评估完成：未改生产数据库、模型、阈值或数据源优先级。')


def main(argv=None):
    ap = argparse.ArgumentParser(description='xG 只读回测与严格 as-of 影子 A/B')
    ap.add_argument('--db', default=DEFAULT_DB)
    ap.add_argument('--window', type=int, default=40)
    ap.add_argument('--valid-from', default='2025-07-01')
    ap.add_argument('--split', default='2026-03-01', help='训练/确认分界日')
    ap.add_argument('--valid-to', default='9999')
    ap.add_argument('--strict-asof', action='store_true', help='逐日重建代理特征并输出配对A/B')
    ap.add_argument('--overperf-ab', action='store_true', help='正超额回调开/关严格前向影子A/B')
    ap.add_argument('--min-fit-matches', type=int, default=200)
    ap.add_argument('--min-scale-matches', type=int, default=30)
    ap.add_argument('--min-pairs', type=int, default=FORWARD_MIN_N)
    ap.add_argument('--min-effect', type=float, default=MIN_EFFECT)
    ap.add_argument('--bootstrap', type=int, default=1000)
    ap.add_argument('--json', action='store_true')
    args = ap.parse_args(argv)
    if args.overperf_ab and not args.strict_asof:
        ap.error('--overperf-ab 必须配合 --strict-asof')
    if not (args.valid_from < args.split < args.valid_to):
        ap.error('日期必须满足 valid-from < split < valid-to')
    if args.window < 1 or args.min_pairs < 1 or args.bootstrap < 2 or args.min_effect < 0:
        ap.error('window/min-pairs 必须为正，bootstrap>=2，min-effect>=0')
    if args.min_fit_matches < 2 or args.min_scale_matches < 1:
        ap.error('min-fit-matches>=2, min-scale-matches>=1')

    report = run_analysis(args)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=1))
    elif args.overperf_ab:
        print_overperf_report(report)
    else:
        print_report(report)
    return 0


if __name__ == '__main__':
    sys.exit(main())

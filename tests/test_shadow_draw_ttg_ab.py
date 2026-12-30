"""前向影子 A/B 工具的纯函数与判定边界测试 (不写库)。"""
from __future__ import annotations

import datetime
import importlib.util
import json
from pathlib import Path

import pytest

from engine.markets import compute_total_goals
from scripts import backtest_ttg

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'shadow_draw_ttg_ab.py'


def _load():
    spec = importlib.util.spec_from_file_location('shadow_draw_ttg_ab', SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _snap(d, date='2026-11-01', key='X', home='A', away='B'):
    return {'match_date': date, 'match_key': key, 'home': home, 'away': away,
            'star_inputs': json.dumps(d)}


def test_had_pair_metrics_and_draw_levels():
    m = _load()
    si = {'had_draw_calib_in': [0.50, 0.25, 0.25],
          'had_draw_calib_out': [0.45, 0.32, 0.23],
          'had_market_probs': [0.50, 0.25, 0.25],
          'had_lambda_pre_ttg': [1.5, 1.0],
          'had_lambda_post_ttg': [1.6, 1.1],
          'had_lambda_after_bias': [1.6, 1.1],
          'market_goal_line': 2.5}
    res = {('2026-11-01', 'A', 'B'): {'idx': 1, 'total': 3}}
    out = m.had_ab([_snap(si)], res, min_n=10)
    assert out['n'] == 1
    assert out['pd_a'] == 0.25 and out['pd_b'] == 0.32
    assert out['act_d'] == 1.0
    assert out['nll_b'] < out['nll_a']
    assert '样本不足' in out['verdict']


def test_ttg_pair_and_stratification():
    m = _load()
    si = {'had_draw_calib_in': [0.5, 0.25, 0.25],
          'had_draw_calib_out': [0.5, 0.25, 0.25],
          'had_lambda_pre_ttg': [1.5, 1.0],
          'had_lambda_post_ttg': [1.6, 1.1],
          'had_lambda_after_bias': [1.7, 1.2],
          'market_goal_line': 2.5}
    res = {('2026-11-01', 'A', 'B'): {'idx': 1, 'total': 3}}
    snap = [_snap(si)]
    all_ = m.ttg_ab(snap, res, min_n=10, label='全部', line_filter=None)
    with_line = m.ttg_ab(snap, res, min_n=10, label='有O/U线', line_filter=True)
    without = m.ttg_ab(snap, res, min_n=10, label='无O/U线', line_filter=False)
    assert all_['n'] == 1 and with_line['n'] == 1 and without['n'] == 0
    assert all_['lam_a'] == 2.5 and all_['lam_b'] == 2.7
    assert all_['lam_c'] == 2.9
    assert '样本不足' in all_['verdict']


def test_anchor_pair_and_lambda_bounds():
    m = _load()
    si = {'had_model_pre_anchor': [0.50, 0.25, 0.25],
          'had_probs': [0.45, 0.30, 0.25],
          'had_market_probs': [0.50, 0.27, 0.23],
          'had_lambda_model': 0.26}
    res = {('2026-11-01', 'A', 'B'): {'idx': 1, 'total': 2}}
    out = m.anchor_ab([_snap(si)], res, min_n=10)
    assert out['n'] == 1
    assert out['pd_a'] == 0.25 and out['pd_b'] == 0.30
    assert out['pd_market'] == 0.27
    assert out['lambda_mean'] == 0.26
    assert out['lambda_floor_share'] == 1.0 and out['lambda_cap_share'] == 0.0
    assert '样本不足' in out['verdict']


def test_zero_variance_refuses_verdict():
    m = _load()
    mean, lo, hi = m._bootstrap_ci([0.1, 0.1, 0.1])
    assert mean == pytest.approx(0.1) and lo is None and hi is None
    assert '无方差' in m._verdict(3, mean, lo, hi, 2, 'A', 'B', 'dNLL')


def test_missing_fields_are_skipped():
    m = _load()
    res = {('2026-11-01', 'A', 'B'): {'idx': 0, 'total': 2}}
    out = m.had_ab([_snap({'had_draw_calib_in': [0.5, 0.3, 0.2]})], res, min_n=10)
    assert out['n'] == 0 and out['skipped'] == 1
    assert '无可用样本' in out['verdict']


def _ttg_ab_row(xgc, model_actual):
    model = {f'{k}球': 0.025 for k in range(8)}
    market = {f'{k}球': 0.025 for k in range(8)}
    model['0球'] = model_actual
    market['0球'] = 0.8 if model_actual < 0.5 else 0.2
    rest_model = (1.0 - model_actual) / 7
    rest_market = (1.0 - market['0球']) / 7
    for k in range(1, 8):
        model[f'{k}球'] = rest_model
        market[f'{k}球'] = rest_market
    return {'date': '2026-06-02', 'league': 'Test', 'xgc': xgc, 'depth': 8,
            'total': 0, 'model': model, 'market': market}


def test_ttg_xg_boost_default_matches_production(monkeypatch):
    monkeypatch.setattr(backtest_ttg, 'LEAGUE_R_N', {})
    row = {'league': 'Test', 'xgc': 0.30, 'depth': 8}
    # 生产基数 0.45 + 下限 0.50: 低质量 xG 的 boost 被下限吸收
    assert backtest_ttg.prod_f(row) == pytest.approx(0.50)
    assert backtest_ttg.prod_f(row, 0.0) == pytest.approx(0.50)
    # 越过下限后代理 xG boost 才生效, 上限 0.10
    assert backtest_ttg.prod_f(dict(row, xgc=0.60)) == pytest.approx(0.522)
    assert backtest_ttg.prod_f(dict(row, xgc=1.0)) == pytest.approx(0.55)
    for xgc in (0.30, 0.60, 1.0):
        production = compute_total_goals(
            1.3, 1.3, ttg_odds={k: 2.0 for k in range(8)},
            league='Test', xg_cv_quality=xgc)
        assert production['fusion_weight'] == round(
            backtest_ttg.prod_f(dict(row, xgc=xgc)), 3)


@pytest.mark.parametrize(('model_actual', 'verdict'), [
    (0.80, 'candidate_worse'),
    (0.20, 'candidate_better_shadow_only'),
])
def test_ttg_xg_boost_ab_is_shadow_only(model_actual, verdict):
    # xgc 需越过 0.50 下限阈值 (0.05/0.12), 否则 boost 被下限吸收导致零方差
    rows = [_ttg_ab_row(xgc, model_actual) for xgc in (0.50, 0.60, 0.70)]
    report = backtest_ttg.xg_boost_ab(rows, min_pairs=2, bootstrap=100)

    assert report['n'] == 3
    assert report['boost_affected'] == 3
    assert report['verdict'] == verdict
    assert report['production_action'] == 'none_shadow_only'
    assert report['ttg_market_included'] is True
    assert report['metrics']['nll']['delta_ci95'][0] is not None


def test_ttg_xg_boost_ab_skips_missing_market_and_small_samples():
    row = _ttg_ab_row(0.30, 0.80)
    row['market'] = None
    report = backtest_ttg.xg_boost_ab([row], min_pairs=2, bootstrap=20)
    assert report['n'] == 0
    assert report['metrics'] == {}
    assert report['verdict'] == 'no_samples'


def test_ttg_xg_stats_uses_forty_game_strict_prefix():
    start = datetime.date(2024, 1, 1)
    rows = [((start + datetime.timedelta(days=i)).isoformat(), 'Test', float(i + 1), 1.0,
             i + 1, 1, None, None) for i in range(41)]
    stats = backtest_ttg.xg_stats(
        {'A': rows}, 'A', (start + datetime.timedelta(days=41)).isoformat(), 'Test')

    assert stats['n_games'] == 40
    assert stats['avg_xg_for'] == 21.5
    assert stats['cv_quality'] == 0.30
    assert stats['xg_kind'] == 'shots_proxy'

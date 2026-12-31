# -*- coding: utf-8 -*-
"""贝叶斯生产组件测试 (B-P1-5): 收缩工具 / λ 回退 / Dirichlet CI /
H2H Beta 收缩 / Glicko-2 / HHAD 先验 / bayesian_hit_rate / 配置覆盖。"""
import json
import math
import sqlite3

import pytest

from calibrate.bayesian import BayesianOptimizer, SearchDimension
from engine import bayesian_config
from engine.bayesian_config import load_bayesian_params
from engine.bma_weights import dirichlet_ci_from_sources
from engine.feedback_rules import evaluate_feedback_triggers, get_feedback_rules
from engine.lambda_model import _ratio_shrink, compute_lambdas
from engine.market_data import build_hhad_prior
from engine.stats import bayesian_shrinkage, shrink_to_prior
from model_upgrades import glicko2_form, h2h_beta_shrink
from verification.stats import bayesian_hit_rate, beta_cdf


@pytest.fixture
def config_override(tmp_path, monkeypatch):
    path = tmp_path / 'override_params.json'

    def _apply(data):
        path.write_text(json.dumps(data), encoding='utf-8')
        monkeypatch.setenv('SPORTTERY_BAYESIAN_PARAMS', str(path))
        bayesian_config.clear_cache()

    yield _apply
    monkeypatch.delenv('SPORTTERY_BAYESIAN_PARAMS', raising=False)
    bayesian_config.clear_cache()


# ---------------------------------------------------------------- 收缩工具
def test_shrink_to_prior_basic_and_edges():
    assert shrink_to_prior(2.0, 1.0, 10, 10) == pytest.approx(1.5)
    assert shrink_to_prior(2.0, 1.0, 30, 4) == pytest.approx((60 + 4) / 34)
    assert shrink_to_prior(2.0, 1.0, 0, 4) == 1.0
    assert shrink_to_prior(2.0, 1.0, -1, 4) == 1.0
    assert shrink_to_prior(None, 1.0, 10, 4) == 1.0
    assert shrink_to_prior(2.0, 1.0, 10, 0) == pytest.approx(2.0)
    assert shrink_to_prior(float('nan'), 1.0, 10, 4) == 1.0


def test_bayesian_shrinkage_delegates_to_shrink_to_prior():
    assert bayesian_shrinkage(2.0, 10, 1.0, k=10) == pytest.approx(1.5)
    assert bayesian_shrinkage(2.0, 0, 1.0, k=10) == 1.0


def test_ratio_shrink_consistency_with_shrink_to_prior():
    assert _ratio_shrink(2.6, 1.3, 30, 8) == pytest.approx(
        shrink_to_prior(2.0, 1.0, 30, 8))
    assert _ratio_shrink(None, 1.3, 30, 8) == 1.0
    assert _ratio_shrink(2.0, 0, 30, 8) == 1.0
    assert _ratio_shrink(2.0, 1.0, 0, 8) == 1.0


# ---------------------------------------------------------------- λ 回退
def test_lambda_fallback_uses_real_sample_size():
    sp = {'league': 'L'}
    stats = {'avg_gf': 2.0, 'avg_ga': 1.0, 'games': 30}
    away = {'avg_gf': 1.0, 'avg_ga': 1.0, 'games': 30}
    lh, la, _stab, notes, flags = compute_lambdas(
        sp, stats, away, league_avg_gf_map={'L': 1.3},
        league_home_adv={'L': 1.15})
    assert flags.get('lambda_fallback_shrink') is True
    # n_eff = 30, k=4 → (30*1.5 + 4*1.3)/34 * 1.15
    assert lh == pytest.approx((30 * 1.5 + 4 * 1.3) / 34 * 1.15)
    assert any('n_eff=30.0' in n for n in notes)
    small = dict(stats, games=3)
    small_a = dict(away, games=3)
    lh_s, _la_s, _st, notes_s, _f = compute_lambdas(
        sp, small, small_a, league_avg_gf_map={'L': 1.3},
        league_home_adv={'L': 1.15})
    # 小样本收缩更强 → 更接近联赛均值 1.3*1.15
    assert abs(lh_s - 1.3 * 1.15) < abs(lh - 1.3 * 1.15)
    assert any('n_eff=3.0' in n for n in notes_s)
    # 缺样本量时回退默认 n (配置 fallback_default_n)
    no_games = {'avg_gf': 2.0, 'avg_ga': 1.0}
    lh_d, _la_d, _s, notes_d, _f = compute_lambdas(
        sp, no_games, {'avg_gf': 1.0, 'avg_ga': 1.0},
        league_avg_gf_map={'L': 1.3}, league_home_adv={'L': 1.15})
    assert any('n_eff=10.0' in n for n in notes_d)


# ---------------------------------------------------------------- Dirichlet CI
def test_dirichlet_correlation_discount_scales_neff():
    final = [0.5, 0.3, 0.2]
    # 源分歧足够大, 使 n_eff_raw (≈300) 落在 [n_eff_min, n_eff_max] 内不被夹取
    srcs = [[0.60, 0.25, 0.15], [0.40, 0.35, 0.25], [0.50, 0.30, 0.20]]
    full = dirichlet_ci_from_sources(srcs, final, correlation_discount=1.0)
    half = dirichlet_ci_from_sources(srcs, final, correlation_discount=0.5)
    assert half['n_eff'] == pytest.approx(full['n_eff'] / 2, rel=0.05)
    assert half['n_eff_raw'] == pytest.approx(full['n_eff_raw'])
    # 折减后 CI 更宽
    w_full = sum(hi - lo for lo, hi in full['ci'])
    w_half = sum(hi - lo for lo, hi in half['ci'])
    assert w_half > w_full
    assert all(lo <= f <= hi for (lo, hi), f in zip(half['ci'], final))


def test_dirichlet_degenerate_single_source():
    res = dirichlet_ci_from_sources([[0.5, 0.3, 0.2]], [0.5, 0.3, 0.2])
    assert res['method'] == 'degenerate_single_source'
    assert res['n_eff'] == 1.0
    assert res['ci'] == [[0.2, 0.8], [0.0, 0.6], [0.0, 0.5]]
    assert dirichlet_ci_from_sources([], None) is None


def test_dirichlet_params_override_ignores_config():
    final = [0.4, 0.35, 0.25]
    srcs = [[0.45, 0.30, 0.25], [0.35, 0.40, 0.25]]
    custom = {'dirichlet': {'correlation_discount': 0.25, 'alpha_scale': 2.0,
                            'z_score': 1.96, 'n_eff_min': 1.0, 'n_eff_max': 5000.0}}
    res = dirichlet_ci_from_sources(srcs, final, params=custom['dirichlet'])
    assert res['correlation_discount'] == 0.25
    default = dirichlet_ci_from_sources(srcs, final, correlation_discount=1.0)
    assert res['n_eff'] == pytest.approx(default['n_eff'] * 0.25, rel=0.02)


# ---------------------------------------------------------------- H2H
def test_h2h_beta_shrink_monotonic_and_sum():
    shrunk = h2h_beta_shrink(4, 0, 1)
    assert sum(shrunk) == pytest.approx(1.0)
    raw = [4 / 5, 0.0, 1 / 5]
    assert shrunk[0] < raw[0] and shrunk[0] > 0.42
    # 样本越大越接近频率
    big = h2h_beta_shrink(40, 0, 10)
    assert big[0] > shrunk[0]
    # 显式先验参数优先于配置
    explicit = h2h_beta_shrink(4, 0, 1, prior_wdl=(1.0, 0.0, 0.0), prior_n=6)
    # (4+6)/(5+6), (0+0)/11, (1+0)/11
    assert explicit == pytest.approx([10 / 11, 0.0, 1 / 11])


def test_h2h_prior_n_zero_matches_frequency():
    got = h2h_beta_shrink(4, 1, 0, prior_wdl=(0.42, 0.27, 0.31), prior_n=0)
    assert got == pytest.approx([4 / 5, 1 / 5, 0.0])


# ---------------------------------------------------------------- Glicko-2
def test_glicko2_wins_raise_rating_losses_lower():
    w = glicko2_form([(1.0, 0.5)] * 10)
    d = glicko2_form([(0.5, 0.5)] * 10)
    l = glicko2_form([(0.0, 0.5)] * 10)
    assert w[0] > d[0] > l[0]
    assert w[2] > d[2] > l[2]
    assert 0.0 <= w[2] <= 1.0


def test_glicko2_rd_shrinks_with_games():
    one = glicko2_form([(1.0, 0.5)])
    ten = glicko2_form([(1.0, 0.5)] * 10)
    assert ten[1] < one[1]


def test_glicko2_opponent_strength_matters():
    strong = glicko2_form([(1.0, 1.0)] * 5)
    weak = glicko2_form([(1.0, 0.0)] * 5)
    assert strong[0] != weak[0]


# ---------------------------------------------------------------- HHAD 先验
_HIST_DB_SEQ = [0]


def _hist_conn(tmp_path, rows):
    _HIST_DB_SEQ[0] += 1
    path = tmp_path / f'hist_{_HIST_DB_SEQ[0]}.db'
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE historical_matches(id INTEGER PRIMARY KEY, league TEXT, "
        "match_date TEXT, home_score REAL, away_score REAL, sp_goal_line REAL)")
    conn.executemany(
        "INSERT INTO historical_matches(league, match_date, home_score, away_score, "
        "sp_goal_line) VALUES(?,?,?,?,?)", rows)
    conn.commit()
    conn.close()

    def _conn():
        return sqlite3.connect(path)
    return _conn


def test_hhad_prior_exact_line_and_excludes_same_day_future(tmp_path):
    rows = [('L', f'2026-01-{(i % 28) + 1:02d}', 3.0, 1.0, -1.0) for i in range(70)]
    # 同日与未来行不得进入历史
    rows.append(('L', '2026-12-31', 0.0, 5.0, -1.0))
    rows.append(('L', '2027-01-01', 0.0, 5.0, -1.0))
    res = build_hhad_prior(-1.0, 'L', '2026-12-31', _hist_conn(tmp_path, rows),
                           params={'min_n': 60, 'half_life_days': 0})
    assert res is not None
    assert res['scope'] == 'exact' and res['n'] == 70
    assert res['n_eff'] == pytest.approx(70.0)
    assert res['probs'] == pytest.approx([1.0, 0.0, 0.0])
    assert sum(res['probs']) == pytest.approx(1.0)


def test_hhad_prior_side_fallback_uses_own_line(tmp_path):
    # 20 场 exact -1 (hs-as=2 → 覆盖); 50 场 -2 (hs-as=2 → 走盘, 自身线 margin=0)
    rows = [('L', f'2026-01-{(i % 28) + 1:02d}', 3.0, 1.0, -1.0) for i in range(20)]
    rows += [('L', f'2026-02-{(i % 28) + 1:02d}', 2.0, 0.0, -2.0) for i in range(50)]
    res = build_hhad_prior(-1.0, 'L', '2026-12-31', _hist_conn(tmp_path, rows),
                           params={'min_n': 60, 'half_life_days': 0})
    assert res['scope'] == 'side' and res['n'] == 70
    # 自身线口径: 20 场 exact -1 判胜 (margin=3-1-1=1); 50 场 side -2 走盘 → 平
    # (若被当前线 -1 平移则会误判为胜)
    assert res['probs'] == pytest.approx([20 / 70, 50 / 70, 0.0])


def test_hhad_prior_insufficient_samples_returns_none(tmp_path):
    rows = [('L', f'2026-01-{(i % 28) + 1:02d}', 2.0, 1.0, -1.0) for i in range(59)]
    assert build_hhad_prior(-1.0, 'L', '2026-12-31', _hist_conn(tmp_path, rows),
                            params={'min_n': 60, 'half_life_days': 0}) is None
    assert build_hhad_prior(None, 'L', '2026-12-31', _hist_conn(tmp_path, rows)) is None
    assert build_hhad_prior(-1.0, '', '2026-12-31', _hist_conn(tmp_path, rows)) is None
    assert build_hhad_prior(-1.0, 'L', 'bad-date', _hist_conn(tmp_path, rows)) is None


def test_hhad_prior_decay_option_reduces_neff_and_weights_recent(tmp_path):
    from datetime import date, timedelta
    today = date(2026, 12, 31)
    rows = []
    for i in range(35):  # 近 35 天: 胜 (hs-as=1 → -1 线 margin=0? 需 margin>0: hs-as=2)
        d = (today - timedelta(days=50 - (i % 35))).isoformat()
        rows.append(('L', d, 3.0, 1.0, -1.0))
    for i in range(35):  # 一年多前: 负 (0:0 at -1 → margin=-1)
        d = (today - timedelta(days=450 - (i % 35))).isoformat()
        rows.append(('L', d, 0.0, 0.0, -1.0))
    conn = _hist_conn(tmp_path, rows)
    flat = build_hhad_prior(-1.0, 'L', '2026-12-31', conn,
                            params={'min_n': 60, 'half_life_days': 0})
    decay = build_hhad_prior(-1.0, 'L', '2026-12-31', conn,
                             params={'min_n': 60, 'half_life_days': 365})
    assert flat['n'] == 70 and decay['n'] == 70
    assert decay['n_eff'] < flat['n_eff']
    assert decay['probs'][0] > flat['probs'][0]  # 近期权重更大


# ---------------------------------------------------------------- bayesian_hit_rate
def test_bayesian_hit_rate_known_beta_quantiles():
    assert beta_cdf(0.3, 1.0, 1.0) == pytest.approx(0.3)
    res = bayesian_hit_rate(5, 10)
    # Beta(6,6) 的 2.5%/97.5% 分位 (beta_cdf(0.2338,6,6)=0.0250)
    assert res['posterior_mean'] == pytest.approx(0.5)
    assert res['ci_lower'] == pytest.approx(0.2338, abs=2e-3)
    assert res['ci_upper'] == pytest.approx(0.7662, abs=2e-3)
    assert beta_cdf(res['ci_lower'], 6.0, 6.0) == pytest.approx(0.025, abs=2e-3)
    assert res['n'] == 10 and res['p_above_baseline'] == pytest.approx(
        1.0 - beta_cdf(1.0 / 3, 6.0, 6.0), abs=5e-4)


def test_bayesian_hit_rate_prior_zero_total_and_boundaries():
    res = bayesian_hit_rate(0, 0, prior_alpha=2.0, prior_beta=3.0, baseline=0.25)
    assert res['posterior_mean'] == pytest.approx(0.4)
    assert res['p_above_baseline'] == pytest.approx(1.0 - beta_cdf(0.25, 2, 3), abs=1e-4)
    assert res['ci_lower'] <= res['posterior_mean'] <= res['ci_upper']
    assert res['n'] == 0 and res['shrinkage'] == 1.0


def test_bayesian_hit_rate_input_validation():
    with pytest.raises(ValueError):
        bayesian_hit_rate(4, 3)
    with pytest.raises(ValueError):
        bayesian_hit_rate(-1, 3)
    with pytest.raises(ValueError):
        bayesian_hit_rate(1, 3, prior_alpha=-1)
    with pytest.raises(ValueError):
        bayesian_hit_rate(1, 3, baseline=-0.1)
    with pytest.raises(ValueError):
        bayesian_hit_rate(None, 3)


# ---------------------------------------------------------------- 配置
def test_bayesian_config_defaults_and_partial_override(tmp_path, monkeypatch):
    monkeypatch.delenv('SPORTTERY_BAYESIAN_PARAMS', raising=False)
    bayesian_config.clear_cache()
    base = load_bayesian_params()
    assert base['dirichlet']['correlation_discount'] == 0.5
    assert base['lambda_shrink']['fallback_k'] == 4.0
    path = tmp_path / 'p.json'
    path.write_text(json.dumps({'lambda_shrink': {'fallback_k': 9.0}}), encoding='utf-8')
    merged = load_bayesian_params(path)
    assert merged['lambda_shrink']['fallback_k'] == 9.0
    assert merged['lambda_shrink']['ratio_k'] == 8.0  # 未覆盖键回退默认
    assert merged['dirichlet']['correlation_discount'] == 0.5


def test_bayesian_config_invalid_file_falls_back(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv('SPORTTERY_BAYESIAN_PARAMS', raising=False)
    bayesian_config.clear_cache()
    bad = tmp_path / 'bad.json'
    bad.write_text('{not json', encoding='utf-8')
    got = load_bayesian_params(str(bad))
    assert got['feedback']['prob_below_global'] == 0.85
    assert '回退内置默认值' in capsys.readouterr().out
    bad.write_text(json.dumps({'dirichlet': {'correlation_discount': 5.0}}),
                   encoding='utf-8')
    got2 = load_bayesian_params(str(bad), use_cache=False)
    assert got2['dirichlet']['correlation_discount'] == 0.5


def test_feedback_rules_config_override(config_override):
    config_override({'feedback': {'prob_below_global': 0.60,
                                  'min_samples': {'league': 1, 'direction': 5,
                                                  'high_conf': 3}}})
    rules = get_feedback_rules()
    assert rules['prob_below_global'] == 0.60
    fb = {'league_samples': 1, 'league_p_below_global': 0.65}
    trig = evaluate_feedback_triggers(fb)
    assert trig['triggers'] == ['league'] and trig['penalty'] == 0.5


def test_h2h_config_override(config_override):
    config_override({'h2h': {'prior_n': 0.0, 'prior_wdl': [0.42, 0.27, 0.31]}})
    assert h2h_beta_shrink(4, 1, 0) == pytest.approx([0.8, 0.2, 0.0])


def test_gp_optimizer_reads_config_defaults(config_override):
    config_override({'gp': {'n_candidates': 17, 'xi': 0.02}})
    opt = BayesianOptimizer((SearchDimension('x', 0.0, 1.0),))
    assert opt.n_candidates == 17
    assert opt.xi == 0.02
    assert bayesian_config.load_bayesian_params()['gp']['n_candidates'] == 17


def test_hhad_prior_config_override(config_override):
    config_override({'hhad_prior': {'min_n': 100, 'half_life_days': 0}})
    assert load_bayesian_params()['hhad_prior']['min_n'] == 100

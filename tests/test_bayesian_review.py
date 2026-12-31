# -*- coding: utf-8 -*-
"""贝叶斯整改 P0 回归测试 (B-P0-1 ~ B-P0-5)。

覆盖:
  - Dirichlet CI 以最终概率为中心 (含 alpha 浓度下限触发时 final ∈ CI)
  - prob_state: posterior_ci / posterior_ci_at_fusion 双口径 + HHAD 源白名单
  - bayesian_hit_rate: total=0 先验口径、输入校验
  - data.feedback 与 verification.stats 共用精确 Beta 实现
  - 反馈概率判定 (P(θ_group<θ_global)≥0.85 等)、最小样本、每场总扣星上限
"""
import math

import pytest

from engine.bma_weights import dirichlet_ci_from_sources
from engine.feedback_rules import evaluate_feedback_triggers
from engine.prob_state import ProbState
from storage import sqlite as sqlite_store
from verification.stats import bayesian_hit_rate, beta_cdf


def test_b_p0_1_ci_centered_on_final_and_contains_final():
    final = [0.60, 0.25, 0.15]
    srcs = [[0.58, 0.26, 0.16], [0.62, 0.24, 0.14],
            [0.60, 0.25, 0.15], [0.59, 0.26, 0.15]]
    res = dirichlet_ci_from_sources(srcs, final)
    assert res is not None
    for (lo, hi), f in zip(res['ci'], final):
        assert lo <= f <= hi
    # 源间分歧越大 → CI 越宽; 源一致 → 更窄
    tight = dirichlet_ci_from_sources([[0.60, 0.25, 0.15]] * 4, final)
    wide = dirichlet_ci_from_sources(
        [[0.90, 0.05, 0.05], [0.30, 0.40, 0.30],
         [0.60, 0.25, 0.15], [0.10, 0.20, 0.70]], final)
    w_tight = sum(hi - lo for lo, hi in tight['ci'])
    w_wide = sum(hi - lo for lo, hi in wide['ci'])
    assert w_tight < w_wide
    assert tight['n_eff'] >= wide['n_eff']


def test_b_p0_1_ci_contains_final_when_alpha_floor_binds():
    # n_eff 很小 + 极端概率 → alpha_scale 下限把后验均值拉向 1/3,
    # 旧实现下 CI 以 1/3 为中心不包含 0.9; 现实现必须包含最终概率。
    final = [0.90, 0.05, 0.05]
    res = dirichlet_ci_from_sources([[0.90, 0.05, 0.05], [0.10, 0.80, 0.10]],
                                    final)
    for (lo, hi), f in zip(res['ci'], final):
        assert lo <= f <= hi
    # 退化单源分支以 final 为中心的 ±0.3
    deg = dirichlet_ci_from_sources([final], final)
    assert deg['n_eff'] == 1.0
    for (lo, hi), f in zip(deg['ci'], final):
        assert lo <= f <= hi


def test_b_p0_1_prob_state_dual_ci_and_at_fusion():
    st = ProbState('周一001')
    ci_fusion = {'ci': [[0.40, 0.50], [0.25, 0.35], [0.20, 0.30]],
                 'n_eff': 100.0, 'method': 'm'}
    ci_final = {'ci': [[0.52, 0.62], [0.20, 0.28], [0.15, 0.22]],
                'n_eff': 100.0, 'method': 'm'}
    st.set_had_posterior_ci(ci_fusion, at_fusion=True)
    st.set_had_posterior_ci(ci_final)
    d = st.to_dict()['had']
    assert d['posterior_ci']['ci_95'] == ci_final['ci']
    assert d['posterior_ci_at_fusion']['ci_95'] == ci_fusion['ci']


def test_b_p0_2_hhad_matrix_sources_keeps_elo_and_line_prior():
    st = ProbState('周一002')
    st.set_hhad_matrix_sources({
        'shin': [0.40, 0.30, 0.30],
        'power': [0.41, 0.29, 0.30],
        'poisson': [0.39, 0.31, 0.30],
        'elo': [0.50, 0.30, 0.20],
        'line_prior': [0.45, 0.30, 0.25],
        'unknown': [0.9, 0.05, 0.05],
    })
    src = st.to_dict()['hhad']['matrix_sources']
    assert set(src) == {'shin', 'power', 'poisson', 'elo', 'line_prior'}
    assert 'unknown' not in src


def test_b_p0_3_bayesian_hit_rate_zero_total_uses_prior():
    base = bayesian_hit_rate(0, 0)
    assert base['posterior_mean'] == 0.5
    assert base['post_alpha'] == 1.0 and base['post_beta'] == 1.0
    assert base['p_above_baseline'] == pytest.approx(1.0 - 1.0 / 3.0, abs=1e-3)
    assert base['ci_lower'] <= 0.5 <= base['ci_upper']

    # 分层先验: 均值 = α0/(α0+β0), P(θ>baseline) = 1 - I_baseline(α0, β0)
    hier = bayesian_hit_rate(0, 0, prior_alpha=3.0, prior_beta=2.0, baseline=0.5)
    assert hier['posterior_mean'] == pytest.approx(0.6)
    assert hier['p_above_baseline'] == pytest.approx(
        1.0 - beta_cdf(0.5, 3.0, 2.0), abs=1e-4)
    assert hier['n'] == 0
    # baseline=0/1 合法边界
    assert bayesian_hit_rate(0, 0, baseline=0.0)['p_above_baseline'] == 1.0
    assert bayesian_hit_rate(0, 0, baseline=1.0)['p_above_baseline'] == 0.0


def test_b_p0_3_bayesian_hit_rate_validates_and_handles_edges():
    full = bayesian_hit_rate(10, 10)
    assert full['posterior_mean'] > 0.8
    none = bayesian_hit_rate(0, 10)
    assert none['posterior_mean'] < 0.2
    assert full['posterior_mean'] > none['posterior_mean']
    for hits, total in [(3, 2), (-1, 5), (1, -1), (0.5, -1)]:
        with pytest.raises(ValueError):
            bayesian_hit_rate(hits, total)
    with pytest.raises(ValueError):
        bayesian_hit_rate(1, 2, prior_alpha=0, prior_beta=1)
    with pytest.raises(ValueError):
        bayesian_hit_rate(1, 2, baseline=1.5)
    with pytest.raises(ValueError):
        bayesian_hit_rate('x', 2)


def _make_feedback_db(tmp_path, monkeypatch, rows):
    import data.feedback as feedback
    import v215_verify
    path = tmp_path / 'regression.db'
    monkeypatch.setattr(v215_verify, 'DB_PATH', str(path))
    monkeypatch.setattr(feedback, '_FEEDBACK_CACHE', {})
    v215_verify.init_db()
    conn = sqlite_store.connect(path)
    conn.executemany(
        "INSERT INTO verify_history(verify_date, match_key, pred_file, league, "
        "pred_had_dir, pred_had_conf, pred_had_odds, had_hit) "
        "VALUES(?,?,?,?,?,?,?,?)", rows)
    conn.commit()
    conn.close()
    return path


def test_b_p0_4_feedback_uses_exact_beta_posterior(tmp_path, monkeypatch):
    import data.feedback as feedback
    rows = [
        ('2026-11-25', 'A', 'pred.json', 'Test', '胜', '★★★★', 2.0, 1),
        ('2026-11-25', 'B', 'pred.json', 'Test', '胜', '★★★★', 2.0, 1),
        ('2026-11-25', 'C', 'pred.json', 'Other', '胜', '★★★', 2.0, 0),
        ('2026-11-25', 'D', 'pred.json', 'Test', '负', '★', 2.0, 1),
    ]
    path = _make_feedback_db(tmp_path, monkeypatch, rows)
    fb = feedback.query_historical_feedback('Test', '胜', 4.0, 2.0, db_path=str(path))
    assert fb is not None
    total, hits = 4, 3
    global_rate = hits / total
    pa, pb = global_rate * 5.0, (1 - global_rate) * 5.0
    # 联赛 Test 3 场 3 中 (A/B/D) → 与精确 Beta 实现一致
    exp = bayesian_hit_rate(3, 3, prior_alpha=pa, prior_beta=pb)
    assert fb['league_rate'] == pytest.approx(exp['posterior_mean'] * 100, abs=0.05)
    assert fb['league_ci'] == (f"{exp['ci_lower'] * 100:.0f}%-"
                               f"{exp['ci_upper'] * 100:.0f}%")
    # 概率字段与 beta_cdf 同源
    assert fb['league_p_below_global'] == pytest.approx(
        beta_cdf(global_rate, pa + 3, pb + 0), abs=1e-3)
    assert 'high_conf_p_below_50' in fb
    # 输出字段供 confidence 判定
    assert 'triggers' in fb and 'penalty_stars' in fb


def test_b_p0_4_verify_overall_uses_same_hier_prior(tmp_path, monkeypatch):
    import v215_verify
    rows = [
        ('2026-11-25', 'A', 'pred.json', 'Test', '胜', '★★★★', 2.0, 1),
        ('2026-11-25', 'B', 'pred.json', 'Test', '胜', '★★★★', 2.0, 1),
        ('2026-11-25', 'C', 'pred.json', 'Test', '胜', '★★★★', 2.0, 0),
    ]
    _make_feedback_db(tmp_path, monkeypatch, rows)
    res = v215_verify.get_prediction_feedback()
    hp = res['hier_prior']
    exp = bayesian_hit_rate(2, 3, prior_alpha=hp['prior_alpha'],
                            prior_beta=hp['prior_beta'])
    assert res['bayesian_overall']['posterior_mean'] == exp['posterior_mean']
    assert res['bayesian_overall']['ci_lower'] == exp['ci_lower']
    assert res['bayesian_overall']['ci_upper'] == exp['ci_upper']


def test_b_p0_5_probability_rules_and_penalty_cap():
    # 高置信点估计 50.6%, 但 P(θ<50%) 仅 0.47 → 不触发警告 (旧规则会因 <50 或临界抖动)
    near = {'high_conf_samples': 32, 'high_conf_p_below_50': 0.4717,
            'high_conf_p_below_45': 0.2493, 'high_conf_p_below_40': 0.0982}
    r = evaluate_feedback_triggers(near)
    assert r['triggers'] == [] and r['penalty'] == 0.0

    # 小样本即使点估计很低也不触发
    tiny = {'league_samples': 2, 'league_p_below_global': 0.99,
            'direction_samples': 4, 'direction_p_below_global': 0.99,
            'high_conf_samples': 2, 'high_conf_p_below_50': 0.99,
            'high_conf_p_below_45': 0.99, 'high_conf_p_below_40': 0.99}
    assert evaluate_feedback_triggers(tiny)['triggers'] == []

    # 全部触发时总扣星封顶 1.0★, 且 p40 触发给出 3.5★ 封顶
    allbad = {'league_samples': 10, 'league_p_below_global': 0.90,
              'direction_samples': 10, 'direction_p_below_global': 0.90,
              'high_conf_samples': 10, 'high_conf_p_below_50': 0.95,
              'high_conf_p_below_45': 0.92, 'high_conf_p_below_40': 0.90}
    r = evaluate_feedback_triggers(allbad)
    assert r['penalty'] == 1.0
    assert r['cap_score'] == 3.5
    assert r['warning'] is True
    assert set(r['triggers']) == {'league', 'direction', 'calibration_warning',
                                  'high_conf_45', 'high_conf_40'}

    # 仅联赛显著低于全局 → 0.5★
    only_lg = {'league_samples': 10, 'league_p_below_global': 0.85}
    r = evaluate_feedback_triggers(only_lg)
    assert r['triggers'] == ['league'] and r['penalty'] == 0.5


def test_b_p0_5_confidence_applies_capped_feedback_penalty():
    from engine.confidence import compute_confidence
    from tests.test_star_rating_consistency import _ctx

    bad = {'league_samples': 10, 'league_p_below_global': 0.95,
           'direction_samples': 10, 'direction_p_below_global': 0.95,
           'high_conf_samples': 10, 'high_conf_p_below_50': 0.95,
           'high_conf_p_below_45': 0.92, 'high_conf_p_below_40': 0.90}
    ctx = _ctx(odds=1.9, had_probs=[0.55, 0.25, 0.20],
               hhad_final_probs=[0.45, 0.30, 0.25], hhad_odds_val=2.1)
    base = compute_confidence(ctx, feedback_fn=lambda **kw: {})
    out = compute_confidence(ctx, feedback_fn=lambda **kw: bad)
    # 5 项触发本应 -2.5★, 上限封顶为 -1.0★
    assert base['hhad_conf_score'] - out['hhad_conf_score'] == pytest.approx(1.0)
    assert any('合计-1.0★' in n for n in out['notes'])
    assert out['hhad_conf_score'] >= 1.0

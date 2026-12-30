"""6 项准确度改进门控的回归测试（verify_history 2026-12-30 评估定参）。"""
from __future__ import annotations

from engine.accuracy_improvements import (
    ANCHOR_MODEL_WEIGHT_CAP, AWAY_FAV_CAP, CRS_TOP1_SHRINK, HAD_SIDE_CAP,
    anchor_deviation_significant, apply_draw_channel, apply_ttg_tail_gate,
    cap_extreme_probabilities, diversify_score_top1, draw_channel_exempt,
    draw_difficulty_discount, league_risk_cap,
)
from engine.markets import compute_total_goals


def test_cap_extreme_probabilities_symmetric_and_mass_conserving():
    p, applied = cap_extreme_probabilities([0.78, 0.12, 0.10], {'h': 1.30, 'd': 4.50, 'a': 8.00})
    assert applied
    assert abs(p[0] - HAD_SIDE_CAP) < 0.02
    assert abs(sum(p) - 1.0) < 1e-9
    assert p[1] > 0.12  # 溢出主要回补平局
    q, applied2 = cap_extreme_probabilities([0.10, 0.12, 0.78], {'h': 8.00, 'd': 4.50, 'a': 1.30})
    assert applied2
    assert abs(q[2] - AWAY_FAV_CAP) < 0.02
    assert abs(sum(q) - 1.0) < 1e-9


def test_cap_extreme_probabilities_away_favorite_tighter():
    p, applied = cap_extreme_probabilities([0.10, 0.15, 0.75], {'h': 7.00, 'd': 3.80, 'a': 1.45})
    assert applied
    assert p[2] <= AWAY_FAV_CAP + 0.01
    assert abs(sum(p) - 1.0) < 1e-9


def test_draw_channel_requires_prob_and_draw_odds_support():
    p, on, _ = apply_draw_channel([0.36, 0.31, 0.33], {'h': 2.60, 'd': 3.20, 'a': 2.80})
    assert on
    assert p.index(max(p)) == 1
    assert p[1] >= 0.30
    assert abs(sum(p) - 1.0) < 1e-9
    assert draw_channel_exempt(p, {'h': 2.60, 'd': 3.20, 'a': 2.80})
    # 平赔过高 → 无支撑
    _, on2, _ = apply_draw_channel([0.36, 0.31, 0.33], {'h': 2.60, 'd': 4.60, 'a': 2.80})
    assert not on2
    # 平局概率不足 30%
    _, on3, _ = apply_draw_channel([0.46, 0.26, 0.28], {'h': 2.00, 'd': 3.20, 'a': 3.80})
    assert not on3
    # 与最高胜/负差距过大
    _, on4, _ = apply_draw_channel([0.52, 0.30, 0.18], {'h': 1.90, 'd': 3.20, 'a': 4.20})
    assert not on4


def test_ttg_tail_gate_only_changes_main_not_probs():
    probs = {
        '0球': 0.02, '1球': 0.06, '2球': 0.18, '3球': 0.22,
        '4球': 0.22, '5球': 0.16, '6球': 0.09, '7+球': 0.05,
    }
    main, info = apply_ttg_tail_gate(probs, 3.6)
    assert info['applied'] is True
    assert main == '4球'
    assert abs(sum(probs.values()) - 1.0) < 1e-9
    # 低 λ 不触发
    main2, info2 = apply_ttg_tail_gate(probs, 2.1)
    assert info2['applied'] is False
    assert main2 == '3球'
    # 端到端输出包含门控标记
    out = compute_total_goals(2.0, 1.6, ttg_market=None)
    assert 'tail_gate_applied' in out
    assert isinstance(out['tail_gate_applied'], bool)


def test_diversify_score_top1_conserves_and_preserves_shared_grid():
    grid = {'1-1': 0.14, '1-2': 0.11, '2-0': 0.09, '2-1': 0.08, '0-1': 0.07}
    tot = sum(grid.values())
    grid = {k: v / tot for k, v in grid.items()}
    scores = {
        'top3_filtered': [['1-1', 14.0], ['1-2', 11.0], ['2-0', 9.0]],
        'high_top3': [['1-1', 14.0], ['1-2', 11.0], ['2-0', 9.0]],
        'top5_raw': [['1-1', 14.0], ['1-2', 11.0], ['2-0', 9.0], ['2-1', 8.0], ['0-1', 7.0]],
        'all_probs': dict(grid),
        'poisson_wdl': [40.0, 25.0, 35.0],
        'hhad_wdl': [30.0, 20.0, 50.0],
    }
    out, changed = diversify_score_top1(scores)
    assert changed
    assert out['score_top1_diversified'] is True
    assert abs(out['all_probs']['1-1'] - grid['1-1'] * CRS_TOP1_SHRINK) < 1e-9
    assert abs(sum(out['all_probs'].values()) - 1.0) < 1e-9
    assert out['top3_filtered'][0][0] == '1-1'
    assert out['poisson_wdl'] == [40.0, 25.0, 35.0]
    assert out['hhad_wdl'] == [30.0, 20.0, 50.0]
    # 低概率 1-1 或缺失 all_probs 不收缩
    low = {'all_probs': {'1-1': 0.10, '1-2': 0.11, '2-0': 0.79},
           'top3_filtered': [['1-1', 10.0], ['1-2', 11.0]]}
    _, changed2 = diversify_score_top1(low)
    assert not changed2
    _, changed3 = diversify_score_top1({'top3_filtered': [['1-1', 14.0], ['1-2', 11.0]]})
    assert not changed3


def test_league_risk_cap_and_draw_difficulty_discount():
    s1, on1 = league_risk_cap('英冠', 4.5)
    assert s1 == 3.5 and on1
    s2, on2 = league_risk_cap('英超', 4.5)
    assert s2 == 4.0 and on2
    s3, on3 = league_risk_cap('德甲', 4.5)
    assert s3 == 4.5 and not on3
    assert draw_difficulty_discount(80.0, [0.40, 0.32, 0.28]) < 80.0
    assert draw_difficulty_discount(80.0, None) == 80.0


def test_anchor_deviation_significant():
    assert anchor_deviation_significant(0.16, 0.65, 80, 0.42)
    assert not anchor_deviation_significant(0.14, 0.65, 80, 0.42)
    assert not anchor_deviation_significant(0.16, 0.50, 80, 0.42)
    assert not anchor_deviation_significant(0.16, 0.65, 60, 0.42)
    assert not anchor_deviation_significant(0.16, 0.65, 80, 0.30)


def test_anchor_model_weight_cap():
    assert ANCHOR_MODEL_WEIGHT_CAP == 0.45


def test_predict_match_wires_extreme_cap_and_goal_tail_gate():
    """端到端接线: 强热门场景触发高置信收口, 且 TTG 保留尾部门控标记。"""
    from conftest import make_runtime, make_sp
    from engine.predict import predict_match

    sp = make_sp()
    sp['HAD'] = {'h': 1.12, 'd': 7.50, 'a': 18.00}
    sp['ouzhi'].update({'latest_w': 1.12, 'latest_d': 7.50, 'latest_l': 18.00,
                        'init_w': 1.12, 'init_d': 7.50, 'init_l': 18.00})
    sp['shuju']['avg_odds'] = {'w': 1.12, 'd': 7.50, 'l': 18.00}
    res = predict_match('周六001', sp, runtime=make_runtime())
    probs = [float(x.rstrip('%')) / 100.0 for x in res['HAD']['p'].split('/')]
    assert abs(sum(probs) - 1.0) < 0.02
    assert max(probs) <= HAD_SIDE_CAP + 0.02
    assert isinstance(res['prob_state']['plays']['total_goals'].get('tail_gate_applied'), bool)


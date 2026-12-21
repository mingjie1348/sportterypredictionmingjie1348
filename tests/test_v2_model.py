import numpy as np

from prediction_v2.dataset import FEATURE_NAMES, MarketSample
from prediction_v2.model import (
    BacktestResult, FoldResult, ModelConfig, apply_temperature, blend,
    calibration_bins, fit_temperature, history_from_rows, matrix, paired_delta,
    proper_scores, summarize, targets, walk_forward,
)


def _sample(i, market='HAD'):
    date = f'2024-{1 + i // 28:02d}-{1 + i % 28:02d}'
    target = i % 3
    p = [0.2, 0.2, 0.2]
    p[target] = 0.6
    feats = tuple(float((i + j) % 11) if j % 4 else None for j in range(len(FEATURE_NAMES)))
    return MarketSample(
        match_id=i, match_key=str(i), date=date, league='L', home='H', away='A',
        market=market, odds=(2.0, 3.0, 4.0), market_probs=tuple(p),
        target=target, goal_line=None, features=feats, feature_asof=None,
        snapshot_seq=1, snapshot_time=None,
    )


def test_matrix_targets_and_score_contract():
    samples = tuple(_sample(i) for i in range(6))
    x = matrix(samples)
    assert x.shape == (6, len(FEATURE_NAMES))
    assert np.isnan(x[:, 0]).all()
    assert np.isfinite(x[:, 1]).all()
    assert targets(samples).tolist() == [0, 1, 2, 0, 1, 2]
    probs = np.asarray([s.market_probs for s in samples])
    score = proper_scores(probs, targets(samples))
    assert score['n'] == 6
    assert score['hit'] == 1.0
    assert 0.0 < score['rps'] < 1.0
    assert score['rps'] < score['brier']
    assert sum(b['n'] for b in calibration_bins(probs, targets(samples))) == 6


def test_blend_and_temperature_keep_simplex():
    market = np.asarray([[0.5, 0.3, 0.2], [0.2, 0.5, 0.3]])
    model = np.asarray([[0.1, 0.2, 0.7], [0.6, 0.3, 0.1]])
    for p in (blend(market, model, 0.25), apply_temperature(blend(market, model, 0.25), 1.3)):
        assert np.allclose(p.sum(axis=1), 1.0)
        assert (p > 0).all()
    y = np.asarray([2, 0])
    t = fit_temperature(market, y)
    assert 0.6 <= t <= 1.8


def test_paired_delta_sign_and_determinism():
    y = np.asarray([0, 1, 2] * 20)
    market = np.tile([0.6, 0.3, 0.1], (60, 1))
    worse = np.tile([0.1, 0.1, 0.8], (60, 1))
    first = paired_delta(market, worse, y, n_boot=100)
    second = paired_delta(market, worse, y, n_boot=100)
    assert first == second
    assert first['dlogloss'] > 0 and first['drps'] > 0
    assert first['dlogloss_ci'][0] <= first['dlogloss'] <= first['dlogloss_ci'][1]


def test_paired_delta_cluster_bootstrap_and_zero_variance_refusal():
    y = np.asarray([0, 0, 1, 1])
    base = np.asarray([[0.8, 0.1, 0.1], [0.8, 0.1, 0.1],
                       [0.1, 0.8, 0.1], [0.1, 0.8, 0.1]])
    candidate = np.asarray([[0.8, 0.1, 0.1], [0.8, 0.1, 0.1],
                            [0.1, 0.1, 0.8], [0.1, 0.1, 0.8]])
    clusters = ['2024-01-01', '2024-01-01', '2024-01-02', '2024-01-02']
    first = paired_delta(base, candidate, y, n_boot=100, clusters=clusters)
    second = paired_delta(base, candidate, y, n_boot=100, clusters=clusters)
    assert first == second
    assert first['bootstrap_unit'] == 'cluster' and first['n_clusters'] == 2
    assert first['dlogloss'] > 0 and first['drps'] > 0
    assert None not in first['dlogloss_ci'] and None not in first['drps_ci']

    identical = paired_delta(base, base, y, n_boot=100)
    assert identical['dlogloss_ci'] == [None, None]
    assert identical['drps_ci'] == [None, None]


def test_history_from_rows_preserves_confirmation_oos_state():
    rows = [
        {'market': [0.6, 0.3, 0.1], 'model': [0.5, 0.3, 0.2], 'target': 0},
        {'market': [0.2, 0.5, 0.3], 'model': [0.3, 0.4, 0.3], 'target': 1},
    ]
    history = history_from_rows(rows)
    assert len(history) == 1
    assert history[0]['market'].shape == (2, 3)
    assert history[0]['model'].shape == (2, 3)
    assert history[0]['y'].tolist() == [0, 1]
    assert history_from_rows([]) == []


def _summary_result(flat_second_fold=False):
    rows = []
    for i in range(240):
        second = i >= 120
        month = 4 if second else 1
        day = 1 + (i % 120) // 6
        y = i % 3
        market_true = 0.50 + 0.02 * ((i // 6) % 5)
        market = [(1.0 - market_true) / 2.0] * 3
        market[y] = market_true
        candidate_true = market_true + 0.05
        candidate = [(1.0 - candidate_true) / 2.0] * 3
        candidate[y] = candidate_true
        if second and flat_second_fold:
            candidate = list(market)
        rows.append({
            'match_id': i, 'date': f'2025-{month:02d}-{day:02d}', 'league': 'L',
            'market_name': 'HAD', 'home': 'H', 'away': 'A', 'target': y,
            'odds': [2.0, 3.0, 4.0], 'goal_line': None, 'data_quality': 1.0,
            'market': market, 'model': candidate, 'blend': candidate,
            'calibrated': candidate,
        })
    folds = (
        FoldResult('HAD', '2025-01-01', '2025-01-20', 120, 1000, 0.5, 1.0),
        FoldResult('HAD', '2025-04-01', '2025-04-20', 120, 1120, 0.5, 1.0),
    )
    return BacktestResult('HAD', tuple(rows), folds, ModelConfig(), '2025-01-01', 1000)


def test_summarize_requires_cluster_ci_effects_and_period_consistency():
    report = summarize(_summary_result(), min_oos=200, selection_policies=())
    assert report['historical_gate_passed'] is True
    assert report['historical_gate']['cluster_ci_ok'] is True
    assert report['historical_gate']['effect_ok'] is True
    assert report['period_consistency']['passed'] is True
    assert report['calibrated_vs_market']['bootstrap_unit'] == 'cluster'
    assert report['calibrated_vs_market']['n_clusters'] == 40


def test_summarize_refuses_overall_gain_when_one_fold_is_flat():
    report = summarize(_summary_result(flat_second_fold=True), min_oos=200,
                       selection_policies=())
    assert report['calibrated_vs_market']['dlogloss'] < 0
    assert report['period_consistency']['passed'] is False
    assert report['historical_gate_passed'] is False
    assert '一致性' in report['historical_gate']['reason']


def test_walk_forward_has_only_forward_folds_and_is_deterministic():
    samples = tuple(_sample(i) for i in range(120))
    cfg = ModelConfig(n_estimators=8, max_depth=2, min_child_weight=1.0)
    result = walk_forward(samples, 'HAD', valid_from='2024-03-01',
                          fold_days=30, min_train=30, config=cfg)
    assert result.rows
    assert all(r['date'] >= '2024-03-01' for r in result.rows)
    assert [f.train_n for f in result.folds] == sorted(f.train_n for f in result.folds)
    assert result.folds[0].weight == 0.0
    repeated = walk_forward(samples, 'HAD', valid_from='2024-03-01',
                            fold_days=30, min_train=30, config=cfg)
    assert result.rows == repeated.rows
    probs = np.asarray([r['calibrated'] for r in result.rows])
    assert np.allclose(probs.sum(axis=1), 1.0)

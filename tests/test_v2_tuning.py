from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from prediction_v2 import tuning
from prediction_v2.dataset import FEATURE_NAMES, MarketSample
from prediction_v2.model import ModelConfig


def _samples(n=300):
    start = date(2023, 1, 1)
    rows = []
    for i in range(n):
        target = i % 3
        market = (0.55, 0.25, 0.20)
        if target == 1:
            market = (0.20, 0.55, 0.25)
        elif target == 2:
            market = (0.20, 0.25, 0.55)
        rows.append(MarketSample(
            match_id=i, match_key=str(i), date=(start + timedelta(days=i)).isoformat(),
            league='L', home='H', away='A', market='HAD', odds=(2.0, 3.0, 4.0),
            market_probs=market, target=target, goal_line=None,
            features=tuple(None for _ in FEATURE_NAMES), feature_asof=None,
            snapshot_seq=1, snapshot_time=None,
        ))
    return tuple(rows)


def test_search_space_matches_model_config_and_is_single_source():
    fields = {dimension.name for dimension in tuning.V2_SEARCH_SPACE}
    assert fields <= set(ModelConfig().__dict__)
    assert 'random_state' not in fields
    assert len(fields) == len(tuning.V2_SEARCH_SPACE)


def test_holdout_gate_requires_sample_effect_ci_and_period_consistency():
    good = {'dlogloss': -0.01, 'drps': -0.005,
            'dlogloss_ci': [-0.02, -0.001], 'drps_ci': [-0.01, -0.001]}
    consistency = {'passed': True}
    assert tuning.holdout_gate(good, 200, 200, consistency=consistency)[0] is True
    assert tuning.holdout_gate(good, 199, 200, consistency=consistency)[0] is False
    crossing = dict(good, dlogloss_ci=[-0.02, 0.001])
    assert tuning.holdout_gate(crossing, 200, 200, consistency=consistency)[0] is False
    tiny = dict(good, dlogloss=-0.001, drps=-0.0005)
    assert tuning.holdout_gate(tiny, 200, 200, consistency=consistency)[0] is False
    missing = dict(good, drps_ci=[None, None])
    assert tuning.holdout_gate(missing, 200, 200, consistency=consistency)[0] is False
    zero_variance = dict(good, dlogloss_ci=[-0.01, -0.01])
    assert tuning.holdout_gate(zero_variance, 200, 200, consistency=consistency)[0] is False
    inconsistent = {'passed': False}
    assert tuning.holdout_gate(good, 200, 200, consistency=inconsistent)[0] is False


def test_period_consistency_requires_all_eligible_folds_and_years_positive():
    base_rows = [
        {'date': '2024-01-01', 'target': 0, 'calibrated': [0.6, 0.3, 0.1]},
        {'date': '2024-04-01', 'target': 0, 'calibrated': [0.6, 0.3, 0.1]},
        {'date': '2025-01-01', 'target': 0, 'calibrated': [0.6, 0.3, 0.1]},
        {'date': '2025-04-01', 'target': 0, 'calibrated': [0.6, 0.3, 0.1]},
    ]
    candidate_rows = [
        dict(row, calibrated=[0.8, 0.1, 0.1]) for row in base_rows
    ]
    folds = [
        SimpleNamespace(start='2024-01-01', end='2024-03-31'),
        SimpleNamespace(start='2024-04-01', end='2024-12-31'),
        SimpleNamespace(start='2025-01-01', end='2025-12-31'),
    ]
    report = tuning.period_consistency(
        base_rows, candidate_rows, folds, min_period_n=1)
    assert report['passed'] is True
    assert report['folds']['positive'] == 3
    assert report['years']['positive'] == 2

    candidate_rows[0]['calibrated'] = [0.1, 0.1, 0.8]
    assert tuning.period_consistency(
        base_rows, candidate_rows, folds, min_period_n=1)['passed'] is False


def test_tuning_never_exposes_confirmation_or_final_to_development(monkeypatch):
    samples = _samples(400)
    calls = []

    def fake_walk_forward(part, market, *, valid_from, fold_days, min_train, config,
                          initial_history=None):
        test = [sample for sample in part if sample.date >= valid_from]
        confidence = 0.80 if config.learning_rate >= 0.07 else 0.55
        rows = []
        for sample in test:
            probs = [0.10, 0.10, 0.10]
            probs[sample.target] = confidence
            probs[(sample.target + 1) % 3] += 1.0 - confidence - 0.20
            rows.append({
                'match_id': sample.match_id, 'date': sample.date,
                'target': sample.target, 'calibrated': probs,
            })
        calls.append({
            'max_date': max((s.date for s in part), default=None),
            'valid_from': valid_from, 'config': config,
        })
        return SimpleNamespace(rows=tuple(rows), folds=())

    monkeypatch.setattr(tuning, 'walk_forward', fake_walk_forward)
    monkeypatch.setattr(tuning, 'summarize', lambda result, min_oos: {'n': len(result.rows)})
    report = tuning.tune_market(
        samples, 'HAD', tune_from='2023-06-01', confirm_from='2024-01-01',
        final_test_from='2024-02-01', n_trials=5, n_initial=2,
        n_candidates=64, fold_days=30, min_train=30, min_oos=20, bootstrap_reps=30,
    )
    assert len(calls) >= 6
    assert all(call['max_date'] < '2024-01-01' for call in calls[:5])
    assert all(call['valid_from'] == '2023-06-01' for call in calls[:5])
    assert all(call['valid_from'] == '2024-01-01' for call in calls[5:])
    assert all(call['max_date'] < '2024-02-01' for call in calls[5:])
    assert report['split']['development_end_exclusive'] == '2024-01-01'
    assert report['split']['confirmation_end_exclusive'] == '2024-02-01'
    assert report['split']['n_confirmation_evaluated'] > 0
    assert report['final_test']['evaluated'] is False
    assert report['final_test']['evaluation_count'] == 0
    assert report['production_action'] == 'none_shadow_only'
    assert report['production_changed'] is False
    assert report['promotion_allowed'] is False
    assert report['confirmation']['promotion_allowed'] is False
    assert report['final_test']['promotion_allowed'] is False


def test_final_test_runs_once_only_after_confirmation_passes(monkeypatch):
    samples = _samples(500)
    calls = []
    candidate = ModelConfig(learning_rate=0.08)
    candidate_params = {
        dimension.name: getattr(candidate, dimension.name)
        for dimension in tuning.V2_SEARCH_SPACE
    }
    optimization = SimpleNamespace(
        best=SimpleNamespace(params=candidate_params, value=0.8, index=1),
        kernel='fake', trials=(),
    )

    class FakeOptimizer:
        def __init__(self, *args, **kwargs):
            pass

        def optimize(self, objective, n_trials):
            objective(candidate_params)
            return optimization

    def fake_walk_forward(part, market, *, valid_from, fold_days, min_train, config,
                          initial_history=None):
        test = [sample for sample in part if sample.date >= valid_from]
        rows = []
        for sample in test:
            confidence = (0.75 + (sample.match_id % 5) * 0.02
                          if config.learning_rate >= 0.07 else 0.55)
            probs = [0.05, 0.05, 0.05]
            probs[sample.target] = confidence
            probs[(sample.target + 1) % 3] = 1.0 - confidence - 0.10
            rows.append({
                'match_id': sample.match_id, 'date': sample.date,
                'target': sample.target, 'market': list(sample.market_probs),
                'model': probs, 'calibrated': probs,
            })
        midpoint = rows[len(rows) // 2]['date']
        second_start = (date.fromisoformat(midpoint) + timedelta(days=1)).isoformat()
        folds = [
            SimpleNamespace(start=rows[0]['date'], end=midpoint),
            SimpleNamespace(start=second_start, end=rows[-1]['date']),
        ]
        calls.append({
            'valid_from': valid_from, 'max_date': max(s.date for s in part),
            'config': config, 'history': initial_history,
        })
        return SimpleNamespace(rows=tuple(rows), folds=folds)

    monkeypatch.setattr(tuning, 'BayesianOptimizer', FakeOptimizer)
    monkeypatch.setattr(tuning, 'walk_forward', fake_walk_forward)
    monkeypatch.setattr(tuning, 'summarize', lambda result, min_oos: {'n': len(result.rows)})
    report = tuning.tune_market(
        samples, 'HAD', tune_from='2023-06-01', confirm_from='2024-01-01',
        final_test_from='2024-03-01', n_trials=2, n_initial=1,
        n_candidates=16, fold_days=15, min_train=10, min_oos=5, bootstrap_reps=100,
    )
    assert report['confirmation']['historical_gate_passed'] is True
    assert report['final_test']['evaluated'] is True
    assert report['final_test']['evaluation_count'] == 1
    assert report['final_test']['historical_gate_passed'] is True
    assert report['historical_gate_passed'] is True
    assert report['evidence_status'] == 'final_test_passed_shadow_only'
    final_calls = [call for call in calls if call['valid_from'] == '2024-03-01']
    assert len(final_calls) == 2
    assert all(call['history'] for call in final_calls)
    assert all(call['max_date'] >= '2024-03-01' for call in final_calls)
    assert report['promotion_allowed'] is False
    assert report['production_evidence_complete'] is False


def test_tuning_rejects_invalid_split_and_empty_final_test():
    samples = _samples(40)
    with pytest.raises(ValueError):
        tuning.tune_market(samples, 'HAD', tune_from='2024-01-01',
                           confirm_from='2023-01-01', final_test_from='2023-02-01',
                           n_trials=2, n_initial=1)
    with pytest.raises(ValueError):
        tuning.tune_market(samples, 'HHAD', tune_from='2023-01-01',
                           confirm_from='2023-02-01', final_test_from='2023-03-01',
                           n_trials=2, n_initial=1)
    with pytest.raises(ValueError):
        tuning.tune_market(samples, 'HAD', tune_from='2023-01-01',
                           confirm_from='2023-02-01', final_test_from='2023-03-01',
                           n_trials=2, n_initial=1)

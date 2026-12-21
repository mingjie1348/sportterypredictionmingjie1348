import math

import pytest

from calibrate.bayesian import BayesianOptimizer, SearchDimension


def test_mixed_dimensions_roundtrip_and_bounds():
    dimensions = (
        SearchDimension('depth', 2, 6, 'int'),
        SearchDimension('rate', 0.01, 0.2, 'log'),
        SearchDimension('fraction', 0.5, 1.0),
    )
    params = {'depth': 4, 'rate': 0.05, 'fraction': 0.8}
    optimizer = BayesianOptimizer(dimensions, n_candidates=32)
    encoded = optimizer._encode(params)
    decoded = optimizer._decode(encoded)
    assert decoded['depth'] == params['depth']
    assert decoded['rate'] == pytest.approx(params['rate'])
    assert decoded['fraction'] == pytest.approx(params['fraction'])
    assert dimensions[0].decode(-1) == 2
    assert dimensions[0].decode(2) == 6
    assert dimensions[1].decode(0) == pytest.approx(0.01)
    assert dimensions[1].decode(1) == pytest.approx(0.2)
    assert dimensions[1].encode(dimensions[1].decode(1)) == pytest.approx(1.0)
    with pytest.raises(ValueError):
        dimensions[1].encode(0.0)
    with pytest.raises(ValueError):
        SearchDimension('bad', 0, 1, 'log')
    with pytest.raises(ValueError):
        SearchDimension('bad', 1.5, 3.5, 'int')
    result = BayesianOptimizer(dimensions, initial_points=[params]).optimize(
        lambda values: 1.0, 1)
    assert result.trials[0].params == params


def test_gaussian_process_optimizer_is_deterministic_and_improves_baseline():
    dimensions = (
        SearchDimension('x', 0.0, 1.0),
        SearchDimension('y', 0.0, 1.0),
        SearchDimension('depth', 2, 8, 'int'),
    )
    target = (0.23, 0.71, 5)

    def objective(params):
        value = ((params['x'] - target[0]) ** 2
                 + (params['y'] - target[1]) ** 2
                 + ((params['depth'] - target[2]) / 6.0) ** 2)
        return value, {'squared_error': value}

    kwargs = dict(seed=17, n_initial=5, n_candidates=192,
                  initial_points=[{'x': 0.5, 'y': 0.5, 'depth': 2}])
    first = BayesianOptimizer(dimensions, **kwargs).optimize(objective, 18)
    second = BayesianOptimizer(dimensions, **kwargs).optimize(objective, 18)
    assert first.trials == second.trials
    assert first.trials[0].params == {'x': 0.5, 'y': 0.5, 'depth': 2}
    assert first.best.value < first.trials[0].value
    assert first.best.value < 0.08
    assert first.best.params['depth'] in range(2, 9)
    assert any(t.acquisition is not None for t in first.trials[5:])
    assert all(math.isfinite(t.value) for t in first.trials)
    assert first.kernel['constant'] is False


def test_flat_objective_keeps_searching_without_nan():
    dimensions = (SearchDimension('x', 0.0, 1.0), SearchDimension('y', 0.0, 1.0))
    result = BayesianOptimizer(dimensions, seed=3, n_initial=3, n_candidates=64).optimize(
        lambda params: 1.0, 8)
    assert result.best.value == 1.0
    assert len({trial.params['x'] for trial in result.trials}) > 1
    assert result.kernel['constant'] is True
    assert all(trial.acquisition is None or math.isfinite(trial.acquisition)
               for trial in result.trials)


def test_optimizer_rejects_invalid_trial_counts_and_nonfinite_values():
    dimensions = (SearchDimension('x', 0.0, 1.0),)
    with pytest.raises(ValueError):
        BayesianOptimizer(dimensions).optimize(lambda params: 1.0, 0)
    with pytest.raises(ValueError):
        BayesianOptimizer(dimensions).optimize(lambda params: float('nan'), 1)

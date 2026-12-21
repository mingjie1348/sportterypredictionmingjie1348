"""影子校准脚本的纯函数回归 (不触网/不写库)。"""
import math

import pytest

from scripts.shadow_calibration import (
    _apply, _fit, _fit_platt, _metrics, _parse_probs, _pav, _sigmoid,
    _verdict, _walk_forward,
)


def test_parse_probs_normalizes():
    p = _parse_probs('28%/34%/38%')
    assert p == pytest.approx((0.28, 0.34, 0.38))
    assert sum(p) == pytest.approx(1.0)
    assert _parse_probs('') is None
    assert _parse_probs('50%/50%') is None
    assert _parse_probs('28%/33%/38%') == pytest.approx((28 / 99, 33 / 99, 38 / 99))
    assert _parse_probs('50%/60%/90%') is None
    assert _parse_probs(None) is None


def test_metrics_known_values():
    # 28/34/38, 实际主胜: Brier=0.7784, LogLoss=-ln(.28), RPS=0.3314
    m = _metrics([((0.28, 0.34, 0.38), 0)])
    assert m['brier'] == pytest.approx(0.7784, abs=1e-4)
    assert m['logloss'] == pytest.approx(-math.log(0.28), abs=1e-4)
    assert m['rps'] == pytest.approx(0.3314, abs=1e-4)
    assert m['hit'] == 0.0
    assert m['conf'] == 0.38
    assert _metrics([])['n'] == 0


def test_pav_monotone():
    curve = _pav([(0.1, 0), (0.2, 1), (0.3, 0), (0.9, 1)])
    ys = [y for _, y in curve]
    assert ys == sorted(ys)
    assert curve[0][0] == pytest.approx(0.1)
    assert curve[-1][0] == pytest.approx(0.9)


def test_platt_pulls_overconfident_to_half():
    samples = [(0.8, 1), (0.8, 0)] * 30
    a, b = _fit_platt(samples)
    q = _sigmoid(a * math.log(0.8 / 0.2) + b)
    assert q == pytest.approx(0.5, abs=0.05)


def test_synthetic_overconfidence_improves_with_platt():
    rows = [((0.6, 0.25, 0.15), 0 if i % 10 < 5 else (1 if i % 10 < 8 else 2))
            for i in range(200)]
    model = _fit(rows)
    raw = _metrics([(_apply(model, p, 'raw'), y) for p, y in rows])
    platt = _metrics([(_apply(model, p, 'platt'), y) for p, y in rows])
    assert platt['logloss'] < raw['logloss']
    assert abs(sum(_apply(model, (0.6, 0.25, 0.15), 'isotonic')) - 1.0) < 1e-9


def test_walk_forward_expanding_window():
    rows = []
    for d in range(4):
        for i in range(10):
            rows.append({'date': f'2026-01-0{d + 1}', 'key': f'k{d}{i}',
                         'probs': (0.5, 0.3, 0.2), 'y': i % 3,
                         'stars': 3.0})
    oos, fitted, meta = _walk_forward(rows, min_train=20)
    assert fitted == ['2026-01-03', '2026-01-04']
    assert len(oos['raw']) == 20
    assert meta['dates_train_only'] == 2


def test_verdict_requires_sample_and_gain():
    small = {'raw': {'n': 10, 'logloss': 1.0, 'brier': 0.5},
             'platt': {'n': 10, 'logloss': 0.5, 'brier': 0.4},
             'isotonic': {'n': 10, 'logloss': 0.6, 'brier': 0.4}}
    assert '样本不足' in _verdict(small, 50)

    ok = {'raw': {'n': 60, 'logloss': 1.0, 'brier': 0.5},
          'platt': {'n': 60, 'logloss': 0.98, 'brier': 0.49},
          'isotonic': {'n': 60, 'logloss': 1.01, 'brier': 0.51}}
    assert '候选 platt' in _verdict(ok, 50)

    flat = {'raw': {'n': 60, 'logloss': 1.0, 'brier': 0.5},
            'platt': {'n': 60, 'logloss': 1.002, 'brier': 0.5},
            'isotonic': {'n': 60, 'logloss': 1.003, 'brier': 0.5}}
    assert '无显著改进' in _verdict(flat, 50)

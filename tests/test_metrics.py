"""端到端指标纯函数测试 (无 IO)。"""
from __future__ import annotations

import pytest

from verification.metrics import (
    class_reliability,
    ece_bootstrap_ci,
    ece_top,
    multiclass_metrics,
    paired_bootstrap,
    per_sample_losses,
)


def test_perfect_and_uniform_scores():
    items = [([1.0, 0.0, 0.0], 0), ([0.0, 1.0, 0.0], 1)]
    m = multiclass_metrics(items)
    assert m['n'] == 2
    assert m['brier'] == 0.0 and m['rps'] == 0.0 and m['nll'] == 0.0
    assert m['hit'] == 1.0 and m['conf'] == 1.0

    uni = multiclass_metrics([([1 / 3] * 3, 1)] * 3)
    assert uni['brier'] == pytest.approx(2 / 3)
    assert uni['hit'] == 0.0 and uni['conf'] == pytest.approx(1 / 3)
    assert uni['rps'] == pytest.approx(1 / 9)


def test_rps_orders_confidence():
    good = multiclass_metrics([([0.7, 0.2, 0.1], 0)])
    bad = multiclass_metrics([([0.4, 0.35, 0.25], 0)])
    assert good['rps'] < bad['rps']
    assert good['nll'] < bad['nll']


def test_ece_bins_and_overconfidence():
    # 10 场置信 0.9 只对 5 场 → gap +0.4, ECE=0.4
    items = [([0.9, 0.05, 0.05], 0)] * 5 + [([0.9, 0.05, 0.05], 1)] * 5
    e = ece_top(items, bins=10)
    assert e['n'] == 10
    assert e['ece'] == pytest.approx(0.4)
    bin9 = [b for b in e['bins'] if b['lo'] == 0.9][0]
    assert bin9['n'] == 10 and bin9['gap'] == pytest.approx(0.4)


def test_ece_empty_and_invalid():
    assert ece_top([])['ece'] is None
    assert multiclass_metrics([([1.0, -0.1, 0.1], 0)])['n'] == 0


def test_class_reliability_draw_gap():
    items = [([0.5, 0.3, 0.2], 0), ([0.4, 0.2, 0.4], 2)]
    rel = class_reliability(items)
    assert rel[1]['pred'] == 0.25 and rel[1]['actual'] == 0.0
    assert rel[1]['gap'] == 0.25


def test_paired_bootstrap_zero_variance_refuses():
    mean, lo, hi = paired_bootstrap([0.02, 0.02, 0.02])
    assert mean == pytest.approx(0.02) and lo is None and hi is None
    mean, lo, hi = paired_bootstrap([0.01, 0.02, 0.03])
    assert lo is not None and hi is not None and lo <= mean <= hi


def test_ece_bin_ci_and_bootstrap():
    items = [([0.9, 0.05, 0.05], 0)] * 6 + [([0.9, 0.05, 0.05], 1)] * 4
    e = ece_top(items, bins=10)
    bin9 = [b for b in e['bins'] if b['lo'] == 0.9][0]
    lo, hi = bin9['acc_ci']
    assert lo < bin9['acc'] < hi and lo >= 0 and hi <= 1
    ci = ece_bootstrap_ci(items, reps=200)
    assert ci['n'] == 10 and ci['ece'] == pytest.approx(0.3)
    assert ci['lo'] is not None and ci['lo'] <= ci['ece'] <= ci['hi']
    assert ece_bootstrap_ci([])['ece'] is None


def test_per_sample_losses_sign():
    d = per_sample_losses([0.6, 0.3, 0.1], [0.5, 0.2, 0.3], 0)
    assert d[0] > 0 and d[1] > 0 and d[2] > 0  # B 更差: 实际类概率更低
    assert per_sample_losses([0.5], [0.5], 0) is None

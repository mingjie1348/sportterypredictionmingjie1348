"""HHAD 对称收缩影子脚本的纯函数回归 (不触网/不写库)。"""
import pytest

from scripts.shadow_hhad_shrink import (
    DELTAS, evaluate, pick, shrink, verdict,
)


def test_shrink_sums_to_one_and_moves_toward_uniform():
    p = shrink([0.7, 0.2, 0.1], 0.05)
    assert sum(p) == pytest.approx(1.0)
    assert p[0] < 0.7 and p[2] > 0.1
    assert p[0] - p[1] < 0.5


def test_uniform_shrink_preserves_direction():
    probs = [0.45, 0.30, 0.25]
    base = pick(probs)
    for d in DELTAS:
        assert pick(shrink(probs, d)) == base


def test_shrink_rejects_bad_delta():
    with pytest.raises(ValueError):
        shrink([0.5, 0.3, 0.2], 1.5)


def _rows(n=3, actual='让胜'):
    return [{'label': str(i), 'actual': actual, 'prod_hit': True,
             'prod_probs': [0.5, 0.3, 0.2], 'nopull': [0.45, 0.30, 0.25]}
            for i in range(n)]


def test_evaluate_counts_pairs_and_scores():
    rep = evaluate(_rows(), 0.02)
    assert rep['n'] == 3
    assert rep['cand_hits'] == 3 and rep['prod_hits'] == 3
    assert rep['brier'] is not None and rep['rps'] is not None


def test_verdict_gates_on_min_n():
    reps = [evaluate(_rows(), d) for d in DELTAS]
    assert '样本不足' in verdict(reps, min_n=50)
    assert '维持现状' in verdict(reps, min_n=2)

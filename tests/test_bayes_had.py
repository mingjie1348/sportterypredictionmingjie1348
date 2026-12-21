"""贝叶斯层级 HAD 影子核心测试 (纯函数, 无 IO)。"""
from __future__ import annotations

import math
import random
from datetime import date, timedelta

import pytest

from engine import bayes_had as bh


def _poisson(rng, lam):
    # Knuth: 小 λ 足够, 大 λ 用正态近似
    if lam > 30:
        return max(0, int(round(rng.gauss(lam, math.sqrt(lam)))))
    l = math.exp(-lam)
    k, p = 0, 1.0
    while True:
        p *= rng.random()
        if p <= l:
            return k
        k += 1


def _synth(n=1600, seed=7):
    rng = random.Random(seed)
    teams = ['A', 'B', 'C', 'D']
    atk = {'A': 1.55, 'B': 1.10, 'C': 0.65, 'D': 1.00}
    dfn = {'A': 0.80, 'B': 1.00, 'C': 1.35, 'D': 1.00}
    rows = []
    d0 = date(2024, 1, 1)
    for i in range(n):
        h, a = rng.sample(teams, 2)
        lh = 1.40 * atk[h] * dfn[a]
        la = 1.05 * atk[a] * dfn[h]
        rows.append({
            'date': (d0 + timedelta(days=i % 360)).isoformat(),
            'league': 'L', 'home': h, 'away': a,
            'home_score': _poisson(rng, lh), 'away_score': _poisson(rng, la),
        })
    return rows, atk, dfn


def test_hierarchical_recovers_attack_defense_order():
    rows, _, _ = _synth()
    m = bh.fit_hierarchical(rows, '2025-01-01', window_days=730,
                            half_life_days=365, iterations=6)
    assert m['n_train'] > 1000
    assert m['attack']['A'] > m['attack']['C']
    assert m['defense']['C'] > m['defense']['A']
    lh, la = bh.predict_lambdas(m, 'L', 'A', 'C')
    assert 0.1 < lh < 5.0 and 0.1 < la < 5.0
    p = bh.matrix_to_had(bh.score_matrix(lh, la, m['rho']))
    assert sum(p) == pytest.approx(1.0)
    assert p[0] > p[2]  # 强攻 A 主场对弱防 C


def test_empty_fit_falls_back_without_crash():
    m = bh.fit_hierarchical([], '2025-01-01')
    assert m['n_train'] == 0
    lh, la = bh.predict_lambdas(m, '未知', 'X', 'Y')
    assert lh > 0 and la > 0
    p = bh.matrix_to_had(bh.score_matrix(lh, la))
    assert sum(p) == pytest.approx(1.0)


def test_market_lambdas_match_1x2_direction():
    got = bh.implied_market_lambdas(1.50, 4.00, 6.50)
    assert got is not None
    lh, la, p = got
    assert lh > la
    assert p[0] > p[1] > p[2]
    fit = bh._had_from_lams(lh, la)
    assert max(abs(fit[i] - p[i]) for i in range(3)) < 0.03


def test_market_lambdas_reject_bad_odds():
    assert bh.implied_market_lambdas(0.9, 3.0, 4.0) is None
    assert bh.implied_market_lambdas(None, 3.0, 4.0) is None


def test_blend_endpoints_and_midpoint():
    assert bh.blend_lambdas(1.2, 0.8, 2.0, 1.5, 0.0) == pytest.approx((1.2, 0.8))
    assert bh.blend_lambdas(1.2, 0.8, 2.0, 1.5, 1.0) == pytest.approx((2.0, 1.5))
    lh, la = bh.blend_lambdas(1.0, 1.0, 4.0, 1.0, 0.5)
    assert lh == pytest.approx(2.0) and la == pytest.approx(1.0)


def test_precision_kappa_weights_lower_variance_source():
    res = [(3.0, 2.0, 2.0)] * 4  # 市场残差 0, 模型残差 1 → 完全信市场
    assert bh.precision_kappa(res) == pytest.approx(0.0)
    assert bh.precision_kappa([(2.0, 2.0, 2.0)]) == 0.5


def test_negative_rho_lifts_low_score_draws():
    p_neg = bh.matrix_to_had(bh.score_matrix(1.4, 1.1, -0.10))
    p_pos = bh.matrix_to_had(bh.score_matrix(1.4, 1.1, 0.10))
    assert p_neg[1] > p_pos[1]

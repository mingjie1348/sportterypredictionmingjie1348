"""walk-forward 贝叶斯 A/B 脚本的端到端冒烟测试 (合成数据, 不读库)。"""
from __future__ import annotations

import importlib.util
import math
import random
from datetime import date, timedelta
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'shadow_bayes_had.py'


def _load():
    spec = importlib.util.spec_from_file_location('shadow_bayes_had', SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _poisson(rng, lam):
    l = math.exp(-lam)
    k, p = 0, 1.0
    while True:
        p *= rng.random()
        if p <= l:
            return k
        k += 1


def _synth(n=320, seed=11):
    rng = random.Random(seed)
    teams = ['A', 'B', 'C', 'D']
    atk = {'A': 1.5, 'B': 1.1, 'C': 0.7, 'D': 1.0}
    dfn = {'A': 0.8, 'B': 1.0, 'C': 1.3, 'D': 1.0}
    d0 = date(2024, 1, 1)
    rows = []
    for i in range(n):
        h, a = rng.sample(teams, 2)
        yh = _poisson(rng, 1.4 * atk[h] * dfn[a])
        ya = _poisson(rng, 1.05 * atk[a] * dfn[h])
        # 固定几档赔率, 让市场反解缓存命中
        oh = 1.8 + (i % 5) * 0.1
        od, oa = 3.4, 3.6 - (i % 5) * 0.1
        rows.append({
            'date': (d0 + timedelta(days=i)).isoformat(),
            'league': 'L', 'home': h, 'away': a,
            'yh': yh, 'ya': ya, 'home_score': yh, 'away_score': ya,
            'y': 0 if yh > ya else (1 if yh == ya else 2),
            'h': oh, 'd': od, 'a': oa,
        })
    return rows


def test_walk_forward_and_summary_contract():
    m = _load()
    matches = _synth()
    records, blocks = m.run_walk_forward(
        matches, '2024-06-01', step_days=60, window_days=365,
        half_life=180, prior_strength=12, min_train=80, rho_sample=80)
    assert records and blocks
    assert len(records) == sum(b['n'] for b in blocks)
    for r in records[:5]:
        for name in m.MODELS:
            assert sum(r['p'][name]) == pytest.approx(1.0, abs=1e-6)
        assert r['lam_market'] > 0 and r['lam_model'] > 0
    rep = m.summarize(records, min_n=10, reps=50)
    assert rep['n'] == len(records)
    assert rep['verdict']['status'] in {'post_better', 'market_better',
                                        'no_diff', 'insufficient', 'mixed',
                                        'no_variance'}
    assert set(rep['kappa_sweep']) and rep['by_year']
    for m_ in m.MODELS:
        assert rep['models'][m_]['n'] == len(records)


def test_summary_empty_and_insufficient():
    m = _load()
    rep = m.summarize([], min_n=10, reps=20)
    assert rep['n'] == 0
    assert rep['verdict']['status'] == 'no_data'
    assert m._verdict(5, {'market': {'ece': 0.1}, 'post': {'ece': 0.1}},
                      {}, 0.01, -0.01, 0.02, 10)['status'] == 'insufficient'

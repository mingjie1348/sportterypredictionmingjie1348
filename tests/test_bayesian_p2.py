# -*- coding: utf-8 -*-
"""贝叶斯 P2 优化回归测试: GP 降本 / _beta_ppf 提速 / bayes_had 闭式 rho /
shadow 去重复拟合 / bayesian_health 健康度脚本。"""
from __future__ import annotations

import importlib.util
import json
import math
import sqlite3
import sys
from pathlib import Path

import pytest


def _load_script(name):
    path = Path(__file__).resolve().parents[1] / 'scripts' / f'{name}.py'
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------- B-P2-1 GP
def test_optimizer_generates_candidates_once_per_suggestion():
    from calibrate.bayesian import BayesianOptimizer, SearchDimension

    dims = (SearchDimension('x', 0.0, 1.0), SearchDimension('y', 0.0, 1.0))
    opt = BayesianOptimizer(dims, seed=5, n_initial=3, n_candidates=32)
    calls = []
    orig = opt._candidate_units

    def counting(observed):
        calls.append(len(observed))
        return orig(observed)

    opt._candidate_units = counting
    # 常数目标 → acquisition == 0 (<=1e-15 分支) 每次建议都应触发
    res = opt.optimize(lambda p: 1.0, 8)
    assert len(res.trials) == 8
    assert len(calls) == 8 - 3  # 每次 _suggest 只生成一次候选 (旧实现是 2 次)


def test_optimizer_predict_matches_direct_solve_when_inv_lower_absent():
    from calibrate.bayesian import _fit_gp, _predict_gp

    points = [[0.1, 0.2], [0.4, 0.7], [0.8, 0.3], [0.55, 0.5]]
    values = [0.9, 0.4, 0.6, 0.2]
    model = _fit_gp(points, values)
    assert 'inv_lower' in model
    q = [0.3, 0.6]
    m1, s1 = _predict_gp(model, points, q)
    legacy = {k: v for k, v in model.items() if k != 'inv_lower'}
    m2, s2 = _predict_gp(legacy, points, q)
    assert m1 == pytest.approx(m2, rel=1e-12, abs=1e-12)
    assert s1 == pytest.approx(s2, rel=1e-12, abs=1e-12)


# ---------------------------------------------------------------- B-P2-2 beta ppf
def test_beta_ppf_matches_cdf_inverse_and_boundaries():
    from verification.stats import _beta_ppf, beta_cdf

    cases = [(0.025, 6.0, 6.0), (0.975, 6.0, 6.0), (0.025, 21.0, 30.0),
             (0.975, 21.0, 30.0), (0.5, 100.0, 50.0), (0.025, 200.0, 5.0),
             (0.995, 0.8, 2.5)]
    for q, a, b in cases:
        x = _beta_ppf(q, a, b)
        assert 0.0 <= x <= 1.0
        assert beta_cdf(x, a, b) == pytest.approx(q, abs=2e-6)
    assert _beta_ppf(0.0, 2.0, 2.0) == 0.0
    assert _beta_ppf(1.0, 2.0, 2.0) == 1.0
    assert _beta_ppf(0.5, 0.0, 2.0) == 0.5
    # 对称 Beta(a,a) 的中位数 = 0.5
    assert _beta_ppf(0.5, 7.0, 7.0) == pytest.approx(0.5, abs=1e-10)
    # 单调性
    lo = _beta_ppf(0.1, 12.0, 7.0)
    mid = _beta_ppf(0.5, 12.0, 7.0)
    hi = _beta_ppf(0.9, 12.0, 7.0)
    assert lo < mid < hi


def test_beta_ppf_known_beta66_quantile():
    from verification.stats import _beta_ppf

    assert _beta_ppf(0.025, 6.0, 6.0) == pytest.approx(0.2338, abs=5e-4)
    assert _beta_ppf(0.975, 6.0, 6.0) == pytest.approx(0.7662, abs=5e-4)


# ---------------------------------------------------------------- B-P2-3 bayes_had
def test_bayes_had_marks_deprecated_in_docstring():
    from engine import bayes_had

    assert 'DEPRECATED' in (bayes_had.__doc__ or '')
    assert '2026-11-22' in (bayes_had.__doc__ or '')


def _synth_rows(n=300, seed=3):
    import random
    from datetime import date, timedelta
    rng = random.Random(seed)
    teams = ['A', 'B', 'C', 'D']
    d0 = date(2024, 1, 1)
    rows = []
    for i in range(n):
        h, a = rng.sample(teams, 2)
        lh, la = 1.4 * (1.1 if h == 'A' else 0.9), 1.05 * (1.1 if a == 'A' else 0.9)
        yh = sum(1 for _ in range(8) if rng.random() < lh / 8)
        ya = sum(1 for _ in range(8) if rng.random() < la / 8)
        rows.append({'date': (d0 + timedelta(days=i % 200)).isoformat(),
                     'league': 'L', 'home': h, 'away': a,
                     'home_score': yh, 'away_score': ya})
    return rows


def test_fit_rho_closed_form_matches_matrix_reference():
    from engine import bayes_had as bh

    rows = _synth_rows()
    model = bh.fit_hierarchical(rows, '2025-01-01', half_life_days=180,
                                iterations=3, rho_sample=100)
    flat = []
    for m in rows:
        d = bh._ord(m['date'])
        cut = bh._ord('2025-01-01')
        if d < cut:
            flat.append(('L', m['home'], m['away'], m['home_score'],
                         m['away_score'], 0.5 ** ((cut - d) / 180.0), d))

    def reference_rho(sample):
        recent = sorted(flat, key=lambda r: r[6], reverse=True)[:sample]
        lam = []
        for lg, h, a, yh, ya, w, _d in recent:
            lh, la = bh.predict_lambdas(model, lg, h, a)
            lam.append((lh, la, yh, ya, w))
        best_rho, best_ll = 0.0, -1e18
        for rho in [i * 0.03 for i in range(-4, 5)]:
            ll = 0.0
            for lh, la, yh, ya, w in lam:
                mat = bh.score_matrix(lh, la, rho,
                                      max_goals=max(bh.MAX_GOALS, yh, ya))
                p = mat[yh][ya]
                if p > 0:
                    ll += w * math.log(p)
            if ll > best_ll:
                best_rho, best_ll = rho, ll
        return best_rho

    for sample in (100, 40):
        assert bh.fit_rho(flat, model, sample=sample) == reference_rho(sample)
    # fit_hierarchical 内部 rho 与显式 fit_rho(sample=rho_sample) 一致
    assert model['rho'] == bh.fit_rho(flat, model, sample=100)
    assert bh.fit_rho([], model) == 0.0


def test_shadow_walk_forward_fits_rho_only_once_per_block():
    from engine import bayes_had as bh

    mod = _load_script('shadow_bayes_had')
    rows = _synth_rows(n=160, seed=9)
    matches = []
    for i, r in enumerate(rows):
        yh, ya = r['home_score'], r['away_score']
        matches.append({
            'date': r['date'], 'league': 'L',
            'home': r['home'], 'away': r['away'],
            'yh': yh, 'ya': ya, 'home_score': yh, 'away_score': ya,
            'y': 0 if yh > ya else (1 if yh == ya else 2),
            'h': 2.0, 'd': 3.4, 'a': 3.5,
        })
    matches.sort(key=lambda m: m['date'])
    calls = []
    orig = bh.fit_rho

    def counting(*args, **kwargs):
        calls.append(kwargs.get('sample'))
        return orig(*args, **kwargs)

    mod.bh.fit_rho = counting
    try:
        records, blocks = mod.run_walk_forward(
            matches, '2024-05-01', step_days=60, window_days=120,
            half_life=180, prior_strength=12, min_train=40, rho_sample=30)
    finally:
        mod.bh.fit_rho = orig
    assert blocks
    # 每个拟合块只经 fit_hierarchical 调一次 fit_rho, 且 sample 透传 rho_sample
    assert calls and all(s == 30 for s in calls)
    assert len(calls) == len(blocks)


# ---------------------------------------------------------------- B-P2-4 health
def _make_health_env(tmp_path):
    pred_dir = tmp_path / 'preds'
    pred_dir.mkdir()
    recs = {
        '周一001': {
            'prob_state': {
                'had': {
                    'sources': {'market': [0.5, 0.3, 0.2],
                                'power': [0.52, 0.28, 0.2],
                                'poisson': [0.48, 0.32, 0.2],
                                'elo': [0.5, 0.3, 0.2]},
                    'final': [0.5, 0.3, 0.2],
                    'posterior_ci': {'ci_95': [[0.45, 0.55], [0.25, 0.35],
                                               [0.15, 0.25]], 'n_eff': 120.0},
                },
                'hhad': {'matrix_sources': {'shin': [0.4, 0.3, 0.3],
                                            'line_prior': [0.35, 0.3, 0.35]}},
            },
        },
    }
    (pred_dir / 'pred_20261231_周四.json').write_text(
        json.dumps({'results': recs}, ensure_ascii=False), encoding='utf-8')
    db = tmp_path / 'regression.db'
    conn = sqlite3.connect(db)
    conn.execute(
        'CREATE TABLE verify_history(id INTEGER PRIMARY KEY, verify_date TEXT, '
        'league TEXT, pred_had_dir TEXT, had_hit INTEGER, pred_had_conf TEXT, '
        'pred_had_odds REAL)')
    rows = [('2026-12-29', '英超', '胜', 1, '★★★★', 1.8),
            ('2026-12-29', '英超', '胜', 0, '★★★½', 2.0),
            ('2026-12-29', '西甲', '负', 1, '★★★', 2.4),
            ('2026-12-29', '西甲', '负', 1, '★★★★', 2.2)]
    conn.executemany(
        'INSERT INTO verify_history(verify_date, league, pred_had_dir, had_hit, '
        'pred_had_conf, pred_had_odds) VALUES(?,?,?,?,?,?)', rows)
    conn.commit()
    conn.close()
    return pred_dir, db


def test_bayesian_health_sections_on_synthetic_inputs(tmp_path):
    health = _load_script('bayesian_health')
    from engine.bayesian_config import load_bayesian_params
    from engine.feedback_rules import get_feedback_rules

    pred_dir, db = _make_health_env(tmp_path)
    params = load_bayesian_params()
    rules = get_feedback_rules()

    pc = health.posterior_ci_section(str(pred_dir), params)
    assert pc['records'] == 1 and pc['with_ci'] == 1
    assert pc['vector_coverage']['rate'] == 1.0
    assert pc['recomputed_current_params']['rate'] == 1.0
    assert sum(b['n'] for b in pc['by_n_eff']) == 1

    fb = health.feedback_section(str(db), rules)
    assert fb['overall']['n'] == 4 and fb['overall']['hits'] == 3
    assert fb['high_conf']['n'] == 2
    assert {x['direction'] for x in fb['directions']} == {'胜', '负'}
    assert fb['leagues'] and fb['leagues'][0]['threshold'] == rules['prob_below_global']

    hp = health.hhad_prior_section(str(pred_dir), str(tmp_path / 'missing.db'),
                                   params)
    assert hp['persisted']['with_matrix_sources'] == 1
    assert hp['persisted']['with_line_prior'] == 1
    assert hp['estimated']['available'] is False

    # 用当前 bayesian_hit_rate 生成一致的 bayes 字段
    from verification.stats import bayesian_hit_rate
    b = bayesian_hit_rate(3, 4)
    skill = {'generated_at': '2026-12-31 10:00:00', 'verify_date': '2026-12-29',
             'n_verified': 4, 'bayes': b}
    (pred_dir / 'skill_state.json').write_text(
        json.dumps(skill, ensure_ascii=False), encoding='utf-8')
    sk = health.skill_state_section(str(pred_dir), str(db), rules)
    assert sk['exists'] and sk['recomputed']['n'] == 4
    assert sk['consistent'] is True
    # 篡改后应报差异
    skill['bayes'] = dict(b, posterior_mean=0.5)
    (pred_dir / 'skill_state.json').write_text(
        json.dumps(skill, ensure_ascii=False), encoding='utf-8')
    sk2 = health.skill_state_section(str(pred_dir), str(db), rules)
    assert sk2['consistent'] is False and 'posterior_mean' in sk2['diffs']


def test_bayesian_health_cli_json_output(tmp_path, capsys):
    health = _load_script('bayesian_health')
    pred_dir, db = _make_health_env(tmp_path)
    rc = health.main(['--pred-dir', str(pred_dir), '--reg-db', str(db),
                      '--hist-db', str(tmp_path / 'none.db'), '--json'])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out['schema'] == 'bayesian_health.v1'
    assert set(out) >= {'posterior_ci', 'feedback', 'hhad_prior', 'skill_state'}

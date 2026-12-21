"""规则增益门控与离线消融测试 (纯函数/合成快照)。"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

from engine.rule_gates import decide, evaluate_gate, is_enabled

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'rule_ablation.py'


def _load():
    spec = importlib.util.spec_from_file_location('rule_ablation', SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _entry(n=2000, gain=0.01, lo=0.002, hi=0.018, fold_pos=3, fold_n=3):
    return {'n': n, 'gain': gain, 'ci_low': lo, 'ci_high': hi,
            'folds_positive': fold_pos, 'folds_n': fold_n}


def test_gate_requires_sample_ci_and_positive_gain():
    ok, why = evaluate_gate(None)
    assert not ok and '无离线消融' in why
    ok, why = evaluate_gate(_entry(n=10))
    assert not ok and '样本' in why
    ok, why = evaluate_gate(_entry(gain=-0.002, lo=-0.01, hi=0.005))
    assert not ok and '增益' in why
    ok, why = evaluate_gate(_entry(gain=0.01, lo=-0.002, hi=0.02))
    assert not ok and '跨0' in why
    ok, why = evaluate_gate(_entry(gain=0.01, fold_pos=1, fold_n=3))
    assert not ok and '分年一致' in why
    ok, why = evaluate_gate(_entry())
    assert ok and why is None


def test_is_enabled_missing_keeps_default_but_existing_neg_disables():
    assert is_enabled({}, 'draw_calib', default=True) is True
    assert is_enabled({}, 'draw_calib', default=False) is False
    stats = {'draw_calib': _entry(gain=-0.01, lo=-0.02, hi=-0.001)}
    assert is_enabled(stats, 'draw_calib') is False
    stats = {'draw_calib': _entry()}
    assert is_enabled(stats, 'draw_calib') is True


def test_decide_covers_all_rules():
    out = decide({})
    assert 'draw_calib' in out and 'hhad_draw_coverage' in out
    assert all(v['enabled'] is False for v in out.values())


def _snap(date, key, d):
    return {'match_date': date, 'match_key': key, 'home': 'A', 'away': 'B',
            'star_inputs': json.dumps(d)}


def test_ablation_gain_sign_and_gates():
    m = _load()
    snaps = [
        _snap('2026-10-01', 'K1', {
            'had_draw_calib_in': [0.50, 0.30, 0.20],
            'had_draw_calib_out': [0.45, 0.40, 0.15],
            'had_model_pre_anchor': [0.62, 0.20, 0.18],
            'had_probs': [0.70, 0.15, 0.15],
            'had_lambda_pre_ttg': [1.4, 1.0],
            'had_lambda_post_ttg': [1.5, 1.1],
            'had_lambda_after_bias': [1.6, 1.2],
        }),
        _snap('2026-10-02', 'K2', {
            'had_draw_calib_in': [0.60, 0.25, 0.15],
            'had_draw_calib_out': [0.50, 0.38, 0.12],
            'had_model_pre_anchor': [0.55, 0.25, 0.20],
            'had_probs': [0.62, 0.20, 0.18],
            'had_lambda_pre_ttg': [1.6, 1.1],
            'had_lambda_post_ttg': [1.7, 1.2],
            'had_lambda_after_bias': [1.8, 1.3],
        }),
    ]
    results = {('2026-10-01', 'A', 'B'): {'idx': 1, 'total': 2},
               ('2026-10-02', 'A', 'B'): {'idx': 1, 'total': 3}}
    stats = m.ablate(snaps, results)
    assert set(stats) == {'draw_calib', 'market_anchor',
                          'ttg_bias', 'online_goal_bias'}
    assert stats['draw_calib']['gain'] > 0
    assert stats['market_anchor']['gain'] < 0
    gates = decide(stats, min_n=1)
    assert gates['draw_calib']['enabled'] is True
    assert gates['market_anchor']['enabled'] is False


def test_forward_threshold_is_200():
    low = decide({'draw_calib': _entry(n=150)})
    assert low['draw_calib']['enabled'] is False
    assert '门槛200' in low['draw_calib']['reason']
    ok = decide({'draw_calib': _entry(n=250)})
    assert ok['draw_calib']['enabled'] is True


def test_hhad_ablation_gain_and_handicap_guard():
    m = _load()
    hits = {
        ('HHAD', '2026-11-19', 'K1'): {'p': [0.6, 0.2, 0.2], 'y': 0, 'hcp': -1, 'hit': 1},
        ('HHAD_NOPULL', '2026-11-19', 'K1'): {'p': [0.4, 0.3, 0.3], 'y': 0, 'hcp': -1, 'hit': 0},
        ('HHAD_ARGMAX', '2026-11-19', 'K1'): {'p': [0.7, 0.15, 0.15], 'y': 0, 'hcp': -1,
                                             'hit': 0},
        ('HHAD', '2026-11-20', 'K2'): {'p': [0.5, 0.2, 0.3], 'y': 2, 'hcp': -1, 'hit': 1},
        ('HHAD_NOPULL', '2026-11-20', 'K2'): {'p': [0.5, 0.2, 0.3], 'y': 2, 'hcp': 1, 'hit': 1},
    }
    stats = m.ablate_hhad(hits)
    assert stats['hhad_reliability_pull']['n'] == 1
    assert stats['hhad_reliability_pull']['gain'] > 0
    assert stats['hhad_draw_coverage']['gain'] == 1.0
    assert 'hhad_step11_deflate' not in stats


def test_ablation_matches_by_match_key_too():
    m = _load()
    snaps = [_snap('2026-10-03', 'K3', {
        'had_model_pre_anchor': [0.62, 0.20, 0.18],
        'had_probs': [0.70, 0.15, 0.15],
    })]
    results = {('2026-10-03', 'K3'): {'idx': 1, 'total': 2}}
    stats = m.ablate(snaps, results)
    assert stats['market_anchor']['n'] == 1

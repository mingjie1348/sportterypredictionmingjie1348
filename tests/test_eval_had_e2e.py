"""生产 HAD 端到端评估脚本的纯函数测试 (不读生产库)。"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'eval_had_e2e.py'


def _load():
    spec = importlib.util.spec_from_file_location('eval_had_e2e', SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _item(p, y, date='2026-11-01', stars=3.0, level='single',
          db_brier=None, db_nll=None):
    return {'date': date, 'key': 'X', 'p': p, 'y': y, 'stars': stars,
            'level': level, 'db_brier': db_brier, 'db_rps': None,
            'db_nll': db_nll}


def test_parse_probs_normalizes_and_rejects():
    m = _load()
    assert m._parse_probs('25%/31%/44%') == pytest.approx((0.25, 0.31, 0.44))
    assert m._parse_probs('2/3 缺项') is None
    assert m._parse_probs('0%/0%/0%') is None
    assert m._parse_probs('28%/33%/38%') == pytest.approx((28 / 99, 33 / 99, 38 / 99))
    assert m._parse_probs('50%/60%/90%') is None


def test_evaluate_gate_and_strata():
    m = _load()
    data = {'items': [
        _item((0.6, 0.25, 0.15), 0, stars=4.0, db_nll=0.5108),
        _item((0.3, 0.4, 0.3), 1, stars=3.0, db_nll=0.9163),
        _item((0.2, 0.3, 0.5), 2, stars=2.5, db_nll=0.6931),
    ], 'skipped': 1, 'rows': 4}
    rep = m.evaluate(data, min_n=2)
    assert rep['overall']['n'] == 3
    assert rep['overall']['brier'] == pytest.approx(0.388333, abs=1e-5)
    assert rep['overall']['hit'] == 1.0
    assert set(rep['by_stars']) == {'<3★', '3-4★', '>=4★'}
    assert rep['by_month']['2026-11']['n'] == 3
    assert rep['skipped'] == 1
    assert rep['gate']['n_ok'] is True and rep['gate']['ready'] is False
    assert rep['gate']['ece_ci'][0] is not None
    assert '95%CI' in rep['gate']['reason']
    assert '只记录' in rep['gate']['reason']


def test_db_drift_flags_binary_brier_batch():
    m = _load()
    items = [_item((0.6, 0.25, 0.15), 0, db_brier=0.16, db_nll=0.5108)]
    d = m._db_drift(items)
    assert d['brier_caliber_outliers'] == 1
    assert d['nll_abs_mean'] == pytest.approx(0.0, abs=1e-3)

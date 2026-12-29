"""实测陷阱统计注入与文案回归。"""
import json

import pytest

from engine.cross_market import (
    _deep_core, _hhad_trap_note, configure_trap_stats,
)
from scripts.rolling_trap_stats import _write_payload

STATS = {
    'min_n': 100,
    'deep': {'n': 815, 'cover': 0.2957},
    'let_win': {'n': 10543, 'hit': 0.4827},
    'let_lose': {'n': 5384, 'hit': 0.4911},
}


@pytest.fixture
def injected():
    configure_trap_stats(STATS)
    yield
    configure_trap_stats(None)


def test_measured_text(injected):
    assert _hhad_trap_note('HHAD让胜', -1.0) == (
        '让-1.0需净胜2+球,历史该侧命中率48.3%(n=10543),陷阱风险')
    assert _hhad_trap_note('HHAD让负', 1.0) == (
        '受让+1.0需净负2+球,历史该侧命中率49.1%(n=5384),陷阱风险')
    assert _hhad_trap_note('HHAD让胜', -2.0) == (
        '深盘(让-2.0)历史穿盘率29.6%(n=815),让球侧陷阱风险高')
    assert _deep_core(2.0) == '深盘(让+2.0)历史穿盘率29.6%(n=815)'


def test_small_sample_falls_back_to_qualitative(injected):
    configure_trap_stats({'min_n': 100, 'deep': {'n': 25, 'cover': 0.33},
                          'let_win': {'n': 10, 'hit': 0.2},
                          'let_lose': {'n': 5384, 'hit': 0.49}})
    note = _hhad_trap_note('HHAD让胜', -2.0)
    assert '待补' in note
    assert '33' not in note
    assert '待补测' in _hhad_trap_note('HHAD让胜', -1.0)


def test_no_config_no_hardcoded_numbers():
    configure_trap_stats(None)
    for opt, h in (('HHAD让胜', -2.0), ('HHAD让胜', -1.0), ('HHAD让负', 1.0)):
        note = _hhad_trap_note(opt, h)
        assert note and '待补' in note
        assert '36%' not in note and '18%' not in note


def test_write_payload(tmp_path):
    rows = [{'date': '2026-01-01', 'gl': -2.0, 'home': 3, 'away': 0, 'h': 3.0, 'a': 3.0}]
    path = tmp_path / 'trap_stats.json'
    payload = _write_payload(rows, 1, str(path))
    assert path.exists()
    saved = json.loads(path.read_text(encoding='utf-8'))
    assert saved['n'] == 1 and saved['deep']['cover'] == 1.0
    assert saved['let_win']['hit'] == pytest.approx(1.0)
    assert payload['range'] == ['2026-01-01', '2026-01-01']

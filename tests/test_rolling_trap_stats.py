"""滚动陷阱实测脚本的纯函数回归 (不触库)。"""
import pytest

from scripts.rolling_trap_stats import (
    _goal_line, _report, _wilson, deep_stats, side_stats,
)


def _row(gl, home, away, h=3.0, a=3.0, date='2026-01-01'):
    return {'date': date, 'gl': gl, 'home': home, 'away': away, 'h': h, 'a': a}


def test_goal_line_parse():
    assert _goal_line('+1') == 1.0
    assert _goal_line('-2') == -2.0
    assert _goal_line(0) == 0.0
    assert _goal_line(None) is None
    assert _goal_line('x') is None


def test_wilson_bounds():
    lo, hi = _wilson(5, 10)
    assert 0.0 <= lo < 0.5 < hi <= 1.0
    assert _wilson(0, 0) is None


def test_deep_cover_both_sides():
    rows = [
        _row(-2, 3, 0),   # 主让2, 净胜3 → 穿盘
        _row(-2, 2, 0),   # 净胜2 → 不穿
        _row(2, 0, 3),    # 客让2, 客净胜3 → 穿盘
        _row(2, 0, 2),    # 客净胜2 → 不穿
        _row(-1, 3, 0),   # 非深盘, 不计
    ]
    s = deep_stats(rows)
    assert s['n'] == 4
    assert s['cover'] == pytest.approx(0.5)


def test_side_hit_and_mean_odds():
    win = side_stats([_row(-1, 2, 0, h=3.0)], 'let_win')
    assert win['hit'] == 1.0
    assert win['odds'] == pytest.approx(3.0)
    assert 'ev' not in win

    lose = side_stats([_row(-1, 1, 0, h=3.0)], 'let_win')
    assert lose['hit'] == 0.0
    assert lose['odds'] == pytest.approx(3.0)

    away = side_stats([_row(1, 0, 2, a=4.0)], 'let_lose')
    assert away['hit'] == 1.0
    assert away['odds'] == pytest.approx(4.0)

    assert side_stats([], 'let_win')['n'] == 0


def test_report_gates_small_samples():
    rows = [_row(-2, 3, 0), _row(-1, 2, 0)]
    out = _report(rows, min_n=100)
    assert out['n'] == 2
    assert all('样本不足' in line for line in out['verdict'])

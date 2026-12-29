"""未开盘 HAD 不得驱动可见输出 (缺省锚只做展示降级)。"""
from __future__ import annotations

from engine.cross_market import compute_cross_market_value


def _cm(had_dict, had_probs):
    return compute_cross_market_value(
        had_probs, had_dict,
        [0.40, 0.30, 0.30], {'h': 2.10, 'd': 3.40, 'a': 3.20},
        handicap=-1, lam_h=1.6, lam_a=1.1,
        mode='prob', had_open=had_dict.get('had_open') is not False,
    )


def test_unopened_had_suppresses_draw_attention():
    out = _cm({'had_open': False, 'h': None, 'd': None, 'a': None},
              [0.30, 0.32, 0.38])
    assert out['draw_attention'] is None
    assert out['draw_window_hhad_priority'] is False


def test_opened_had_keeps_draw_attention():
    out = _cm({'had_open': True, 'h': 2.40, 'd': 3.10, 'a': 3.00},
              [0.30, 0.32, 0.38])
    assert out['draw_attention'] is not None
    assert out['draw_window_hhad_priority'] is True


def test_missing_hhad_draw_odds_is_no_signal_not_zero_probability():
    def hotspot(draw_odds):
        out = compute_cross_market_value(
            [0.40, 0.30, 0.30], {'h': 2.10, 'd': 3.40, 'a': 3.20},
            [0.10, 0.20, 0.70], {'h': 2.10, 'd': draw_odds, 'a': 3.20},
            handicap=-1, lam_h=1.6, lam_a=1.1, mode='prob', had_open=True,
        )
        return out['pass_risk']['let_draw_hotspot']

    assert hotspot(None) is False
    assert hotspot(2.0) is True

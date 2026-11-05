"""engine.scenario — 场景检测纯函数（无 IO）

从 v215_e2e.py 迁入，行为完全一致。
"""
from __future__ import annotations

import re


def detect_form_slump(form_str, n_recent=3):
    """检测近况进攻滑坡 — 近n场中L占比>=2/3时返回True
    返回: (is_slump: bool, slump_severity: float 0-1)
    """
    if not form_str or len(form_str) < n_recent:
        return False, 0.0
    recent = form_str[-n_recent:]
    l_count = recent.count('L')
    d_count = recent.count('D')
    if l_count >= 2:
        severity = l_count / n_recent
        return True, severity
    if d_count >= n_recent and l_count == 0:
        return True, 0.4
    return False, 0.0


def detect_defensive_away(away_form, away_stats):
    """检测客队防守回升 — 近4场全胜或3胜1平 + 场均失球<1.0
    返回: (is_defensive: bool, factor: float 0.8-1.0)
    """
    if not away_form or not away_stats:
        return False, 1.0
    recent = away_form[-4:] if len(away_form) >= 4 else away_form
    w_count = recent.count('W')
    d_count = recent.count('D')
    avg_ga = away_stats.get('avg_ga', 99) if isinstance(away_stats, dict) else 99

    if w_count >= 3 and avg_ga < 1.0:
        factor = 0.83 if w_count == 4 else 0.85
        return True, factor
    if w_count >= 4 and avg_ga < 1.2:
        return True, 0.85
    return False, 1.0


def detect_cross_market_trap(initial_summary):
    """检测跨盘口矛盾 — 大球升盘 + 平赔下降 = 诱大信号
    返回: (is_trap: bool, trap_factor: float 0.85-1.0)
    """
    if not initial_summary:
        return False, 1.0

    dx_init = initial_summary.get('dx_init')
    dx_now = initial_summary.get('dx_now')
    ouzhi_init = initial_summary.get('ouzhi_init', '')
    ouzhi_now = initial_summary.get('ouzhi_now', '')

    if not dx_init or not dx_now or not ouzhi_init or not ouzhi_now:
        return False, 1.0

    try:
        gl_init = abs(float(dx_init))
        gl_now = abs(float(dx_now))
    except (ValueError, TypeError):
        return False, 1.0

    ou_up = gl_now > gl_init + 0.01

    try:
        parts_init = ouzhi_init.split('/')
        parts_now = ouzhi_now.split('/')
        if len(parts_init) == 3 and len(parts_now) == 3:
            draw_init = float(parts_init[1])
            draw_now = float(parts_now[1])
        else:
            return False, 1.0
    except (ValueError, TypeError):
        return False, 1.0

    draw_down = draw_now < draw_init - 0.01

    if ou_up and draw_down:
        ou_delta = gl_now - gl_init
        draw_delta = draw_init - draw_now
        severity = min(1.0, (ou_delta / 0.5 + draw_delta / 0.3) / 2)
        factor = 1.0 - 0.15 * severity
        return True, round(factor, 3)

    return False, 1.0


def detect_zero_zero_mispricing(scores_probs, sporttery_crs):
    """检测0-0概率被低估 — 模型0-0概率 < 市场隐含概率的50%
    返回: (is_mispriced: bool, adjustment: float, model_00: float, market_00: float)
    """
    if not scores_probs or not sporttery_crs:
        return False, 0.0, 0.0, 0.0

    score_00 = scores_probs.get('0-0', 0)

    odds_00 = sporttery_crs.get('0-0')
    if not odds_00 or odds_00 <= 1:
        return False, 0.0, score_00, 0.0

    market_00 = 1.0 / odds_00

    if score_00 < market_00 * 0.5 and market_00 > 0.02:
        ratio = score_00 / market_00 if market_00 > 0 else 1
        adjustment = min(0.5, (0.5 - ratio) * 0.6)
        return True, round(adjustment, 3), round(score_00, 4), round(market_00, 4)

    return False, 0.0, score_00, market_00

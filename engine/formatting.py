"""engine.formatting — 星级与赔率的展示格式化、严格解析纯函数。"""
from __future__ import annotations

from math import isfinite


STAR_SCORE = {
    '½': 0.5,
    '★': 1.0, '★½': 1.5,
    '★★': 2.0, '★★½': 2.5,
    '★★★': 3.0, '★★★½': 3.5,
    '★★★★': 4.0, '★★★★½': 4.5,
    '★★★★★': 5.0,
}


def format_stars(score):
    """将 0.5-5.0 的分数取半星并格式化; 缺失或非法输入返回 None。"""
    if score is None:
        return None
    try:
        value = float(score)
    except (TypeError, ValueError, OverflowError):
        return None
    if not isfinite(value):
        return None
    value = max(0.5, min(5.0, round(value * 2) / 2))
    full = int(value)
    return '★' * full + ('½' if value > full else '')


def stars_to_score(stars_str):
    """严格解析标准半星文本; 缺失、占位符或非法字符串返回 None。"""
    if not isinstance(stars_str, str):
        return None
    return STAR_SCORE.get(stars_str)


def normalize_odds(value):
    """返回有效正赔率; 缺失、非法、非有限值或非正数均为 None。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        odds = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return odds if isfinite(odds) and odds > 0 else None


def format_odds_display(value):
    """格式化为 @赔率; 缺失或无效赔率明确显示“赔率缺失”。"""
    odds = normalize_odds(value)
    if odds is None:
        return '赔率缺失'
    raw = value.strip() if isinstance(value, str) else str(value)
    return f'@{raw}'

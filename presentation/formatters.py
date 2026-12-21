"""presentation.formatters — 展示格式化工具（纯函数，无 IO）。"""
from __future__ import annotations

from math import isfinite

from engine.formatting import format_stars as format_stars, stars_to_score


STAR_MARKETS = frozenset({'HAD', 'HHAD'})


def format_leg_confidence(market, conf=None, prob=None):
    """按玩法展示星级或概率; 无星级玩法不借用 conf 字段。"""
    if market in STAR_MARKETS:
        return format_stars(stars_to_score(conf)) or '星级缺失'
    if prob is None:
        return '无星级 · P=—'
    try:
        value = float(prob)
    except (TypeError, ValueError, OverflowError):
        return '无星级 · P=—'
    if not isfinite(value):
        return '无星级 · P=—'
    return f'无星级 · P={value:.1f}%'


def format_odds(h: float, d: float, a: float) -> str:
    """格式化 HAD 赔率为 h/d/a 字符串"""
    return f"{h:.2f}/{d:.2f}/{a:.2f}"


def format_pct(value: float) -> str:
    """格式化概率为百分比字符串"""
    return f"{value * 100:.1f}%"

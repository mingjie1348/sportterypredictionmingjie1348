"""presentation.formatters — 展示格式化工具

星级/赔率/概率的展示格式化（纯函数，无 IO）。
"""

STARS = ['★', '½']


def format_stars(score: float) -> str:
    """将 0-5 的浮点置信度转为星级字符串 (与 v215 报告口径一致)"""
    full = int(score)
    half = 1 if (score - full) >= 0.5 else 0
    return '★' * full + ('½' if half else '')


def format_odds(h: float, d: float, a: float) -> str:
    """格式化 HAD 赔率为 h/d/a 字符串"""
    return f"{h:.2f}/{d:.2f}/{a:.2f}"


def format_pct(value: float) -> str:
    """格式化概率为百分比字符串"""
    return f"{value * 100:.1f}%"

"""engine.formatting — 星级格式化纯函数（与 v215_e2e 原实现一致）

注意: 与 presentation/formatters.py 的 format_stars 不同 —
v215 版本含 round(score*2)/2 取半星和 [1.0, 5.0] 钳制。
"""
from __future__ import annotations


def format_stars(score):
    """将 1.0-5.0 的分数转为 5 星制字符串（含半星）"""
    score = round(score * 2) / 2
    score = max(1.0, min(5.0, score))
    full = int(score)
    half = 1 if (score - full) >= 0.5 else 0
    return '★' * full + ('½' if half else '')


def stars_to_score(stars_str):
    """将星级字符串转回分数"""
    if not stars_str:
        return 0.0
    full_count = stars_str.count('★')
    has_half = '½' in stars_str
    return full_count + (0.5 if has_half else 0.0)

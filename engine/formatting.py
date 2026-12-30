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


def format_wdl_pct(probs, *, expected=3):
    """三向概率格式化为整数百分制字符串, 最大余数法保证总和恒为 100%。

    三项独立四舍五入会产出 99%/101% 等舍入偏差; 先归一化再按小数余数
    降序补齐剩余整数百分点 (平局按原序稳定分配), 单项偏差 ≤1pp。
    非法、缺失或非有限输入返回 None (遵循 RULE-014 禁止 0 占位)。
    """
    if probs is None:
        return None
    try:
        vals = [float(x) for x in probs]
    except (TypeError, ValueError, OverflowError):
        return None
    if len(vals) != expected or any(not isfinite(v) or v < 0 for v in vals):
        return None
    total = sum(vals)
    if total <= 0:
        return None
    scaled = [v * 100.0 / total for v in vals]
    base = [int(v) for v in scaled]  # 非负输入下 int 即 floor
    order = sorted(range(expected), key=lambda i: (-(scaled[i] - base[i]), i))
    for i in order[:100 - sum(base)]:
        base[i] += 1
    return '/'.join(f'{v}%' for v in base)


def normalize_pct_triple(vals, *, expected=3, tol_pp=2.0):
    """统一百分制三元组校验与归一化; 非法返回 None。

    规则: 长度 == expected, 每项有限且在 [0, 100], 总和在 100±tol_pp 内。
    兼容历史产物的 98%–102% 舍入偏差, 保证下游计算基于概率和 1。
    遵循 RULE-014: 非法输入返回 None, 不用 0 占位。
    """
    if vals is None:
        return None
    try:
        nums = [float(x) for x in vals]
    except (TypeError, ValueError, OverflowError):
        return None
    if len(nums) != expected or any(not isfinite(v) or v < 0 or v > 100 for v in nums):
        return None
    total = sum(nums)
    if not isfinite(total) or abs(total - 100.0) > tol_pp:
        return None
    return [v / total for v in nums]


def parse_pct_triple(p_str, *, expected=3, tol_pp=2.0):
    """严格解析 '32%/29%/38%' → 归一化概率列表; 非法返回 None。

    全链路概率文本的统一入口, 消除各消费端「只校验前缀 / 静默补 0 /
    放行 NaN」等口径分歧。允许 0% 单值 (与 format_wdl_pct 输出互逆)。
    """
    if not p_str or not isinstance(p_str, str):
        return None
    parts = p_str.split('/')
    if len(parts) != expected:
        return None
    try:
        vals = [float(x.strip().rstrip('%')) for x in parts]
    except (TypeError, ValueError, OverflowError):
        return None
    return normalize_pct_triple(vals, expected=expected, tol_pp=tol_pp)


def parse_wdl_pct(p_str, *, expected=3):
    """解析 '32%/29%/38%' → 归一化概率列表; 非法返回 None。"""
    return parse_pct_triple(p_str, expected=expected)

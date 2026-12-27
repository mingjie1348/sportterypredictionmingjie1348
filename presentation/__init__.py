"""presentation — 纯数据展示格式化 (全数据模式)

仅保留无文件输出的格式化与结果构建兼容层; 不生成 PDF/HTML 报告。
"""
from .formatters import format_odds, format_pct, format_stars
from .result_builder import build_match_result

__all__ = [
    "format_stars", "format_odds", "format_pct",
    "build_match_result",
]

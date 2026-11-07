"""presentation — 表现层

集中管理 PDF/HTML 报告生成与展示格式化。
"""
from .formatters import format_odds, format_pct, format_stars
from .report_html import classify, generate_bet_guide, generate_verify_html
from .report_pdf import gen_pred_pdf_main, gen_verify_pdf_main
from .result_builder import build_match_result

__all__ = [
    "format_stars", "format_odds", "format_pct",
    "gen_pred_pdf_main", "gen_verify_pdf_main",
    "generate_verify_html", "generate_bet_guide", "classify",
    "build_match_result",
]

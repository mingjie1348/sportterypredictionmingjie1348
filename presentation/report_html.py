"""presentation.report_html — HTML 报告层接口

当前通过 re-export gen_*.py 建立接口，后续将逐步把 HTML 生成逻辑迁入。
"""
# 验证分析 HTML
from gen_verify_analysis_html import generate as generate_verify_html
# 投注指南 HTML
from gen_bet_guide_html import generate as generate_bet_guide
from engine.four_tier import classify

__all__ = ["generate_verify_html", "generate_bet_guide", "classify"]

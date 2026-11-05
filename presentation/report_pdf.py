"""presentation.report_pdf — PDF 报告层接口

当前通过 re-export gen_*.py 建立接口，后续将逐步把 PDF 生成逻辑迁入。
"""
# 预测 PDF 生成
from gen_pred_pdf import main as gen_pred_pdf_main
# 验证 PDF 生成
from gen_verify_pdf import main as gen_verify_pdf_main
# 通用报告 PDF (复用配色方案)
try:
    from gen_report_pdf import main as gen_report_pdf_main
except ImportError:
    gen_report_pdf_main = None

__all__ = ["gen_pred_pdf_main", "gen_verify_pdf_main", "gen_report_pdf_main"]

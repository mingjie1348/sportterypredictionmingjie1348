"""presentation.result_builder — 兼容入口

装配逻辑已迁至 engine.result_builder（engine 不得反向依赖 presentation）。
保留本模块仅为兼容既有 `from presentation.result_builder import ...` 调用。
"""
from engine.result_builder import build_match_result

__all__ = ["build_match_result"]

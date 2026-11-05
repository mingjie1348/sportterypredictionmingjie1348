"""engine.predict — 预测引擎层接口

当前通过 re-export v215_e2e.predict_match 建立接口，后续将逐步把
七步预测的纯计算逻辑（概率融合、Shin 校准、Poisson 比分矩阵、平局窗口、
SWOT 融合、置信度分级）迁入本模块，去除其中的 IO 依赖。

保证: from engine.predict import predict_match 与原 v215_e2e.predict_match 行为完全一致。
"""
from v215_e2e import predict_match

__all__ = ["predict_match"]

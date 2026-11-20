"""domain — 领域模型层

全系统唯一数据契约，预测/验证/校准共用。
"""
from .enums import (
    ConfidenceLevel,
    DataQuality,
    DataSourceName,
    Direction,
    Market,
)
from .models import Match, MatchResult, Odds, Prediction, ScoreProb
from .rules import (
    DATA_SOURCE_PRIORITY,
    MIN_SAMPLES,
    sorted_data_sources,
)

__all__ = [
    # enums
    "Market", "Direction", "DataSourceName", "DataQuality", "ConfidenceLevel",
    # models
    "Odds", "Match", "ScoreProb", "Prediction", "MatchResult",
    # rules
    "DATA_SOURCE_PRIORITY", "MIN_SAMPLES", "sorted_data_sources",
]

"""domain — 领域枚举、规则与历史参考契约层

生产预测主链实际契约为 engine.runtime_config.RuntimeConfig 与
engine.prob_state.ProbState；models.py 为不参与生产读写的参考契约。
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

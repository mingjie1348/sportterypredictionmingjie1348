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
    DATA_SOURCE_ORDER,
    DATA_SOURCE_PRIORITY,
    MIN_IMPROVEMENT_BRIER_GAIN,
    MIN_IMPROVEMENT_LOGLOSS_GAIN,
    MIN_IMPROVEMENT_RPS_GAIN,
    MIN_SAMPLES,
    sorted_data_sources,
)

__all__ = [
    # enums
    "Market", "Direction", "DataSourceName", "DataQuality", "ConfidenceLevel",
    # models
    "Odds", "Match", "ScoreProb", "Prediction", "MatchResult",
    # rules
    "DATA_SOURCE_PRIORITY", "DATA_SOURCE_ORDER", "MIN_SAMPLES",
    "MIN_IMPROVEMENT_BRIER_GAIN", "MIN_IMPROVEMENT_LOGLOSS_GAIN",
    "MIN_IMPROVEMENT_RPS_GAIN", "sorted_data_sources",
]

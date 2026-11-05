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
    FUND_ALLOCATION,
    MIN_SAMPLES,
    STRONG_DISAGREEMENT_THRESHOLD,
    assert_iron_rules,
    sorted_data_sources,
    validate_disagreement_threshold,
    validate_fund_allocation,
)

__all__ = [
    # enums
    "Market", "Direction", "DataSourceName", "DataQuality", "ConfidenceLevel",
    # models
    "Odds", "Match", "ScoreProb", "Prediction", "MatchResult",
    # rules
    "FUND_ALLOCATION", "STRONG_DISAGREEMENT_THRESHOLD",
    "DATA_SOURCE_PRIORITY", "MIN_SAMPLES",
    "validate_fund_allocation", "validate_disagreement_threshold",
    "assert_iron_rules", "sorted_data_sources",
]

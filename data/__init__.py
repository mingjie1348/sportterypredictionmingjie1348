"""data — 数据源层（插件化）

铁律优先级: sporttery > nowscore > 500.com > leisu
"""
from .base import DataSource, DataSourceOrchestrator
from .sporttery import (
    SportterySource,
    fetch_match_results,
    fetch_zqbfzb_results,
    parse_result,
)
from .fetch500 import Fetch500Source, fetch_500_results
from .nowscore import NowscoreSource
from .leisu import LeisuSource
from .cache import DiskCache, RateLimiter, with_retry
from .feedback import query_draw_bias, query_historical_feedback
from .history import compute_rest_days, compute_form_score, compute_h2h

__all__ = [
    "DataSource", "DataSourceOrchestrator",
    "SportterySource", "fetch_match_results", "fetch_zqbfzb_results", "parse_result",
    "Fetch500Source", "fetch_500_results",
    "NowscoreSource", "LeisuSource",
    "DiskCache", "RateLimiter", "with_retry",
    "query_draw_bias", "query_historical_feedback",
    "compute_rest_days", "compute_form_score", "compute_h2h",
]

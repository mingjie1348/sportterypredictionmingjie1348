"""prediction_v2.sample — V2 历史/实时样本公共契约。

统一 MarketSample 与 RealtimeSample 的重叠字段及快照时间命名
（snapshot_at，历史字段名 snapshot_time 由 MarketSample 只读别名兼容）。
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class BaseMarketSample:
    """历史样本与实时样本共同字段（特征顺序与 FEATURE_NAMES 一致）。"""
    match_key: str
    date: str
    league: str
    home: str
    away: str
    market: str
    odds: tuple[float, float, float]
    market_probs: tuple[float, float, float]
    goal_line: float | None
    features: tuple[float | None, ...]
    feature_asof: str | None
    snapshot_seq: int
    snapshot_at: str | None

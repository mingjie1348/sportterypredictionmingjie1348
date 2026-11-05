"""domain.models — 全系统唯一数据契约（dataclass）

铁律：
  - MatchResult.home_score 为 Optional[int]，None 表示未获取到真实比分，
    严禁默认 0-0（类型系统层面杜绝伪造）。
  - 所有 dataclass 默认不可变（frozen=True），避免预测流程中被意外篡改。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from .enums import DataSourceName, Direction, Market


@dataclass(frozen=True)
class Odds:
    """HAD 赔率 + 让球数（让球为负=主队让球，正=主队受让）"""
    h: float
    d: float
    a: float
    goal_line: float = 0.0

    def __post_init__(self):
        if self.h <= 0 or self.d <= 0 or self.a <= 0:
            raise ValueError(f"赔率必须 > 0: h={self.h}, d={self.d}, a={self.a}")


@dataclass(frozen=True)
class Match:
    """一场比赛的输入数据（预测引擎的输入契约）"""
    key: str                       # matchNumStr, 如 "周日001"
    home: str
    away: str
    league: str
    match_date: str
    odds: Odds
    source: DataSourceName = DataSourceName.SPORTTERY


@dataclass(frozen=True)
class ScoreProb:
    """比分概率矩阵（Dixon-Coles / 负二项分布输出）"""
    matrix: dict                  # {(h, a): prob}
    lambda_h: float
    lambda_a: float

    def top3(self) -> list[tuple[int, int, float]]:
        items = sorted(self.matrix.items(), key=lambda kv: kv[1], reverse=True)[:3]
        return [(h, a, p) for (h, a), p in items]


@dataclass(frozen=True)
class Prediction:
    """单场预测结果（预测引擎输出契约）"""
    match_key: str
    had: Direction                          # HAD 主推方向
    had_probs: dict                         # {Direction: float} 胜/平/负概率
    hhad: Direction                         # HHAD 主推方向
    hhad_probs: dict                        # {Direction: float}
    score_top3: list                        # [(h, a, prob), ...]
    total_goals_main: str                   # 如 "3球"
    half_full_main: str                     # 如 "胜胜"
    confidence: str                         # 星级字符串
    primary_bet: dict                       # 四档主推
    engine_version: str
    market: Market = Market.HAD


@dataclass(frozen=True)
class MatchResult:
    """单场赛果（验证流程输入契约）

    铁律：home_score/away_score 为 None 时 data_available=False，
    不参与验证、不入库、不参与命中率统计。
    """
    match_key: str
    home_score: Optional[int]        # None = 未获取（绝不默认 0）
    away_score: Optional[int]
    had: Optional[Direction]
    hhad: Optional[Direction]
    source: DataSourceName
    data_available: bool = False     # False = 跳过验证/入库

    def __post_init__(self):
        # 铁律：有比分才 data_available=True；无比分强制 False
        if self.home_score is None or self.away_score is None:
            object.__setattr__(self, "data_available", False)
            object.__setattr__(self, "had", None)
            object.__setattr__(self, "hhad", None)
        elif self.data_available:
            # 有比分时从比分反推 HAD（若未提供）
            if self.had is None:
                h, a = self.home_score, self.away_score
                had = Direction.WIN if h > a else (Direction.DRAW if h == a else Direction.LOSS)
                object.__setattr__(self, "had", had)

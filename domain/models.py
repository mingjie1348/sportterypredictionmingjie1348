"""domain.models — 领域参考契约（历史 dataclass 定义，非生产主链入口）

边界声明（P0 契约明确化）：
  - 生产预测主链的实际契约由 engine.runtime_config.RuntimeConfig、
    engine.prob_state.ProbState 与 pred_*.json 动态 dict 承载；
    本模块不参与生产读写，仅作为不可变领域值模型的历史参考与类型基准。
  - Prediction 已按现行 pred_*.json 产物对齐（含 prob_state/swot/shadow/
    data_quality/stars_caliber/evidence 等），并提供 from_dict 只读投影；
    Match/Odds/MatchResult 同步覆盖五玩法字段与让球反推。
    后续演进仍以 RuntimeConfig / ProbState 为准，不以本模块反向约束生产。
  - 铁律仍由生产侧执行：MatchResult.home_score 为 Optional[int]，None 表示
    未获取到真实比分，严禁默认 0-0（verification/core.py 等校验）。
  - 所有 dataclass 默认不可变（frozen=True），避免被意外篡改。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from .directions import (
    HAD_DIRS, HHAD_DIRS, dir_to_index, parse_pct_triple, score_to_hhad_index,
)
from .enums import DataSourceName, Direction, Market


@dataclass(frozen=True)
class Odds:
    """HAD 赔率 + 让球数 + 五玩法扩展盘口

    h/d/a 为 HAD 胜/平/负赔率；goal_line 为让球数（负=主队让球，正=主队受让）。
    markets 覆盖 Market 五玩法（CRS/TTG/HAFU 等），键为 Market 枚举或玩法名，
    缺失玩法一律不占位，交给 markets.get() 判断。
    """
    h: float
    d: float
    a: float
    goal_line: float = 0.0
    markets: Optional[dict] = None

    def __post_init__(self):
        if self.h <= 0 or self.d <= 0 or self.a <= 0:
            raise ValueError(f"赔率必须 > 0: h={self.h}, d={self.d}, a={self.a}")

    def market_odds(self, market: Market):
        """按玩法取盘口；HAD 返回 h/d/a 三元组，其余从 markets 取。"""
        if market == Market.HAD:
            return {'h': self.h, 'd': self.d, 'a': self.a}
        return (self.markets or {}).get(market) or (self.markets or {}).get(market.value)


@dataclass(frozen=True)
class Match:
    """一场比赛的输入数据（预测引擎的参考输入契约）"""
    key: str                       # matchNumStr, 如 "周日001"
    home: str
    away: str
    league: str
    match_date: str
    odds: Odds
    source: DataSourceName = DataSourceName.SPORTTERY
    markets: Optional[dict] = None  # 五玩法盘口全集（CRS/TTG/HAFU 等，缺省不占位）

    def market_odds(self, market: Market):
        """按玩法取盘口：优先 Match.markets，其次 Odds.markets / HAD 三赔。"""
        own = (self.markets or {}).get(market) or (self.markets or {}).get(market.value)
        return own if own is not None else self.odds.market_odds(market)


@dataclass(frozen=True)
class ScoreProb:
    """比分概率矩阵（Dixon-Coles / 负二项分布输出）"""
    matrix: dict                  # {(h, a): prob}
    lambda_h: float
    lambda_a: float

    def top3(self) -> list[tuple[int, int, float]]:
        items = sorted(self.matrix.items(), key=lambda kv: kv[1], reverse=True)[:3]
        return [(h, a, p) for (h, a), p in items]


def _parse_score_top3(value):
    """把 '1-0:12.7 2-0:12.5' 解析为 [(1, 0, 12.7), ...]；非法返回 []。"""
    if isinstance(value, list):
        return list(value)
    if not isinstance(value, str):
        return []
    out = []
    for token in value.split():
        try:
            score, prob = token.rsplit(':', 1)
            h, a = score.split('-')
            out.append((int(h), int(a), float(prob)))
        except (ValueError, TypeError):
            continue
    return out


@dataclass(frozen=True)
class Prediction:
    """单场预测结果（与现行 pred_*.json 对齐的只读参考契约）"""
    match_key: str
    had: Direction                          # HAD 主推方向
    had_probs: dict                         # {Direction: float} 胜/平/负概率
    hhad: Direction                         # HHAD 主推方向
    hhad_probs: dict                        # {Direction: float}
    score_top3: list                        # [(h, a, prob), ...]
    total_goals_main: str                   # 如 "3球"
    half_full_main: str                     # 如 "胜胜"
    confidence: str                         # HAD 星级字符串
    primary_bet: dict                       # 主推方向明细 dict（历史语义，非单一方向枚举）
    engine_version: str
    market: Market = Market.HAD
    # 现行产物核心字段（B7 对齐；缺失一律 None，绝不用 0 占位）
    prob_state: Optional[dict] = None       # ProbState 序列化 (p1)
    swot: Optional[dict] = None             # SWOT 融合后概率/星级调整
    shadow: Optional[dict] = None           # V2 影子模型输出（未接生产）
    data_quality: Optional[dict] = None     # 数据质量打分
    diagnostics: Optional[dict] = None      # 诊断明细
    stars_caliber: Optional[str] = None     # pre_swot / post_swot / unknown
    evidence: tuple = ()                    # 诊断证据文本（非已退役 EV 收益）
    initial: Optional[dict] = None          # 初赔/即时赔率
    bookmaker_intent: Optional[dict] = None # 庄家意图档位
    market_gl_source: Optional[str] = None  # 盘口来源
    had_p_str: Optional[str] = None         # 原始百分制概率字符串
    hhad_p_str: Optional[str] = None

    @classmethod
    def from_dict(cls, match_key: str, data: dict, *, engine_version: str = ''):
        """从 pred_*.json 的单场 results[key] 只读投影为领域参考契约。

        方向不可判定或概率字符串非法时返回 None / 空 dict，不猜测、不补 0。
        """
        if not isinstance(data, dict):
            raise TypeError('data 必须是 dict')
        had = data.get('HAD') or {}
        hhad = data.get('HHAD') or {}
        score = data.get('score') or {}
        goals = data.get('goals') or {}
        total_goals = data.get('total_goals') or {}
        half_full = data.get('half_full') or {}
        had_raw, hhad_raw = had.get('p'), hhad.get('p')
        had_vec = parse_pct_triple(had_raw) if isinstance(had_raw, str) else None
        hhad_vec = parse_pct_triple(hhad_raw) if isinstance(hhad_raw, str) else None
        had_idx = dir_to_index(had.get('dir'))
        hhad_idx = dir_to_index(hhad.get('dir'))
        probs_for = lambda vec, dirs: (
            {Direction(d): v for d, v in zip(dirs, vec)} if vec else {})
        evidence = data.get('evidence', data.get('ev')) or []
        return cls(
            match_key=match_key,
            had=Direction(HAD_DIRS[had_idx]) if had_idx is not None else None,
            had_probs=probs_for(had_vec, HAD_DIRS),
            hhad=Direction(HHAD_DIRS[hhad_idx]) if hhad_idx is not None else None,
            hhad_probs=probs_for(hhad_vec, HHAD_DIRS),
            score_top3=_parse_score_top3(score.get('top3')),
            # 总进球主推必须是 8 档玩法主推 (如 "3球(22.3%)"), 不得误取大小球方向或期望值
            total_goals_main=(total_goals.get('main')
                              or goals.get('total_goals_main') or ''),
            half_full_main=half_full.get('main'),
            confidence=had.get('conf'),
            primary_bet=dict(data.get('primary') or {}),
            engine_version=engine_version or data.get('engine_version') or '',
            market=Market.HAD,
            prob_state=data.get('prob_state'),
            swot=data.get('swot'),
            shadow=data.get('shadow'),
            data_quality=data.get('data_quality'),
            diagnostics=data.get('diagnostics'),
            stars_caliber=data.get('stars_caliber'),
            evidence=tuple(evidence) if isinstance(evidence, (list, tuple)) else (),
            initial=data.get('initial'),
            bookmaker_intent=data.get('bookmaker_intent'),
            market_gl_source=data.get('market_gl_source'),
            had_p_str=had_raw,
            hhad_p_str=hhad_raw,
        )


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
    goal_line: Optional[float] = None  # 让球数；无比分或有盘口时反推 HHAD

    def __post_init__(self):
        # 铁律：有比分才 data_available=True；无比分强制 False
        if self.home_score is None or self.away_score is None:
            object.__setattr__(self, "data_available", False)
            object.__setattr__(self, "had", None)
            object.__setattr__(self, "hhad", None)
        elif self.data_available:
            h, a = self.home_score, self.away_score
            # 有比分时从比分反推 HAD（若未提供）
            if self.had is None:
                had = Direction.WIN if h > a else (Direction.DRAW if h == a else Direction.LOSS)
                object.__setattr__(self, "had", had)
            # 有比分且有让球数时反推 HHAD；缺让球数不猜测
            if self.hhad is None and self.goal_line is not None:
                idx = score_to_hhad_index(h, a, self.goal_line)
                if idx is not None:
                    object.__setattr__(self, "hhad", Direction(HHAD_DIRS[idx]))

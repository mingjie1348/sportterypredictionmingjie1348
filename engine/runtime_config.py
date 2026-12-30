"""engine.runtime_config — 类型化运行时配置（生产预测主链实际契约之一）

生产链路的入参契约由本模块与 engine.prob_state.ProbState 承载；
domain.models 为不参与生产读写的历史领域参考契约。

runtime 从裸 dict 收敛为 frozen dataclass, 在主链路入口做一次契约校验:
  - 回调必须可调用, 常量表必须是 Mapping, DC_LAMBDA_BLEND 在 [0,1]
  - 兼容既有 dict 访问 (__getitem__/get), 行为不变
  - 未知键保留在 _extras, 不因滚动升级直接报错
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from typing import Any, Callable, Optional

_CALLBACKS = (
    '_get_adv_db', 'team_name_variants', 'fetch_xg_rolling_stats',
    '_build_initial_summary', 'get_cup_leg_penalty', 'get_league_param',
    '_is_cup_league', '_get_drift_multipliers', 'query_draw_bias',
    'query_historical_feedback',
)
_MAPS = (
    'UPGRADES', '_UPG_PARAMS', '_CALIBRATION', '_ODDS_MOVEMENT_CALIB',
    '_ADV_CALIB', '_ODDS_CHANGE_ANALYSIS_CALIB', '_MODEL_CALIB',
    '_POOLS_CALIB', '_LEAGUE_PATTERNS_CALIB', 'LEAGUE_AVG_GF_MAP',
    'LEAGUE_HOME_ADV', 'LEAGUE_AVG_GOALS_MAP',
)


@dataclass(frozen=True)
class RuntimeConfig(Mapping):
    _get_adv_db: Callable
    team_name_variants: Callable
    fetch_xg_rolling_stats: Callable
    _build_initial_summary: Callable
    get_cup_leg_penalty: Callable
    get_league_param: Callable
    _is_cup_league: Callable
    _get_drift_multipliers: Callable
    query_draw_bias: Callable
    query_historical_feedback: Callable
    _MU: Any
    UPGRADES: Mapping
    _UPG_PARAMS: Mapping
    _CALIBRATION: Mapping
    _ODDS_MOVEMENT_CALIB: Mapping
    LEAGUE_AVG_GF_MAP: Mapping
    LEAGUE_HOME_ADV: Mapping
    LEAGUE_AVG_GOALS_MAP: Mapping
    DC_LAMBDA_BLEND: float
    _ADV_CALIB: Mapping
    _ODDS_CHANGE_ANALYSIS_CALIB: Mapping
    _MODEL_CALIB: Mapping
    _POOLS_CALIB: Mapping
    _LEAGUE_PATTERNS_CALIB: Mapping
    RECOMMEND_MODE: str
    query_goal_bias: Optional[Callable] = None
    _extras: Mapping = field(default_factory=dict, repr=False, compare=False)

    def __post_init__(self):
        for name in _CALLBACKS:
            if not callable(getattr(self, name)):
                raise TypeError(f'runtime.{name} 必须是可调用对象')
        if self.query_goal_bias is not None and not callable(self.query_goal_bias):
            raise TypeError('runtime.query_goal_bias 必须是可调用对象或 None')
        for name in _MAPS:
            val = getattr(self, name)
            if val is None:
                # 无历史库时部分可选标定模块返回 None, 回退空 Mapping 使用经验值
                object.__setattr__(self, name, {})
                continue
            if not isinstance(val, Mapping):
                raise TypeError(f'runtime.{name} 必须是 Mapping')
        if (not isinstance(self.DC_LAMBDA_BLEND, (int, float))
                or not 0.0 <= float(self.DC_LAMBDA_BLEND) <= 1.0):
            raise TypeError('runtime.DC_LAMBDA_BLEND 必须在 [0,1]')
        if not isinstance(self.RECOMMEND_MODE, str):
            raise TypeError('runtime.RECOMMEND_MODE 必须是 str')

    @classmethod
    def from_dict(cls, runtime):
        """dict → RuntimeConfig; 缺必需键或类型不符立即报错。"""
        if isinstance(runtime, cls):
            return runtime
        if not isinstance(runtime, Mapping):
            raise TypeError(f'runtime 必须是 Mapping, 收到 {type(runtime).__name__}')
        names = {f.name for f in fields(cls)} - {'_extras'}
        missing = sorted(n for n in names if n not in runtime
                         and n != 'query_goal_bias')
        if missing:
            raise KeyError(f'runtime 缺少必需键: {missing}')
        kwargs = {k: runtime[k] for k in names if k in runtime}
        extras = {k: v for k, v in runtime.items() if k not in names}
        return cls(**kwargs, _extras=extras)

    @classmethod
    def ensure(cls, runtime):
        return runtime if isinstance(runtime, cls) else cls.from_dict(runtime)

    def __getitem__(self, key):
        if key in self._extras:
            return self._extras[key]
        if key in {f.name for f in fields(self)} and key != '_extras':
            return getattr(self, key)
        raise KeyError(key)

    def __iter__(self):
        for f in fields(self):
            if f.name != '_extras':
                yield f.name
        yield from self._extras

    def __len__(self):
        return len(fields(self)) - 1 + len(self._extras)

    def as_dict(self):
        return dict(self.items())

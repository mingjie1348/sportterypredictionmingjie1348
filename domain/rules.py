"""domain.rules — 领域常量（单点真相源）

统一声明：
  - 数据源优先级 sporttery > nowscore > 500.com > leisu
    （字符串顺序由 DATA_SOURCE_PRIORITY 派生，不再单独维护）
  - 校准器最小样本量 MIN_SAMPLES（model_upgrades / config.settings 均从此导入）
  - 晋升/调参改善门槛 MIN_IMPROVEMENT_*（Brier/LogLoss 数值巧合相同，语义独立）

资金配比、强分歧阈值校验等无运行时消费方的红线常量已于 2026-11-20 移除；
强分歧阈值现由 engine.thresholds 统一定义。
"""
from __future__ import annotations

from .enums import DataSourceName

# 数据源优先级（数字越小越优先）
DATA_SOURCE_PRIORITY: dict[DataSourceName, int] = {
    DataSourceName.SPORTTERY: 0,    # 核心：不可替换不可绕过
    DataSourceName.NOWSCORE: 1,     # 主力辅助
    DataSourceName.FETCH500: 2,     # 降级备用
    DataSourceName.LEISU: 3,        # SWOT 情报（可选）
}

# 数据源优先级字符串顺序（由上方 Enum→int 映射派生，避免双份维护）
DATA_SOURCE_ORDER: tuple[str, ...] = tuple(
    src.value for src in sorted(DATA_SOURCE_PRIORITY, key=DATA_SOURCE_PRIORITY.get)
)

# 学习类校准器最小样本量（唯一定义；model_upgrades/config.settings 均从此导入）
MIN_SAMPLES: dict[str, int] = {
    "odds_cal": 150,
    # 2026-12-31 校准审查: conf_ece/draw_window 原 40 门槛过低 (n=101 即影响星级
    # 封顶与方向判定, isotonic 13 节点插在 101 样本上不稳定), 提高到 200。
    "draw_window": 200,
    "conf_ece": 200,
    "dc_fit": 120,
}

# 晋升/调参改善门槛（唯一定义；Brier 与 LogLoss 数值巧合相同，指标语义独立）
MIN_IMPROVEMENT_BRIER_GAIN: float = 0.002
MIN_IMPROVEMENT_LOGLOSS_GAIN: float = 0.002
MIN_IMPROVEMENT_RPS_GAIN: float = 0.001


def sorted_data_sources(
    sources: list[DataSourceName],
) -> list[DataSourceName]:
    """按优先级对数据源排序"""
    return sorted(sources, key=lambda s: DATA_SOURCE_PRIORITY.get(s, 99))

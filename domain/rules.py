"""domain.rules — 领域常量

保留有真实消费方的常量：
  - 数据源优先级 sporttery > nowscore > 500.com
  - 校准器最小样本量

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

# 校准器最小样本量（与 model_upgrades.py MIN_SAMPLES 保持一致）
MIN_SAMPLES: dict[str, int] = {
    "odds_cal": 150,
    "fusion_weights": 50,
    "draw_window": 40,
    "conf_ece": 40,
    "dc_fit": 120,
}


def sorted_data_sources(
    sources: list[DataSourceName],
) -> list[DataSourceName]:
    """按优先级对数据源排序"""
    return sorted(sources, key=lambda s: DATA_SOURCE_PRIORITY.get(s, 99))

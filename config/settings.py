"""config.settings — 全局配置唯一入口

铁律（🔒 锁定）：
  - fund_alloc = (0.60, 0.30, 0.10)  资金配比 60/30/10
  - strong_disagreement_threshold = 0.05  强分歧阈值 5%
  - source_priority = sporttery > nowscore > 500.com

Settings 为 frozen dataclass，运行时不可篡改。
环境变量 SPORTTERY_WORKSPACE 可覆盖 workspace 路径。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from domain.rules import (
    DATA_SOURCE_PRIORITY,
    FUND_ALLOCATION,
    MIN_SAMPLES,
    STRONG_DISAGREEMENT_THRESHOLD,
)


@dataclass(frozen=True)
class Settings:
    # 路径
    workspace: str = field(
        default_factory=lambda: os.environ.get("SPORTTERY_WORKSPACE", ".")
    )

    # 🔒 铁律：资金配比 60/30/10
    fund_alloc: tuple[float, float, float] = FUND_ALLOCATION

    # 🔒 铁律：强分歧阈值 5%
    strong_disagreement_threshold: float = STRONG_DISAGREEMENT_THRESHOLD

    # 🔒 铁律：数据源优先级（仅标识，排序由 domain.rules 控制）
    source_priority: tuple = ("sporttery", "nowscore", "500.com", "leisu")

    # 校准器最小样本量
    min_samples: dict = field(default_factory=lambda: dict(MIN_SAMPLES))

    @property
    def predictions_dir(self) -> Path:
        return Path(self.workspace) / "predictions"

    @property
    def regression_db(self) -> Path:
        return self.predictions_dir / "regression.db"

    @property
    def history_db(self) -> Path:
        return self.predictions_dir / "sporttery_history.db"

    @property
    def model_params(self) -> Path:
        return self.predictions_dir / "model_upgrades_params.json"

    def source_order(self):
        """返回按铁律排序的数据源名称列表"""
        from domain.enums import DataSourceName
        from domain.rules import sorted_data_sources
        return sorted_data_sources(list(DataSourceName))


# 全局单例
SETTINGS = Settings()

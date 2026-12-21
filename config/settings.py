"""config.settings — 全局配置唯一入口

包含：
  - 数据源优先级 source_priority = sporttery > nowscore > 500.com
  - 校准器最小样本量 min_samples
  - 路径派生自集中式布局注册表 storage.layout (统一存储基础)

Settings 为 frozen dataclass，运行时不可篡改。
环境变量 SPORTTERY_WORKSPACE 可覆盖 workspace 路径。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from domain.rules import MIN_SAMPLES
from storage.layout import get_layout


@dataclass(frozen=True)
class Settings:
    # 路径
    workspace: str = field(
        default_factory=lambda: os.environ.get("SPORTTERY_WORKSPACE", ".")
    )

    # 数据源优先级（仅标识，排序由 domain.rules 控制）
    source_priority: tuple = ("sporttery", "nowscore", "500.com", "leisu")

    # 校准器最小样本量
    min_samples: dict = field(default_factory=lambda: dict(MIN_SAMPLES))

    @property
    def layout(self):
        """当前 workspace 对应的集中式布局。"""
        return get_layout(self.workspace)

    @property
    def predictions_dir(self) -> Path:
        return self.layout.predictions

    @property
    def regression_db(self) -> Path:
        return self.layout.regression_db

    @property
    def history_db(self) -> Path:
        return self.layout.sporttery_history_db

    @property
    def portal_db(self) -> Path:
        """正式主库 (统一存储基础)。"""
        return self.layout.primary_db

    @property
    def model_params(self) -> Path:
        return self.layout.state_file('model_upgrades_params')

    def source_order(self):
        """返回按优先级排序的数据源名称列表"""
        from domain.enums import DataSourceName
        from domain.rules import sorted_data_sources
        return sorted_data_sources(list(DataSourceName))


# 全局单例
SETTINGS = Settings()

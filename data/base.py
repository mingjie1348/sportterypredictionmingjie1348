"""data.base — 数据源抽象基类 + 优先级编排器

铁律（🔒 锁定）：
  - 数据源优先级 sporttery > nowscore > 500.com > leisu
  - data_available=False 的结果不覆盖已有结果、不入库
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Optional

from domain.enums import DataSourceName
from domain.rules import DATA_SOURCE_PRIORITY, sorted_data_sources


class DataSource(ABC):
    """数据源抽象基类

    每个数据源实现三个能力：取场次、取赔率、取赛果。
    不支持的能力返回空 dict。
    """

    name: DataSourceName

    @property
    def priority(self) -> int:
        """铁律优先级（数字越小越优先）"""
        return DATA_SOURCE_PRIORITY.get(self.name, 99)

    def fetch_matches(self, date_range: tuple[str, str]) -> dict:
        """获取指定日期范围内的场次列表（默认不支持）"""
        return {}

    def fetch_odds(self, match_keys: list[str]) -> dict[str, dict]:
        """获取指定场次的赔率（默认不支持）"""
        return {}

    @abstractmethod
    def fetch_results(self, match_keys: list[str]) -> dict[str, dict]:
        """获取指定场次的赛果（必须实现）"""
        ...


class DataSourceOrchestrator:
    """按铁律优先级编排多个数据源，失败自动降级

    用法:
        orch = DataSourceOrchestrator([SportterySource(), NowscoreSource(), Fetch500Source()])
        results, used = orch.get_results(["周日001", "周日002"])
    """

    def __init__(self, sources: list[DataSource]):
        # 铁律：按优先级排序
        self.sources = sorted(sources, key=lambda s: s.priority)

    def get_results(self, match_keys: list[str]) -> tuple[dict[str, dict], list[DataSourceName]]:
        """按优先级依次获取赛果，已获取的场次不再请求后续数据源

        Returns:
            (results, used_sources) — results 为 {match_key: result_dict}，
            used_sources 为实际使用的数据源列表（可审计）
        """
        results: dict[str, dict] = {}
        used: list[DataSourceName] = []

        for src in self.sources:
            missing = [k for k in match_keys if k not in results]
            if not missing:
                break
            try:
                batch = src.fetch_results(missing)
            except Exception:
                # 单个数据源失败不中断，继续降级
                continue
            for k, r in batch.items():
                # 铁律：data_available=False 的结果不覆盖
                if r.get("data_available", True):
                    results[k] = r
            used.append(src.name)

        return results, used

    def get_odds(self, match_keys: list[str]) -> tuple[dict[str, dict], list[DataSourceName]]:
        """按优先级获取赔率（逻辑同上）"""
        results: dict[str, dict] = {}
        used: list[DataSourceName] = []
        for src in self.sources:
            missing = [k for k in match_keys if k not in results]
            if not missing:
                break
            try:
                batch = src.fetch_odds(missing)
            except Exception:
                continue
            for k, r in batch.items():
                if r:
                    results[k] = r
            used.append(src.name)
        return results, used

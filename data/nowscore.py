"""data.nowscore — nowscore 主力辅助数据源

封装 nowscore_fetch.py 的现有逻辑，不重写。
nowscore 提供三合一盘口/近况/交锋/积分，作为体彩预测的统计增强。
"""
from __future__ import annotations

from domain.enums import DataSourceName
from .base import DataSource


class NowscoreSource(DataSource):
    """nowscore 主力辅助数据源适配器

    注意: nowscore 主要提供统计增强数据，赛果获取仍以 sporttery 为主。
    fetch_results 委托给 nowscore_fetch 模块（若可用）。
    """
    name = DataSourceName.NOWSCORE

    def fetch_results(self, match_keys):
        # nowscore 不以 matchNumStr 为主键，赛果获取走 sporttery
        return {}

    def fetch_match_data(self, home_name: str, away_name: str) -> dict | None:
        """获取指定对阵的 nowscore 统计数据（盘口/近况/交锋/积分）"""
        try:
            from nowscore_fetch import fetch_nowscore_match_data
            return fetch_nowscore_match_data(home_name, away_name)
        except Exception:
            return None

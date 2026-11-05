"""data.leisu — leisu SWOT 情报源（可选）

封装 leisu_session.py 的 WAF 绕过与会话管理。
leisu 仅提供 SWOT 情报，不参与赛果/赔率获取。
"""
from __future__ import annotations

from domain.enums import DataSourceName
from .base import DataSource


class LeisuSource(DataSource):
    """leisu SWOT 情报源适配器（可选增强）"""
    name = DataSourceName.LEISU

    def fetch_results(self, match_keys):
        return {}

    def fetch_swot(self, home_name: str, away_name: str) -> dict | None:
        """获取 SWOT 情报（委托 leisu_session）"""
        try:
            from leisu_session import LeisuSession
            sess = LeisuSession()
            return sess.fetch_swot(home_name, away_name)
        except Exception:
            return None

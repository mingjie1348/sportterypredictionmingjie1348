"""Project-wide durable storage primitives + 统一存储基础门面。

分层:
  storage.layout      集中式数据布局注册表 (路径单一真相源)
  storage.schema      集中式 schema 目录 + 版本化迁移
  storage.store       统一访问门面 Store / PortalStore (portal.db 正式主库)
  storage.sqlite      连接/事务默认值 (WAL / SAVEPOINT / 只读 URI)
  storage.json_store  原子 UTF-8 JSON/文本写
  storage.migrations  事务化、校验和 schema 迁移 + ledger 审计
  storage.backup      在线备份 / 恢复演练
  storage.health      只读健康盘点

可选层 (不在此导入, 保持本包纯标准库、零第三方依赖):
  storage.duckdb_analytics  DuckDB OLAP 分析层 (只读 portal.db 做多维聚合)
"""
from storage.layout import LAYOUT, get_layout
from storage.schema import PORTAL_SCHEMA_VERSION, PORTAL_TABLES
from storage.store import Store, PortalStore, get_store

__all__ = [
    'LAYOUT', 'get_layout', 'PORTAL_SCHEMA_VERSION', 'PORTAL_TABLES',
    'Store', 'PortalStore', 'get_store',
]

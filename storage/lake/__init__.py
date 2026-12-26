"""storage.lake — Parquet + DuckDB 湖仓层 (阶段① 影子导出 + 阶段② 只读门面, 零侵入)。

只声明契约常量; 导出/对账/查询按需导入 (依赖 pyarrow / duckdb, 非主线必需):
  - storage.lake.export    : SQLite → Parquet 影子导出
  - storage.lake.reconcile : 全量行级对账
  - storage.lake.query     : 只读 DuckDB 视图查询门面 (LakeReader)
"""
from storage.lake.spec import CONTRACT_VERSION, LAKE_REL, SILVER_REL, TABLES

__all__ = ['CONTRACT_VERSION', 'LAKE_REL', 'SILVER_REL', 'TABLES']

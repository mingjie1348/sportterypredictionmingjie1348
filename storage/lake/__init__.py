"""storage.lake — Parquet + DuckDB 湖仓层 (全数据模式)。

只声明契约常量; 导出/对账/查询按需导入 (依赖 pyarrow / duckdb, 非主线必需):
  - storage.lake.export     : historical_odds.db 5 表影子导出 (契约 v1)
  - storage.lake.reconcile  : 5 表全量行级对账
  - storage.lake.query      : 5 表只读 DuckDB 视图门面 (LakeReader)
  - storage.lake.full       : 全库全表 Parquet 导出 (契约 v2, data/lake/databases/)
  - storage.lake.full_query : 全量只读 DuckDB 直读视图门面 (FullLakeReader)
"""
from storage.lake.spec import CONTRACT_VERSION, LAKE_REL, SILVER_REL, TABLES

__all__ = ['CONTRACT_VERSION', 'LAKE_REL', 'SILVER_REL', 'TABLES']

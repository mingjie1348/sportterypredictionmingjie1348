"""storage.lake — Parquet + DuckDB 全量湖仓层 (全数据模式)。

只声明契约常量; 导出/查询按需导入 (依赖 pyarrow / duckdb, 非主线必需):
  - storage.lake.full       : 全库全表 Parquet 导出 (契约 v2, data/lake/databases/)
  - storage.lake.full_query : 全量只读 DuckDB 直读视图门面 (FullLakeReader)
  - storage.lake.query      : 只读 SQL 校验与异常 (FullLakeReader 共用)
  - storage.lake.datasets   : 扫描型分析数据集加载器 (统一走 FullLakeReader)
"""
from storage.lake.full import FULL_CONTRACT_VERSION, FULL_REL

__all__ = ['FULL_CONTRACT_VERSION', 'FULL_REL']

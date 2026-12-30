"""storage.lake.full_query — 全库 Parquet 只读查询门面 (DuckDB 直读)。

基于 storage.lake.full 导出的 data/lake/databases/ 清单, 把每个 SQLite 库的
每张表注册为 DuckDB 视图 `<namespace>__<table>`, 直接 read_parquet 扫描;
并为 portal 与 historical_odds 库的表额外注册无前缀别名, 兼容既有分析 SQL
与旧 silver 5 表的数据集 SQL。

不打开任何 SQLite 连接, 不写任何数据。新鲜度由清单 sha256 校验保证。

用法:
    from storage.lake.full_query import FullLakeReader
    with FullLakeReader() as lake:
        rows = lake.query("SELECT * FROM portal__batches LIMIT 5")
        df = lake.query_df("SELECT count(*) AS n FROM portal__matches")
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from storage.lake.full import (
    FROZEN_NAMESPACES, FULL_CONTRACT_VERSION, FULL_MANIFEST_NAME, FULL_REL, ROOT,
    load_full_manifest, sha256_file,
)
from storage.lake.query import (
    LakeError, LakeStale, LakeUnavailable,
    _check_ident, _jsonable, _ORDER_BY, validate_readonly_sql,
)

# 需要无前缀别名的命名空间: portal(门户 SQL) 与 historical_odds(历史数据集 SQL)。
# 其它库不注册别名, 避免不同库里同名表 (matches / verify_stats 等) 冲突。
ALIAS_NAMESPACES = ('portal', 'historical_odds')
# 各库共有的系统表不注册无前缀别名, 否则 CREATE VIEW 会重名冲突。
ALIAS_SKIP_TABLES = frozenset({'schema_migrations', 'sqlite_sequence'})


def parquet_glob_for(out_dir: Path, namespace: str, table: str) -> str:
    """DuckDB read_parquet 的 glob (单文件与 hive 分区目录通用)。"""
    return (Path(out_dir) / namespace / table / '**' / '*.parquet').as_posix()


def verify_full_manifest(out_dir: Path, root: Path, m: Dict,
                         *, allow_stale: bool = False) -> Dict:
    """按清单校验全部 Parquet 与源 SQLite 的 sha256。"""
    problems = []
    for ns, db in m['databases'].items():
        if ns not in FROZEN_NAMESPACES:
            src = Path(db['path'])
            if not src.is_file() or sha256_file(src) != db['sha256']:
                problems.append('%s: 源 SQLite 已变化或缺失' % ns)
        for table, entry in db['tables'].items():
            for f in entry['files']:
                p = out_dir / f['path']
                if not p.is_file():
                    problems.append('%s.%s: 缺文件 %s' % (ns, table, f['path']))
                elif sha256_file(p) != f['sha256']:
                    problems.append('%s.%s: 文件校验和不符 %s' % (ns, table, f['path']))
    if problems and not allow_stale:
        raise LakeStale('; '.join(problems[:10]))
    return m


class FullLakeReader:
    """全量湖仓只读访问器; 惰性建立 DuckDB 连接, 直接扫描 Parquet。"""

    def __init__(self, out_dir=None, *, root=None, verify: bool = True,
                 allow_stale: bool = False, threads: Optional[int] = None):
        self.root = Path(root) if root else ROOT
        self.out_dir = Path(out_dir).resolve() if out_dir else (self.root / FULL_REL).resolve()
        self.verify = verify
        self.allow_stale = allow_stale
        self.threads = threads
        self._manifest: Optional[Dict] = None
        self._conn = None

    @property
    def manifest(self) -> Dict:
        if self._manifest is None:
            m = load_full_manifest(self.out_dir, self.root)
            if m is None:
                raise LakeUnavailable('全量湖仓清单不存在: %s (请先运行 python scripts/lake_all.py)'
                                      % (self.out_dir / FULL_MANIFEST_NAME))
            if m.get('contract_version') != FULL_CONTRACT_VERSION:
                raise LakeError('全量湖仓契约版本不匹配: %s != %s'
                                % (m.get('contract_version'), FULL_CONTRACT_VERSION))
            self._manifest = m
        return self._manifest

    def verify_manifest(self) -> Dict:
        m = self.manifest
        return verify_full_manifest(self.out_dir, self.root, m,
                                    allow_stale=self.allow_stale) if self.verify else m

    def views(self) -> Dict[str, Dict]:
        """视图名 → 表元数据。"""
        return {entry['view']: entry
                for db in self.manifest['databases'].values()
                for entry in db['tables'].values()}

    def connect(self):
        if self._conn is not None:
            return self._conn
        try:
            import duckdb
        except ImportError as exc:
            raise LakeUnavailable('duckdb 未安装 (可选依赖): pip install duckdb') from exc
        m = self.verify_manifest()
        con = duckdb.connect(':memory:')
        try:
            con.execute('SET autoinstall_known_extensions=false')
            con.execute('SET autoload_known_extensions=false')
            con.execute('SET enable_progress_bar=false')
            if self.threads:
                con.execute('SET threads=%d' % int(self.threads))
            for ns, db in m['databases'].items():
                for table, entry in db['tables'].items():
                    glob = parquet_glob_for(self.out_dir, ns, table)
                    view = _check_ident(entry['view'])
                    cols_sql = ', '.join('"%s"' % _check_ident(c) for c in entry['columns'])
                    escaped_glob = glob.replace("'", "''")
                    con.execute('CREATE VIEW %s AS SELECT %s FROM read_parquet(\'%s\', '
                                'hive_partitioning=true)' % (view, cols_sql, escaped_glob))
                    if ns in ALIAS_NAMESPACES and table not in ALIAS_SKIP_TABLES:
                        alias = _check_ident(table)
                        con.execute('CREATE VIEW %s AS SELECT * FROM %s' % (alias, view))
        except Exception:
            con.close()
            raise
        self._conn = con
        return con

    def close(self):
        if self._conn is not None:
            try:
                self._conn.close()
            finally:
                self._conn = None

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def _execute_arrow(self, sql: str, params: Optional[Sequence] = None):
        validate_readonly_sql(sql)
        con = self.connect()
        return con.sql(sql, params=list(params or [])).to_arrow_table()

    def query(self, sql: str, params: Optional[Sequence] = None) -> List[Dict[str, Any]]:
        return [{k: _jsonable(v) for k, v in row.items()}
                for row in self._execute_arrow(sql, params).to_pylist()]

    def query_tuples(self, sql: str, params: Optional[Sequence] = None) -> List[tuple]:
        """按 SELECT 列顺序返回 tuple 行, 便于迁移既有 sqlite3 消费端。"""
        tbl = self._execute_arrow(sql, params)
        cols = tbl.column_names
        return [tuple(row[c] for c in cols) for row in tbl.to_pylist()]

    def query_one(self, sql: str, params: Optional[Sequence] = None) -> Optional[tuple]:
        """返回首行 tuple, 无结果返回 None。"""
        rows = self.query_tuples(sql, params)
        return rows[0] if rows else None

    def query_df(self, sql: str, params: Optional[Sequence] = None):
        return self._execute_arrow(sql, params).to_pandas()

    def query_arrow(self, sql: str, params: Optional[Sequence] = None):
        return self._execute_arrow(sql, params)

    def read_table(self, view: str, *, columns: Optional[Sequence[str]] = None,
                   where: Optional[str] = None, params: Optional[Sequence] = None,
                   order_by: Optional[str] = None, limit: Optional[int] = None
                   ) -> List[Dict[str, Any]]:
        _check_ident(view)
        entry = self.views().get(view)
        if entry is None:
            for db in self.manifest['databases'].values():
                if view in db['tables']:
                    entry = db['tables'][view]
                    break
        if entry is None:
            raise ValueError('湖仓未登记的视图: %s' % view)
        cols = list(columns) if columns else entry['columns']
        for c in cols:
            _check_ident(c)
            if c not in entry['columns']:
                raise ValueError('%s 无列 %s' % (view, c))
        sql = 'SELECT %s FROM %s' % (', '.join('"%s"' % c for c in cols), view)
        if where:
            sql += ' WHERE ' + where.strip()
        if order_by:
            parts = []
            for item in str(order_by).split(','):
                m = _ORDER_BY.match(item.strip())
                if not m or m.group(1) not in entry['columns']:
                    raise ValueError('非法排序表达式: %r' % item)
                parts.append('%s %s' % (m.group(1), (m.group(2) or 'ASC').upper()))
            sql += ' ORDER BY ' + ', '.join(parts)
        if limit is not None:
            if not isinstance(limit, int) or limit < 0:
                raise ValueError('limit 必须为非负整数')
            sql += ' LIMIT %d' % limit
        return self.query(sql, params)

    def count(self, view: str) -> int:
        _check_ident(view)
        return int(self.query('SELECT count(*) AS n FROM %s' % view)[0]['n'])

    def stats(self) -> Dict:
        m = self.manifest
        return {
            'contract_version': m['contract_version'],
            'generated_at': m.get('generated_at'),
            'out_dir': str(self.out_dir),
            'totals': m.get('totals'),
            'normalizations': m.get('normalizations', []),
            'databases': {
                ns: {
                    'path': db['path'],
                    'sha256': db['sha256'],
                    'tables': len(db['tables']),
                    'rows': sum(t['rows'] for t in db['tables'].values()),
                }
                for ns, db in m['databases'].items()
            },
            'views': {name: {
                'rows': e['rows'], 'columns': e['columns'], 'partition': e['partition'],
                'files': len(e['files']), 'size_bytes': e['size_bytes'],
            } for name, e in self.views().items()},
        }


def open_full_lake(out_dir=None, **kwargs) -> FullLakeReader:
    return FullLakeReader(out_dir, **kwargs)

"""storage.lake.full_query — 全库 Parquet 只读查询门面 (DuckDB 直读 + 惰性视图 + 点查路由)。

基于 storage.lake.full 导出的 data/lake/databases/ 清单, 把每个 SQLite 库的
每张表注册为 DuckDB 视图 `<namespace>__<table>`, 直接 read_parquet 扫描;
并为 portal 与 historical_odds 库的表额外注册无前缀别名, 兼容既有分析 SQL
与旧 silver 5 表的数据集 SQL。

P1-2:
  - 按 SQL 实际引用的视图惰性注册 (从 33 视图全量注册降为按需注册);
  - 实例内连接复用, 另可选进程级连接复用 (reuse_connection=True);
  - 单表唯一键点查路由到活跃 SQLite 只读连接 (0.0009s vs Parquet 0.34s),
    仅在按视图粒度新鲜度 FRESH 时启用, 其它查询仍走 DuckDB。

用法:
    from storage.lake.full_query import FullLakeReader
    with FullLakeReader() as lake:
        rows = lake.query("SELECT * FROM portal__batches LIMIT 5")
        df = lake.query_df("SELECT count(*) AS n FROM portal__matches")
"""
from __future__ import annotations

import re
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from storage.lake.full import (
    FROZEN_NAMESPACES, FULL_CONTRACT_VERSION, FULL_MANIFEST_NAME, FULL_REL, ROOT,
    full_lake_freshness, load_full_manifest, sha256_file,
)
from storage.lake.query import (
    LakeError, LakeStale, LakeUnavailable,
    _check_ident, _jsonable, _ORDER_BY, _strip_literals, validate_readonly_sql,
)

# 需要无前缀别名的命名空间: portal(门户 SQL) 与 historical_odds(历史数据集 SQL)。
# 其它库不注册别名, 避免不同库里同名表 (matches / verify_stats 等) 冲突。
ALIAS_NAMESPACES = ('portal', 'historical_odds')
# 各库共有的系统表不注册无前缀别名, 否则 CREATE VIEW 会重名冲突。
ALIAS_SKIP_TABLES = frozenset({'schema_migrations', 'sqlite_sequence'})

# 进程级 DuckDB 连接缓存 (reuse_connection=True 时启用)
_SHARED_CONNS: Dict[Tuple, Any] = {}
_SHARED_LOCK = threading.Lock()

# 单表唯一键等值点查 (仅路由到 SQLite 只读连接)
_POINT_SQL = re.compile(
    r'^\s*SELECT\s+(?P<cols>\*|[A-Za-z_][A-Za-z0-9_,\s"]*?)\s+'
    r'FROM\s+"?(?P<view>[A-Za-z_][A-Za-z0-9_]*)"?\s+'
    r'WHERE\s+"?(?P<key>[A-Za-z_][A-Za-z0-9_]*)"?\s*=\s*'
    r'(?:\?(?P<qmark>)|(?P<lit>\'[^\']*\'|[+-]?\d+(?:\.\d+)?))\s*'
    r'(?:ORDER\s+BY\s+[A-Za-z_][A-Za-z0-9_]*(?:\s+(?:ASC|DESC))?\s*)?'
    r'(?:LIMIT\s+(?P<limit>\d+)\s*)?;?\s*$', re.I)
_TOKEN = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')


def parquet_glob_for(out_dir: Path, namespace: str, table: str) -> str:
    """DuckDB read_parquet 的 glob (单文件与 hive 分区目录通用)。"""
    return (Path(out_dir) / namespace / table / '**' / '*.parquet').as_posix()


def verify_full_manifest(out_dir: Path, root: Path, m: Dict,
                         *, allow_stale: bool = False, verify_full: bool = False,
                         views: Optional[Sequence[str]] = None) -> Dict:
    """按库/按视图校验新鲜度; verify_full=True 时全量 sha256 复核。"""
    rep = full_lake_freshness(out_dir, root, verify_full=verify_full, views=views)
    if not allow_stale and (rep['stale_databases'] or rep['stale_views']):
        parts = ['库 %s 已变化' % ns for ns in rep['stale_databases'][:5]]
        parts += ['视图 %s 已变化' % v for v in rep['stale_views'][:5]]
        raise LakeStale('; '.join(parts))
    return m


class FullLakeReader:
    """全量湖仓只读访问器; 惰性建立 DuckDB 连接与按需注册视图。"""

    def __init__(self, out_dir=None, *, root=None, verify: bool = True,
                 allow_stale: bool = False, threads: Optional[int] = None,
                 verify_full: bool = False, views: Optional[Sequence[str]] = None,
                 reuse_connection: bool = False, point_route: bool = True):
        self.root = Path(root) if root else ROOT
        self.out_dir = Path(out_dir).resolve() if out_dir else (self.root / FULL_REL).resolve()
        self.verify = verify
        self.allow_stale = allow_stale
        self.verify_full = verify_full
        self.views_filter = list(views) if views is not None else None
        self.reuse_connection = reuse_connection
        self.point_route = point_route
        self.threads = threads
        self._manifest: Optional[Dict] = None
        self._conn = None
        self._shared_key: Optional[Tuple] = None
        self._registered: set = set()
        self._view_index: Optional[Dict[str, Tuple[str, str, Dict]]] = None
        self._route_stats: Dict[str, int] = {'duckdb': 0, 'sqlite_point': 0}
        self._pending_events: List[Dict[str, Any]] = []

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

    @property
    def _observe(self) -> bool:
        # 仅对默认湖仓目录记录观测, 避免临时目录的测试污染生产统计
        return self.out_dir == (self.root / FULL_REL).resolve()

    def verify_manifest(self) -> Dict:
        m = self.manifest
        if not self.verify:
            return m
        import time as _time
        from storage.lake.observability import record_event
        t0 = _time.perf_counter()
        try:
            out = verify_full_manifest(self.out_dir, self.root, m,
                                       allow_stale=self.allow_stale,
                                       verify_full=self.verify_full,
                                       views=self.views_filter)
        except LakeStale:
            if self._observe:
                record_event('freshness', elapsed_s=_time.perf_counter() - t0,
                             ok=False, stale=True, root=self.root)
            raise
        if self._observe:
            record_event('freshness', elapsed_s=_time.perf_counter() - t0,
                         ok=True, stale=False, root=self.root)
        return out

    def freshness(self, views: Optional[Sequence[str]] = None) -> Dict:
        """按库/按视图粒度返回新鲜度报告。"""
        return full_lake_freshness(self.out_dir, self.root,
                                   verify_full=self.verify_full,
                                   views=views if views is not None else self.views_filter)

    def view_index(self) -> Dict[str, Tuple[str, str, Dict]]:
        """视图/别名 → (namespace, table, entry)。"""
        if self._view_index is None:
            idx = {}
            for ns, db in self.manifest['databases'].items():
                for table, entry in db['tables'].items():
                    idx[entry['view']] = (ns, table, entry)
                    if ns in ALIAS_NAMESPACES and table not in ALIAS_SKIP_TABLES:
                        idx[table] = (ns, table, entry)
            self._view_index = idx
        return self._view_index

    def views(self) -> Dict[str, Dict]:
        """规范视图名 → 表元数据。"""
        return {entry['view']: entry
                for db in self.manifest['databases'].values()
                for entry in db['tables'].values()}

    def _register_view(self, con, name: str) -> None:
        if name in self._registered:
            return
        info = self.view_index().get(name)
        if info is None:
            return
        ns, table, entry = info
        view = _check_ident(entry['view'])
        if view not in self._registered:
            glob = parquet_glob_for(self.out_dir, ns, table)
            cols_sql = ', '.join('"%s"' % _check_ident(c) for c in entry['columns'])
            escaped_glob = glob.replace("'", "''")
            con.execute('CREATE VIEW %s AS SELECT %s FROM read_parquet(\'%s\', '
                        'hive_partitioning=true)' % (view, cols_sql, escaped_glob))
            self._registered.add(view)
        if (name != view or
                (ns in ALIAS_NAMESPACES and table not in ALIAS_SKIP_TABLES)):
            alias = _check_ident(table)
            if alias not in self._registered:
                con.execute('CREATE VIEW %s AS SELECT * FROM %s' % (alias, view))
                self._registered.add(alias)

    def _ensure_views(self, sql: str) -> None:
        """仅注册 SQL 实际引用的视图 (惰性注册)。"""
        con = self.connect()
        stripped = _strip_literals(sql)
        idx = self.view_index()
        for token in _TOKEN.findall(stripped):
            if token in idx:
                self._register_view(con, token)

    def connect(self):
        if self._conn is not None:
            return self._conn
        try:
            import duckdb
        except ImportError as exc:
            raise LakeUnavailable('duckdb 未安装 (可选依赖): pip install duckdb') from exc
        m = self.verify_manifest()
        if self.reuse_connection:
            key = (str(self.out_dir), str(self.root), self.verify,
                   self.verify_full, self.threads,
                   tuple(self.views_filter or ()))
            with _SHARED_LOCK:
                cached = _SHARED_CONNS.get(key)
                if cached is not None:
                    self._conn = cached
                    self._shared_key = key
                    return cached
        con = duckdb.connect(':memory:')
        try:
            con.execute('SET autoinstall_known_extensions=false')
            con.execute('SET autoload_known_extensions=false')
            con.execute('SET enable_progress_bar=false')
            if self.threads:
                con.execute('SET threads=%d' % int(self.threads))
        except Exception:
            con.close()
            raise
        if self.reuse_connection:
            with _SHARED_LOCK:
                _SHARED_CONNS[key] = con
            self._shared_key = key
        self._conn = con
        return con

    def _flush_events(self):
        if not self._pending_events or not self._observe:
            self._pending_events = []
            return
        from storage.lake.observability import record_event
        events, self._pending_events = self._pending_events, []
        for ev in events:
            record_event('query', elapsed_s=ev['elapsed_s'], route=ev['route'],
                         root=self.root)

    def close(self):
        self._flush_events()
        if self._conn is not None:
            if self._shared_key is not None:
                # 共享连接不关闭, 仅解除本实例引用
                self._conn = None
                self._shared_key = None
                return
            try:
                self._conn.close()
            finally:
                self._conn = None
                self._registered.clear()

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def _try_point_route(self, sql: str, params: Optional[Sequence]) -> Optional[List[Dict]]:
        """单表唯一键等值点查路由到活跃 SQLite (只读, 新鲜时启用)。"""
        if not self.point_route:
            return None
        m = _POINT_SQL.match(sql)
        if not m:
            return None
        view = m.group('view')
        idx = self.view_index()
        info = idx.get(view)
        if info is None:
            return None
        ns, table, entry = info
        key_col = m.group('key')
        pk = list(entry.get('unique_key') or [])
        if len(pk) != 1 or pk[0].lower() != key_col.lower():
            return None
        if key_col not in entry['columns']:
            return None
        cols_raw = m.group('cols')
        if cols_raw.strip() == '*':
            cols = list(entry['columns'])
        else:
            cols = [c.strip().strip('"') for c in cols_raw.split(',')]
            if any(c not in entry['columns'] for c in cols):
                return None
        if m.group('qmark') is not None:
            if not params or len(params) != 1:
                return None
            key_value = params[0]
        else:
            lit = m.group('lit')
            if lit.startswith("'"):
                key_value = lit[1:-1].replace("''", "'")
            elif '.' in lit:
                key_value = float(lit)
            else:
                key_value = int(lit)
        limit = int(m.group('limit')) if m.group('limit') else 1
        # 仅当该视图与源库均 FRESH 时路由; 冻结归档或任意过期回退 DuckDB
        if self.verify:
            rep = full_lake_freshness(self.out_dir, self.root,
                                      verify_full=self.verify_full, views=[entry['view']])
            if not rep['fresh']:
                return None
        db = self.manifest['databases'].get(ns)
        if not db or db.get('frozen_archive') or ns in FROZEN_NAMESPACES:
            return None
        src = Path(db['path'])
        if not src.is_file():
            return None
        from storage.sqlite import connect as _sqlite_connect
        sel = ', '.join('"%s"' % c for c in cols)
        q = 'SELECT %s FROM "%s" WHERE "%s" = ? LIMIT %d' % (sel, table, key_col, limit)
        conn = _sqlite_connect(src, read_only=True)
        try:
            rows = conn.execute(q, (key_value,)).fetchall()
        finally:
            conn.close()
        self._route_stats['sqlite_point'] += 1
        return [dict(zip(cols, [_jsonable(v) for v in row])) for row in rows]

    def _execute_rows(self, sql: str, params: Optional[Sequence] = None) -> List[Dict]:
        import time as _time
        validate_readonly_sql(sql)
        t0 = _time.perf_counter()
        routed = self._try_point_route(sql, params)
        if routed is not None:
            self._pending_events.append({'elapsed_s': _time.perf_counter() - t0,
                                         'route': 'sqlite_point'})
            return routed
        self._ensure_views(sql)
        self._route_stats['duckdb'] += 1
        rows = self.connect().sql(sql, params=list(params or [])).to_arrow_table().to_pylist()
        self._pending_events.append({'elapsed_s': _time.perf_counter() - t0,
                                     'route': 'duckdb'})
        return rows

    def _execute_arrow(self, sql: str, params: Optional[Sequence] = None):
        import time as _time
        validate_readonly_sql(sql)
        t0 = _time.perf_counter()
        self._ensure_views(sql)
        self._route_stats['duckdb'] += 1
        tbl = self.connect().sql(sql, params=list(params or [])).to_arrow_table()
        self._pending_events.append({'elapsed_s': _time.perf_counter() - t0,
                                     'route': 'duckdb'})
        return tbl

    def query(self, sql: str, params: Optional[Sequence] = None) -> List[Dict[str, Any]]:
        return [{k: _jsonable(v) for k, v in row.items()}
                for row in self._execute_rows(sql, params)]

    def query_tuples(self, sql: str, params: Optional[Sequence] = None) -> List[tuple]:
        """按 SELECT 列顺序返回 tuple 行, 便于迁移既有 sqlite3 消费端。"""
        cols = _select_columns(sql)
        rows = self._execute_rows(sql, params)
        if cols and len(rows) <= 1 and set(cols) == set(rows[0] if rows else []):
            return [tuple(row[c] for c in cols) for row in rows]
        tbl = self._execute_arrow(sql, params)
        return [tuple(row[c] for c in tbl.column_names) for row in tbl.to_pylist()]

    def query_one(self, sql: str, params: Optional[Sequence] = None) -> Optional[tuple]:
        """返回首行 tuple, 无结果返回 None。"""
        rows = self.query_tuples(sql, params)
        return rows[0] if rows else None

    def query_df(self, sql: str, params: Optional[Sequence] = None):
        return self._execute_arrow(sql, params).to_pandas()

    def query_arrow(self, sql: str, params: Optional[Sequence] = None):
        return self._execute_arrow(sql, params)

    def point(self, view: str, key: Dict[str, Any], *,
              columns: Optional[Sequence[str]] = None) -> List[Dict[str, Any]]:
        """显式按唯一键点查 (返回全部匹配行); 复合键直接走 DuckDB 惰性注册。"""
        _check_ident(view)
        cols = ', '.join('"%s"' % _check_ident(c) for c in columns) if columns else '*'
        cond = ' AND '.join('"%s"=?' % _check_ident(k) for k in key)
        sql = 'SELECT %s FROM %s WHERE %s' % (cols, view, cond)
        self._ensure_views(sql)
        self._route_stats['duckdb'] += 1
        rows = self.connect().sql(sql, params=list(key.values())).to_arrow_table().to_pylist()
        return [{k: _jsonable(v) for k, v in row.items()} for row in rows]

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

    def routing_stats(self) -> Dict[str, int]:
        return dict(self._route_stats)

    def registered_views(self) -> List[str]:
        return sorted(self._registered)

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


def _select_columns(sql: str) -> List[str]:
    m = re.match(r'^\s*SELECT\s+(.*?)\s+FROM\s+', _strip_literals(sql), re.I | re.S)
    if not m:
        return []
    raw = m.group(1).strip()
    if raw == '*':
        return []
    return [c.strip().strip('"') for c in raw.split(',')]


def open_full_lake(out_dir=None, **kwargs) -> FullLakeReader:
    return FullLakeReader(out_dir, **kwargs)

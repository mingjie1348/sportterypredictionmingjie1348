"""storage.lake.query — Parquet 湖仓只读查询门面 (阶段②)。

只暴露阶段① 已对账的 5 张表视图 (与 SQLite 表名一致), 通过 DuckDB 直接
扫描 data/lake/silver/ 下的 Parquet; 不打开 SQLite, 不写任何数据。

设计约束:
  - 只读: SQL 仅允许 SELECT/WITH/EXPLAIN/DESCRIBE/SHOW/SUMMARIZE 单语句,
    屏蔽 DDL/DML/COPY/ATTACH/扩展安装及直接文件读取函数, 只能访问注册视图。
  - 新鲜度: 默认按 manifest 校验全部 Parquet 文件 sha256 与源 SQLite sha256;
    源库已更新而湖仓未重导出时抛 LakeStale, 避免静默分析过期数据。
  - 零侵入: 不修改任何现有 SQLite 读路径; 调用方按需从 analysis/backtest 切入。

用法:
    from storage.lake.query import LakeReader
    with LakeReader() as lake:
        rows = lake.query("SELECT league, count(*) AS n FROM historical_matches GROUP BY 1")
        df = lake.query_df("SELECT * FROM team_xg WHERE match_date >= ?", ['2026-01-01'])
"""
from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from storage.lake.spec import CONTRACT_VERSION, MANIFEST_NAME, SILVER_REL, TABLES, parquet_glob

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_LAKE_DIR = ROOT / SILVER_REL
DEFAULT_DB_PATH = ROOT / 'predictions' / 'historical_odds.db'

_ALLOWED_HEAD = re.compile(r'^\s*(SELECT|WITH|EXPLAIN|DESCRIBE|DESC|SHOW|SUMMARIZE)\b', re.I)
_FORBIDDEN = re.compile(
    r'\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|TRUNCATE|REPLACE|MERGE|'
    r'COPY|ATTACH|DETACH|INSTALL|LOAD|EXPORT|IMPORT|CALL|SET|RESET|PRAGMA|'
    r'read_parquet|read_csv|read_json|read_ndjson|read_text|sqlite_scan|'
    r'postgres_scan|mysql_scan|duckdb|range|generate_series)\b', re.I)
_IDENT = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')
_ORDER_BY = re.compile(r'^([A-Za-z_][A-Za-z0-9_]*)\s*(ASC|DESC)?$', re.I)


class LakeError(RuntimeError):
    """湖仓不可用或校验失败。"""


class LakeUnavailable(LakeError):
    """duckdb 未安装或阶段① 导出产物不存在。"""


class LakeStale(LakeError):
    """湖仓与源 SQLite 不一致 (文件损坏或源库已更新)。"""


class LakeReadOnlyViolation(LakeError):
    """SQL 越出只读视图查询范围。"""


def _strip_literals(sql: str) -> str:
    """把字符串字面量与注释替换为空格, 保留标识符/关键字用于静态审查。"""
    out = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        # 单行注释
        if ch == '-' and i + 1 < n and sql[i + 1] == '-':
            j = sql.find('\n', i + 2)
            i = n if j < 0 else j + 1
            out.append(' ')
        # 块注释
        elif ch == '/' and i + 1 < n and sql[i + 1] == '*':
            j = sql.find('*/', i + 2)
            if j < 0:
                raise LakeReadOnlyViolation('未闭合的块注释')
            i = j + 2
            out.append(' ')
        # 单引号字符串 ('' 转义)
        elif ch == "'":
            i += 1
            while i < n:
                if sql[i] == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            out.append(' ')
        # 美元引用 $$...$$
        elif ch == '$' and i + 1 < n and sql[i + 1] == '$':
            j = sql.find('$$', i + 2)
            if j < 0:
                raise LakeReadOnlyViolation('未闭合的 $$ 字面量')
            i = j + 2
            out.append(' ')
        else:
            out.append(ch)
            i += 1
    return ''.join(out)


def validate_readonly_sql(sql: str) -> str:
    """校验只读单语句; 返回去注释/字面量后的 SQL 供 further 检查。"""
    if not isinstance(sql, str) or not sql.strip():
        raise LakeReadOnlyViolation('SQL 不能为空')
    clean = _strip_literals(sql)
    if not _ALLOWED_HEAD.match(clean):
        raise LakeReadOnlyViolation('仅允许 SELECT/WITH/EXPLAIN/DESCRIBE/SHOW/SUMMARIZE 查询')
    if clean.count(';') > 1 or (clean.count(';') == 1 and clean.strip()[-1] != ';'):
        raise LakeReadOnlyViolation('仅允许单条 SQL 语句')
    bad = _FORBIDDEN.search(clean)
    if bad:
        raise LakeReadOnlyViolation('禁止的关键字/函数: %s' % bad.group(0))
    return clean


def _check_ident(name: str) -> str:
    if not isinstance(name, str) or not _IDENT.match(name):
        raise ValueError('非法标识符: %r' % (name,))
    return name


def _jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, (float, Decimal)):
        f = float(value)
        return None if f != f or f in (float('inf'), float('-inf')) else f
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray)):
        return value.decode('utf-8', 'replace')
    return str(value)


class LakeReader:
    """只读湖仓访问器; 可上下文管理, 惰性建立 DuckDB 连接。"""

    def __init__(self, out_dir=None, *, db_path=None, verify: bool = True,
                 allow_stale: bool = False, threads: Optional[int] = None):
        self.out_dir = Path(out_dir) if out_dir else DEFAULT_LAKE_DIR
        self.db_path = Path(db_path) if db_path else DEFAULT_DB_PATH
        self.verify = verify
        self.allow_stale = allow_stale
        self.threads = threads
        self._manifest: Optional[Dict] = None
        self._conn = None

    # --- 清单与新鲜度 ---
    def _load_manifest(self) -> Dict:
        if self._manifest is None:
            from storage.lake.export import load_manifest
            m = load_manifest(self.out_dir)
            if m is None:
                raise LakeUnavailable('湖仓清单不存在: %s (请先运行 python scripts/lake.py)'
                                      % (self.out_dir / MANIFEST_NAME))
            if m.get('contract_version') != CONTRACT_VERSION:
                raise LakeError('湖仓契约版本不匹配: %s != %s'
                                % (m.get('contract_version'), CONTRACT_VERSION))
            self._manifest = m
        return self._manifest

    @property
    def manifest(self) -> Dict:
        return self._load_manifest()

    def verify_manifest(self) -> Dict:
        """按清单校验全部 Parquet 与源 SQLite 的 sha256, 返回清单。"""
        from storage.lake.export import sha256_file
        m = self._load_manifest()
        problems = []
        for name, entry in m['tables'].items():
            if name not in TABLES:
                problems.append('未登记的表: %s' % name)
                continue
            for f in entry['files']:
                p = self.out_dir / f['path']
                if not p.exists():
                    problems.append('%s: 缺文件 %s' % (name, f['path']))
                elif sha256_file(p) != f['sha256']:
                    problems.append('%s: 文件校验和不符 %s' % (name, f['path']))
        src_sha = m.get('source', {}).get('sha256')
        if src_sha and self.db_path.exists():
            now_sha = sha256_file(self.db_path)
            if now_sha != src_sha:
                problems.append('源 SQLite 已变化 (导出时 %s, 现在 %s); 请重跑 scripts/lake.py'
                                % (src_sha[:12], now_sha[:12]))
        if problems:
            if self.allow_stale:
                return m
            raise LakeStale('; '.join(problems))
        return m

    # --- 连接生命周期 ---
    def connect(self):
        if self._conn is not None:
            return self._conn
        try:
            import duckdb
        except ImportError as exc:
            raise LakeUnavailable('duckdb 未安装 (可选依赖): pip install duckdb') from exc
        m = self.verify_manifest() if self.verify else self._load_manifest()
        con = duckdb.connect(':memory:')
        try:
            # 禁用扩展自动安装/加载, 避免联外网; 只读性由 SQL 门面保证
            con.execute('SET autoinstall_known_extensions=false')
            con.execute('SET autoload_known_extensions=false')
            con.execute('SET enable_progress_bar=false')
            if self.threads:
                con.execute('SET threads=%d' % int(self.threads))
            for name in m['tables']:
                if name not in TABLES:
                    continue
                glob = parquet_glob(self.out_dir, name)
                con.execute("CREATE VIEW %s AS SELECT * FROM read_parquet('%s', "
                            "hive_partitioning=true)" % (name, glob))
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

    # --- 查询 API ---
    def _execute_arrow(self, sql: str, params: Optional[Sequence] = None):
        validate_readonly_sql(sql)
        con = self.connect()
        return con.sql(sql, params=list(params or [])).to_arrow_table()

    def query(self, sql: str, params: Optional[Sequence] = None) -> List[Dict[str, Any]]:
        """执行只读 SQL, 返回 JSON 安全的 [{列: 值}]。"""
        return [{k: _jsonable(v) for k, v in row.items()}
                for row in self._execute_arrow(sql, params).to_pylist()]

    def query_df(self, sql: str, params: Optional[Sequence] = None):
        """执行只读 SQL, 返回 pandas DataFrame。"""
        return self._execute_arrow(sql, params).to_pandas()

    def query_arrow(self, sql: str, params: Optional[Sequence] = None):
        """执行只读 SQL, 返回 pyarrow.Table (零 pandas 拷贝)。"""
        return self._execute_arrow(sql, params)

    def read_table(self, table: str, *, columns: Optional[Sequence[str]] = None,
                   where: Optional[str] = None, params: Optional[Sequence] = None,
                   order_by: Optional[str] = None, limit: Optional[int] = None
                   ) -> List[Dict[str, Any]]:
        """安全构造单表查询; 列名/排序键按 manifest 白名单校验。"""
        _check_ident(table)
        entry = self.manifest['tables'].get(table)
        if entry is None:
            raise ValueError('湖仓未登记的表: %s' % table)
        cols = list(columns) if columns else entry['columns']
        for c in cols:
            _check_ident(c)
            if c not in entry['columns']:
                raise ValueError('%s 无列 %s' % (table, c))
        sql = 'SELECT %s FROM %s' % (', '.join('"%s"' % c for c in cols), table)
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

    def count(self, table: str) -> int:
        _check_ident(table)
        return int(self.query('SELECT count(*) AS n FROM %s' % table)[0]['n'])

    def describe_table(self, table: str) -> Dict:
        _check_ident(table)
        entry = self.manifest['tables'].get(table)
        if entry is None:
            raise ValueError('湖仓未登记的表: %s' % table)
        return {
            'name': table,
            'rows': entry['rows'],
            'columns': entry['arrow_schema'],
            'partition': entry['partition'],
            'files': len(entry['files']),
            'size_bytes': entry['size_bytes'],
            'unique_key': entry['unique_key'],
            'date_range': {'min': self.min_date(table), 'max': self.max_date(table)}
            if entry['date_col'] in entry['columns'] else None,
        }

    def min_date(self, table: str):
        _check_ident(table)
        col = self.manifest['tables'][table]['date_col']
        row = self.query('SELECT min("%s") AS d FROM %s' % (col, table))[0]
        return row['d']

    def max_date(self, table: str):
        _check_ident(table)
        col = self.manifest['tables'][table]['date_col']
        row = self.query('SELECT max("%s") AS d FROM %s' % (col, table))[0]
        return row['d']

    def stats(self) -> Dict:
        """湖仓概况 (不取数, 仅清单 + 日期范围)。"""
        m = self.manifest
        return {
            'contract_version': m['contract_version'],
            'generated_at': m.get('generated_at'),
            'out_dir': str(self.out_dir),
            'source': m.get('source'),
            'normalizations': m.get('normalizations', []),
            'reconciliation': m.get('reconciliation'),
            'tables': {name: self.describe_table(name) for name in m['tables']},
        }


def open_lake(out_dir=None, **kwargs) -> LakeReader:
    """工厂函数, 返回未连接的 LakeReader (with 语句自动连接)。"""
    return LakeReader(out_dir, **kwargs)


def query_lake(sql: str, params: Optional[Sequence] = None, **kwargs) -> List[Dict[str, Any]]:
    """一次性只读查询快捷函数; 多次查询请用 with LakeReader() 复用连接。"""
    with open_lake(**kwargs) as lake:
        return lake.query(sql, params)

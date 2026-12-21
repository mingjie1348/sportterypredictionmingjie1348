"""storage.duckdb_analytics — 可选 OLAP 分析层 (DuckDB)。

定位: 与 portal.db (SQLite 正式主库) **并列**的只读分析层, 不改动主库职责、
迁移框架与统一访问门面的纯标准库属性。storage 包本身不导入本模块, 因此
`import storage` 依旧零第三方依赖; duckdb 只在真正做分析时延迟导入。

设计约束:
  - duckdb 为**可选依赖**: 未安装时 available() -> False, connect() 抛
    DuckDBUnavailable, CLI/流水线据此优雅降级, 绝不阻断门户构建与部署。
  - 不使用 sqlite_scanner 扩展 (需联网 INSTALL), 也不依赖 pandas/pyarrow:
    直接用 storage 门面从 portal.db 读出各表, 再以 DuckDB 原生
    CREATE TABLE + executemany 灌入内存库, 之后全部走 DuckDB 的 OLAP SQL。
  - 产物是结构化 JSON 快照 + 写回主库 analytics 表的一行, 不生成 HTML/PDF。

典型用法:
    from storage.duckdb_analytics import Analytics, available
    if available():
        a = Analytics()
        snap = a.summarize()          # 多维聚合
        a.export_snapshot()           # predictions/analytics_snapshot.json
        a.ingest_into_portal()        # UPSERT 到 portal.db.analytics
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from storage.json_store import atomic_write_json
from storage import migrations, schema
from storage.store import Store, get_store

# DuckDB 内存分析库要装载的 portal.db 表 (顺序无关, 视图依赖它们)
ANALYSIS_TABLES = (
    'batches', 'matches', 'verify_detail', 'verify_stats', 'v2_backtest', 'recheck',
)

# 快照文件名 (由集中式布局注册表解析)
SNAPSHOT_NAME = 'analytics_snapshot.json'

# 维度聚合: (输出键, v_joined 中的列/表达式, 中文标题)
DIMENSIONS = (
    ('by_league', 'league', '联赛'),
    ('by_had_dir', 'had_dir', '胜平负方向'),
    ('by_difficulty', 'difficulty_bucket', '难度分档'),
    ('by_dq', 'dq', '数据质量'),
)

_SQLITE_TO_DUCK = {
    'INTEGER': 'BIGINT', 'REAL': 'DOUBLE', 'TEXT': 'VARCHAR', 'BLOB': 'BLOB',
    'NUMERIC': 'DOUBLE', 'BOOLEAN': 'BOOLEAN',
}


class DuckDBUnavailable(RuntimeError):
    """duckdb 未安装或不可用时抛出, 调用方应降级而非中断。"""


def available() -> bool:
    """duckdb 是否可用 (不抛异常, 供流水线快速判断)。"""
    try:
        import duckdb  # noqa: F401
    except ImportError:
        return False
    return True


def engine_version() -> Optional[str]:
    """返回 duckdb 版本; 不可用返回 None。"""
    try:
        import duckdb
    except ImportError:
        return None
    return duckdb.__version__


def _require_duckdb():
    try:
        import duckdb
    except ImportError as exc:  # pragma: no cover - 取决于环境
        raise DuckDBUnavailable(
            'duckdb 未安装 (可选依赖): pip install duckdb; 分析层将跳过, 门户照常构建') from exc
    return duckdb


def _jsonable(value):
    """把 DuckDB/SQLite 返回值规整成 JSON 可序列化的原生值。"""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return None if value != value else value  # NaN -> None
    if isinstance(value, (bytes, bytearray)):
        return value.decode('utf-8', 'replace')
    return str(value)


def _rows(conn, sql: str, params=None) -> List[Dict[str, Any]]:
    """执行 DuckDB 查询, 返回 [{列名: 值}]。"""
    cur = conn.execute(sql, list(params or []))
    cols = [d[0] for d in cur.description]
    return [{c: _jsonable(v) for c, v in zip(cols, row)} for row in cur.fetchall()]


# ---------------------------------------------------------------------------
# 灌数: portal.db (SQLite) → DuckDB 内存库
# ---------------------------------------------------------------------------

def _sqlite_columns(conn: sqlite3.Connection, table: str) -> List[tuple]:
    return [(r[1], _SQLITE_TO_DUCK.get((r[2] or '').upper(), 'VARCHAR'))
            for r in conn.execute(f'PRAGMA table_info({table})')]


def _load_table(duck_conn, sqlite_conn, table: str) -> int:
    """把一张 SQLite 表原样搬进 DuckDB 内存库, 返回行数。"""
    spec = _sqlite_columns(sqlite_conn, table)
    if not spec:
        return 0
    cols = ', '.join(f'{name} {dtype}' for name, dtype in spec)
    duck_conn.execute(f'CREATE TABLE {table} ({cols})')
    names = [s[0] for s in spec]
    sql_sel = f'SELECT {", ".join(names)} FROM {table}'
    rows = sqlite_conn.execute(sql_sel).fetchall()
    if rows:
        placeholders = ', '.join(['?'] * len(names))
        duck_conn.executemany(
            f'INSERT INTO {table} VALUES ({placeholders})', rows)
    return len(rows)


_JOINED_VIEW = '''CREATE VIEW v_joined AS
SELECT b.id AS batch_id, b.file AS pred_file, b.match_date AS batch_date,
       m.no, m.league, m.had_dir, m.conf, m.dq, m.difficulty, m.agreement,
       m.kelly_ev, m.had_p, m.main_dir,
       v.had_hit, v.hhad_hit, v.score_hit, v.roi, v.rps,
       v.verify_date, v.had_result, v.hhad_result, v.total_goals,
       CASE WHEN m.difficulty IS NULL THEN '未标注'
            WHEN m.difficulty < 0.4 THEN '低 (<0.4)'
            WHEN m.difficulty < 0.7 THEN '中 (0.4-0.7)'
            ELSE '高 (>=0.7)' END AS difficulty_bucket
FROM matches m
JOIN batches b ON b.id = m.batch_id
JOIN verify_detail v ON v.pred_file = b.file AND v.match_key = m.no'''

# 命中率/收益的公共聚合片段 (DuckDB: avg 忽略 NULL, FILTER 子句)
_AGG = '''count(*) AS n,
  round(100.0 * avg(CASE WHEN had_hit IS NULL THEN NULL WHEN had_hit >= 1 THEN 1.0 ELSE 0.0 END), 1) AS had_rate,
  round(100.0 * avg(CASE WHEN hhad_hit IS NULL THEN NULL WHEN hhad_hit >= 1 THEN 1.0 ELSE 0.0 END), 1) AS hhad_rate,
  round(100.0 * avg(CASE WHEN score_hit IS NULL THEN NULL WHEN score_hit >= 1 THEN 1.0 ELSE 0.0 END), 1) AS score_rate,
  round(avg(roi), 2) AS avg_roi,
  round(avg(rps), 4) AS avg_rps'''


class Analytics:
    """DuckDB 可选分析层; 只读 portal.db, 产出聚合快照并可写回主库。"""

    def __init__(self, store: Optional[Store] = None):
        self.store = store or get_store()
        self.layout = self.store.layout

    @property
    def snapshot_path(self):
        return self.layout.predictions / SNAPSHOT_NAME

    # --- 连接与装载 ---
    def connect(self, db_path=None):
        """创建已灌入 portal.db 全部表的 DuckDB 内存连接。

        调用方负责 close()。duckdb 缺失时抛 DuckDBUnavailable。
        """
        duckdb = _require_duckdb()
        db_path = db_path or self.layout.primary_db
        if not db_path.is_file():
            raise DuckDBUnavailable(f'统一主库不存在: {db_path} (请先运行 portal 建库步骤)')
        duck_conn = duckdb.connect(':memory:')
        try:
            src = self.store.connect(db_path, read_only=True)
            try:
                for table in ANALYSIS_TABLES:
                    if _sqlite_columns(src, table):
                        _load_table(duck_conn, src, table)
            finally:
                src.close()
            duck_conn.execute(_JOINED_VIEW)
        except Exception:
            duck_conn.close()
            raise
        return duck_conn

    def query(self, sql: str, db_path=None) -> List[Dict[str, Any]]:
        """在分析库上执行任意只读 SQL (CLI --query 用)。"""
        conn = self.connect(db_path)
        try:
            return _rows(conn, sql)
        finally:
            conn.close()

    # --- 聚合 ---
    def summarize(self, db_path=None) -> Dict[str, Any]:
        """跑全部 OLAP 聚合, 返回可序列化快照 dict。"""
        conn = self.connect(db_path)
        try:
            present = {r[0] for r in conn.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema='main'").fetchall()}
            counts = {t: conn.execute(f'SELECT count(*) FROM {t}').fetchone()[0]
                      for t in ANALYSIS_TABLES if t in present}
            overview = _rows(conn, f'SELECT {_AGG} FROM v_joined')
            ov = overview[0] if overview else {}
            totals = _rows(
                conn, 'SELECT (SELECT count(*) FROM batches) AS batches, '
                      '(SELECT count(*) FROM matches) AS matches, '
                      '(SELECT count(*) FROM verify_detail) AS verify_detail')[0]

            dims: Dict[str, Any] = {}
            for key, col, label in DIMENSIONS:
                rows = _rows(
                    conn,
                    f"SELECT coalesce(cast({col} as varchar), '未知') AS dim, {_AGG} "
                    f'FROM v_joined GROUP BY 1 ORDER BY n DESC, dim LIMIT 20')
                dims[key] = {'label': label, 'dimension': col, 'rows': rows}

            trend = _rows(
                conn,
                f"SELECT coalesce(verify_date, '未知') AS date, {_AGG} "
                'FROM v_joined GROUP BY 1 ORDER BY date DESC LIMIT 30')

            # 窗口函数示例: 相对整体命中率的偏离 (DuckDB OLAP 表达力)
            calibration = _rows(
                conn,
                'SELECT difficulty_bucket AS dim, count(*) AS n, '
                'round(100.0 * avg(CASE WHEN had_hit >= 1 THEN 1.0 ELSE 0.0 END), 1) AS had_rate, '
                'round(avg(agreement), 3) AS avg_agreement '
                'FROM v_joined GROUP BY 1 ORDER BY 1')

            stats_trend = _rows(
                conn,
                'SELECT verify_date AS date, has_pred, had_rate, hhad_rate, roi, rps, brier '
                'FROM verify_stats ORDER BY verify_date DESC LIMIT 30')
        finally:
            conn.close()

        return {
            'available': True,
            'engine': f'duckdb {engine_version()}',
            'source': self.layout.primary_db.name,
            'generated_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
            'tables': counts,
            'totals': totals,
            'overview': ov,
            'dimensions': dims,
            'trend': trend,
            'calibration': calibration,
            'stats_trend': stats_trend,
        }

    # --- 产物: 快照 + 写回主库 ---
    def export_snapshot(self, snapshot=None, db_path=None) -> Dict[str, Any]:
        """计算聚合并原子写出 analytics_snapshot.json, 返回快照 dict。"""
        snapshot = snapshot or self.summarize(db_path)
        self.snapshot_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(self.snapshot_path, snapshot, ensure_ascii=False)
        return snapshot

    def ingest_into_portal(self, snapshot=None, db_path=None) -> int:
        """把聚合快照 UPSERT 到 portal.db.analytics 表, 返回写入行数 (0/1)。

        先跑一遍迁移 (旧库可自愈到 v3), 再写单行 JSON; 主库其余数据不变。
        """
        snapshot = snapshot or self.summarize(db_path)
        db_path = db_path or self.layout.primary_db
        if not db_path.is_file():
            return 0
        conn = self.store.connect(db_path)
        try:
            migrations.migrate(conn, schema.PORTAL_MIGRATIONS, domain=schema.PORTAL_DOMAIN)
            conn.execute(
                'INSERT INTO analytics(key, payload, generated_at) VALUES(?,?,?) '
                'ON CONFLICT(key) DO UPDATE SET payload=excluded.payload, '
                'generated_at=excluded.generated_at',
                ('snapshot', json.dumps(snapshot, ensure_ascii=False),
                 snapshot.get('generated_at') or ''))
            conn.commit()
            return 1
        finally:
            conn.close()

    def run(self, db_path=None) -> Dict[str, Any]:
        """流水线一步到位: 聚合 → 导出快照 → 写回主库。"""
        snapshot = self.export_snapshot(db_path=db_path)
        self.ingest_into_portal(snapshot, db_path=db_path)
        return snapshot

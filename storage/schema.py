"""storage.schema — 集中式 schema 目录 (统一存储基础的结构真相源)。

重新设计存储基础后, portal.db 的表结构不再内联在 scripts/portal_db.py, 而是
在此集中声明, 并纳入 storage.migrations 的事务化/校验和迁移框架:
  - PORTAL_MIGRATIONS: 供 migrate() 应用的版本化迁移 (domain='portal')
  - PORTAL_TABLES    : 有序表名 → 中文描述 (供门户「数据库档案」区)
  - PORTAL_SCHEMA    : 等价的可执行 DDL 脚本 (供需要 executescript 的场景)

portal.db 作为项目正式主库, 其建库与其它业务库一样走 storage.migrations.migrate,
获得 schema_migrations 台账、checksum 指纹与 user_version 一致性保证。
"""
from __future__ import annotations

from collections import OrderedDict

from storage.migrations import Migration

# 迁移域标识 (migrate(domain=...))
PORTAL_DOMAIN = 'portal'

# 核心表 DDL (单条语句, 供 Migration.statements 顺序 execute)
# 注意: v1 DDL 为历史不可变迁移, 保留当时列定义以维持 checksum;
#       v6 `retire_roi_kelly_four_tier` 负责删除退役列, 新库经 v1→v6 后为最终干净结构。
_CREATE_STATEMENTS = (
    '''CREATE TABLE IF NOT EXISTS meta(
      key TEXT PRIMARY KEY, value TEXT
    )''',
    '''CREATE TABLE IF NOT EXISTS batches(
      id TEXT PRIMARY KEY, file TEXT, saved_at TEXT, match_date TEXT, dates TEXT,
      n_matches INTEGER, n_leagues INTEGER, n_singles INTEGER
    )''',
    '''CREATE TABLE IF NOT EXISTS matches(
      batch_id TEXT NOT NULL, no TEXT NOT NULL, league TEXT, home TEXT, away TEXT,
      match_time TEXT, match_date TEXT,
      had_dir TEXT, had_odds REAL, had_p TEXT, conf TEXT,
      hhad_dir TEXT, hhad_handicap REAL, hhad_p TEXT,
      top3 TEXT, wdl TEXT, main_dir TEXT, total_expected REAL, ou TEXT,
      kelly_ev REAL, agreement REAL, difficulty REAL, dq TEXT,
      PRIMARY KEY(batch_id, no)
    )''',
    '''CREATE TABLE IF NOT EXISTS verify_detail(
      pred_file TEXT NOT NULL, match_key TEXT NOT NULL, verify_date TEXT, match_date TEXT,
      had_result TEXT, hhad_result TEXT, home_score REAL, away_score REAL,
      had_hit REAL, hhad_hit REAL, score_hit REAL, roi REAL, rps REAL,
      guide_hit REAL, primary_hit REAL, goal_line TEXT, total_goals REAL,
      PRIMARY KEY(pred_file, match_key)
    )''',
    '''CREATE TABLE IF NOT EXISTS verify_stats(
      verify_date TEXT PRIMARY KEY, total INTEGER, has_pred INTEGER,
      had_rate REAL, hhad_rate REAL, roi REAL, rps REAL,
      guide_rate REAL, primary_rate REAL, brier REAL
    )''',
    '''CREATE TABLE IF NOT EXISTS v2_backtest(
      market TEXT PRIMARY KEY, n INTEGER, verdict TEXT, gate_passed INTEGER, scores TEXT
    )''',
    '''CREATE TABLE IF NOT EXISTS recheck(
      label TEXT PRIMARY KEY, ok INTEGER, elapsed_s REAL
    )''',
)

_INDEX_STATEMENTS = (
    'CREATE INDEX IF NOT EXISTS idx_matches_batch ON matches(batch_id)',
    'CREATE INDEX IF NOT EXISTS idx_verify_pred ON verify_detail(pred_file)',
)

# v3: DuckDB 可选 OLAP 分析层的聚合快照 (单行 JSON, 由 scripts/analytics.py 写入)。
# 主库仍是 SQLite; 分析层只读主库, 结果回写此表供门户展示, 不改变主库职责。
_ANALYTICS_STATEMENTS = (
    '''CREATE TABLE IF NOT EXISTS analytics(
      key TEXT PRIMARY KEY, payload TEXT, generated_at TEXT
    )''',
)

# v4: 初赔信号与庄家意图 (来自 pred_*.json 的 results[key].initial /
# bookmaker_intent / market_gl_source), 供门户卡片展示初赔→即时与意图档位。
_SIGNAL_STATEMENTS = (
    'ALTER TABLE matches ADD COLUMN initial TEXT',
    'ALTER TABLE matches ADD COLUMN intent TEXT',
    'ALTER TABLE matches ADD COLUMN market_gl_source TEXT',
)

# v5: 让球胜平负星级 (HHAD.conf, SWOT 融合前口径), 供门户与 HAD 星级并列展示
_HHAD_STAR_STATEMENTS = (
    'ALTER TABLE matches ADD COLUMN hhad_conf TEXT',
)


def _drop_columns_if_exists(conn, table_columns):
    """幂等删除已退役列 (SQLite 3.35+ ALTER TABLE DROP COLUMN)。"""
    for table, columns in table_columns.items():
        existing = {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}
        for column in columns:
            if column in existing:
                conn.execute(f'ALTER TABLE "{table}" DROP COLUMN "{column}"')


# v6: ROI/Kelly/旧四档彻底退役, 删除对应列
_RETIRE_BETTING_METRICS = (
    ('matches', ('kelly_ev',)),
    ('verify_detail', ('roi', 'guide_hit')),
    ('verify_stats', ('roi', 'guide_rate')),
)


def _retire_roi_kelly_four_tier(conn):
    _drop_columns_if_exists(conn, dict(_RETIRE_BETTING_METRICS))


# 版本化迁移 (连续版本号; 校验和由 Migration.checksum 计算)
PORTAL_MIGRATIONS = (
    Migration(version=1, name='portal_core', statements=_CREATE_STATEMENTS),
    Migration(version=2, name='portal_indexes', statements=_INDEX_STATEMENTS),
    Migration(version=3, name='portal_analytics', statements=_ANALYTICS_STATEMENTS),
    Migration(version=4, name='portal_match_signals', statements=_SIGNAL_STATEMENTS),
    Migration(version=5, name='portal_hhad_star', statements=_HHAD_STAR_STATEMENTS),
    Migration(version=6, name='retire_roi_kelly_four_tier',
              apply=_retire_roi_kelly_four_tier,
              fingerprint='portal.retire_roi_kelly_four_tier.v6'),
)

PORTAL_SCHEMA_VERSION = max(m.version for m in PORTAL_MIGRATIONS)

# 等价可执行脚本 (不含 schema_migrations; 仅用于离线/调试 executescript)
PORTAL_SCHEMA = (';\n'.join(list(_CREATE_STATEMENTS) + list(_INDEX_STATEMENTS)
                            + list(_ANALYTICS_STATEMENTS) + list(_SIGNAL_STATEMENTS)
                            + list(_HHAD_STAR_STATEMENTS)) + ';\n')

# 有序表名 → 中文描述 (门户数据库档案区的数据来源)
PORTAL_TABLES = OrderedDict([
    ('batches', '预测批次主表'),
    ('matches', '全量场次预测明细'),
    ('verify_detail', '逐场验证命中明细'),
    ('verify_stats', '每日验证统计趋势'),
    ('v2_backtest', 'V2 时间外回测结果'),
    ('recheck', '定期复查四步结论'),
    ('analytics', 'DuckDB 多维聚合快照'),
])

# 存储分层说明 (门户展示统一存储基础的层次)
STORAGE_LAYERS = OrderedDict([
    ('primary', '正式主库 portal.db'),
    ('secondary', '业务域原始库'),
    ('portal_sources', '已入库结构化源'),
    ('prediction_files', '预测批次 pred_*.json'),
    ('state_files', '运行时状态/标定'),
])


def portal_migrations():
    """返回 portal 域迁移元组 (供 migrate() 使用)。"""
    return PORTAL_MIGRATIONS


def table_descriptions():
    """返回表名→描述 的普通 dict (JSON 可序列化)。"""
    return dict(PORTAL_TABLES)

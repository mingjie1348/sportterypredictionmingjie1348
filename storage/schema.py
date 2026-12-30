"""storage.schema — 集中式 schema 目录 (统一存储基础的结构真相源)。

重新设计存储基础后, portal.db 的表结构不再内联在 scripts/portal_db.py, 而是
在此集中声明, 并纳入 storage.migrations 的事务化/校验和迁移框架:
  - PORTAL_MIGRATIONS: 供 migrate() 应用的版本化迁移 (domain='portal')
  - PORTAL_TABLES    : 有序表名 → 中文描述 (供门户「数据库档案」区)
  - PORTAL_SCHEMA    : 等价的可执行 DDL 脚本 (供需要 executescript 的场景)

portal.db 作为项目正式主库, 其建库与其它业务库一样走 storage.migrations.migrate,
获得 schema_migrations 台账、checksum 指纹与 user_version 一致性保证。

验证表单一真相源（A5 物理收敛，禁止双写漂移）：
  - regression.db::verify_history / verify_stats = 唯一验证权威（v215_verify.py 唯一写入）
  - portal.db 不再保留 verify_detail / verify_stats 副本表（v6 物理删除）
  - 门户读模型直接消费权威导出的 verify_details_snapshot.json /
    verify_stats_snapshot.json；DuckDB 分析层直接读 regression 命名空间 Parquet。
"""
from __future__ import annotations

from collections import OrderedDict

from storage.migrations import Migration

# 机器可读的验证表角色契约 (A5: 唯一权威 + 门户无副本表)
VERIFICATION_TABLE_ROLES: dict[str, str] = {
    'regression.db.verify_history': 'authoritative',
    'regression.db.verify_stats': 'authoritative',
    'portal.db.verification_tables': 'removed',
}

# 迁移域标识 (migrate(domain=...))
PORTAL_DOMAIN = 'portal'

# 核心表 DDL (单条语句, 供 Migration.statements 顺序 execute)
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
      agreement REAL, difficulty REAL, dq TEXT,
      PRIMARY KEY(batch_id, no)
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


# v6: A5 物理收敛 — 删除 portal.db 中重复的验证副本表, 权威唯一在 regression.db
_VERIFY_DEDUP_STATEMENTS = (
    'DROP TABLE IF EXISTS verify_detail',
    'DROP TABLE IF EXISTS verify_stats',
)

# v7: 半全场 (HAFU) 预测字段 (来自 pred_*.json 的 results[key].half_full),
# 与 regression.db.verify_history 的半场比分/半全场赛果在页面 payload 中同源呈现
_HAFU_STATEMENTS = (
    'ALTER TABLE matches ADD COLUMN hf_main TEXT',
    'ALTER TABLE matches ADD COLUMN hf_top3 TEXT',
    'ALTER TABLE matches ADD COLUMN hf_market_used INTEGER',
    'ALTER TABLE matches ADD COLUMN hf_transition_used INTEGER',
    'ALTER TABLE matches ADD COLUMN hf_ht_ratio_source TEXT',
)

# v8: 总进球 (TTG) 主推档位列 (来自 pred_*.json results[key].total_goals.main),
# 替代仅表示盘口二元方向的 ou 列作为页面主展示与筛选口径
_TG_MAIN_STATEMENTS = (
    'ALTER TABLE matches ADD COLUMN tg_main TEXT',
)

# v9: 比分只展示推荐概率最高的 1 组及其概率 (来自 score.top3 最高概率项)
_SCORE_TOP1_STATEMENTS = (
    'ALTER TABLE matches ADD COLUMN score_main TEXT',
    'ALTER TABLE matches ADD COLUMN score_prob REAL',
)

# v10: 总进球各档概率 (来自 total_goals.main / top3 与 prob_state.plays.total_goals.probs),
# 与 tg_main 档位一一对应, 供页面主推球与 0~7+ 各档球同步展示概率
_TG_PROB_STATEMENTS = (
    'ALTER TABLE matches ADD COLUMN tg_prob REAL',
    'ALTER TABLE matches ADD COLUMN tg_top3 TEXT',
    'ALTER TABLE matches ADD COLUMN tg_probs TEXT',
)

# v11: 比分 Top3 排名与概率 (来自 score.top3, 与 hf_top3 同格式, 供详情区与半全场预测同构展示)
_SCORE_TOP3_STATEMENTS = (
    'ALTER TABLE matches ADD COLUMN score_top3 TEXT',
)

# v12: 半全场预测块的 λ 重校准提示 (来自 half_full.recalibrated / lam_calibration.recalibrated)
_HF_RECALIBRATED_STATEMENTS = (
    'ALTER TABLE matches ADD COLUMN hf_recalibrated INTEGER',
)

# 版本化迁移 (连续版本号; 校验和由 Migration.checksum 计算)
PORTAL_MIGRATIONS = (
    Migration(version=1, name='portal_core', statements=_CREATE_STATEMENTS),
    Migration(version=2, name='portal_indexes', statements=_INDEX_STATEMENTS),
    Migration(version=3, name='portal_analytics', statements=_ANALYTICS_STATEMENTS),
    Migration(version=4, name='portal_match_signals', statements=_SIGNAL_STATEMENTS),
    Migration(version=5, name='portal_hhad_star', statements=_HHAD_STAR_STATEMENTS),
    Migration(version=6, name='portal_verify_single_source', statements=_VERIFY_DEDUP_STATEMENTS),
    Migration(version=7, name='portal_hafu', statements=_HAFU_STATEMENTS),
    Migration(version=8, name='portal_tg_main', statements=_TG_MAIN_STATEMENTS),
    Migration(version=9, name='portal_score_top1', statements=_SCORE_TOP1_STATEMENTS),
    Migration(version=10, name='portal_tg_prob', statements=_TG_PROB_STATEMENTS),
    Migration(version=11, name='portal_score_top3', statements=_SCORE_TOP3_STATEMENTS),
    Migration(version=12, name='portal_hf_recalibrated', statements=_HF_RECALIBRATED_STATEMENTS),
)

PORTAL_SCHEMA_VERSION = max(m.version for m in PORTAL_MIGRATIONS)

# 等价可执行脚本 (不含 schema_migrations; 仅用于离线/调试 executescript)
PORTAL_SCHEMA = (';\n'.join(list(_CREATE_STATEMENTS) + list(_INDEX_STATEMENTS)
                            + list(_ANALYTICS_STATEMENTS) + list(_SIGNAL_STATEMENTS)
                            + list(_HHAD_STAR_STATEMENTS)
                            + list(_VERIFY_DEDUP_STATEMENTS)
                            + list(_HAFU_STATEMENTS)
                            + list(_TG_MAIN_STATEMENTS)
                            + list(_SCORE_TOP1_STATEMENTS)
                            + list(_TG_PROB_STATEMENTS)
                            + list(_SCORE_TOP3_STATEMENTS)) + ';\n')

# 有序表名 → 中文描述 (门户数据库档案区的数据来源)
PORTAL_TABLES = OrderedDict([
    ('batches', '预测批次主表'),
    ('matches', '全量场次预测明细'),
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

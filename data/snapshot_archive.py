"""data.snapshot_archive — 星级与票单结构的运行快照归档 + diff

目标: 每次预测运行后, 能直接回答"这次改动有没有连带改变星级分布和出票结构"。

设计:
  - 只新增 snapshot_runs / star_snapshots / ticket_snapshots 三张表,
    绝不 UPDATE/覆盖 pred_snapshots 的任何生产行。
  - 星级与星级输入只取预测文件中已落盘的结果 (build_markets / build_star_inputs),
    缺失一律 None, 不用 0/均值/估算兜底; HAD 按归档阶段标注, HHAD 始终 pre_swot,
    TTG/CRS/HAFU 等玩法无星级, stars 与 stars_caliber 均为 NULL。
  - 票单结构复用生产同一路径 (build_candidates + build_all_bets), 成员/串型/
    赔率连乘全部来自预测文件, 不另立规则, 不动 2/3/5 串关结构; 不含金额字段。
  - run_id 由批次身份决定 (文件名|saved_at|mode|update_count|engine_version|比赛日集合),
    同一批次重复归档幂等; 文件重跑 (saved_at 变化) 视为新运行。

diff 口径:
  - 星级: 键 (match_date, match_key, market); 数值比较 (0.5 星步进),
    升/降/不变; 任一侧为 NULL → 不可比(None), 不计入升/降/不变, 不填充。
  - 星级口径 (stars_caliber): 每条归档星级都记录其来源阶段,
    pre_swot = SWOT 融合前, post_swot = SWOT 融合后, unknown = 无法证明。
    一次 diff 只接受一种口径, 口径不符/缺失的行记 caliber_na, 不参与升降;
    --caliber 的 file/pred 为历史别名 (file→post_swot, pred→pre_swot)。
  - 票单: 槽位配对 —— 单关按成员身份, 主串/容错按 kind, 高赔按 kind+special_market;
    成员键 (match_date, match_key, market, option); 总赔率差>1e-4、注额差>0.001 记为变化。
  - 票单来源口径 (ticket_caliber): 选场读 HAD.conf/HHAD.conf, 归档时记录该次运行
    实际使用的是哪个时点 —— 生产内存归档为 pre_swot; 常规文件归档为 mixed
    (HAD 已 SWOT 融合, HHAD 未融合); 无法判定为 unknown。diff 前先校验两侧
    口径: 不一致 (含 unknown) 时 tickets.comparable=False, 只列槽位不判"变化"。

DB 与 pred_snapshots.db 同库 (data.pred_log.db_path), 便于与生产快照联合查询。
"""
import glob
import hashlib
import json
import os
from datetime import datetime

from storage import sqlite as sqlite_store
from storage.migrations import Migration, migrate
from storage.sqlite import transaction
from data.pred_log import (db_path, build_markets, build_star_inputs, _stars,
                           STARS_CALIBER_PRE_SWOT, STARS_CALIBER_POST_SWOT,
                           STARS_CALIBER_UNKNOWN)
from engine.bet_decision import build_candidates, build_all_bets
from engine.formatting import format_odds_display

# --caliber 历史别名 → 库内口径; 新增口径一律用库内词
_CALIBER_ALIASES = {'file': STARS_CALIBER_POST_SWOT, 'pred': STARS_CALIBER_PRE_SWOT}
_DIFF_CALIBERS = (STARS_CALIBER_PRE_SWOT, STARS_CALIBER_POST_SWOT)

# 票单来源口径: 选场读 HAD.conf / HHAD.conf, 两者时点可能不同。
#   pre_swot  = 两处都是 SWOT 前 (生产内存归档)
#   mixed     = HAD 已融合 (post_swot) + HHAD 未融合 (pre_swot) (常规文件归档)
#   post_swot = 显式声明两处都是融合后 (一般不用)
#   unknown   = 无法判定
TICKET_CALIBER_PRE_SWOT = STARS_CALIBER_PRE_SWOT
TICKET_CALIBER_POST_SWOT = STARS_CALIBER_POST_SWOT
TICKET_CALIBER_MIXED = 'mixed'
TICKET_CALIBER_UNKNOWN = STARS_CALIBER_UNKNOWN
TICKET_CALIBERS = (TICKET_CALIBER_PRE_SWOT, TICKET_CALIBER_POST_SWOT,
                   TICKET_CALIBER_MIXED, TICKET_CALIBER_UNKNOWN)


def normalize_caliber(caliber):
    """--caliber 输入 → 库内口径词 (file→post_swot, pred→pre_swot)"""
    c = _CALIBER_ALIASES.get(caliber, caliber)
    if c not in _DIFF_CALIBERS:
        raise ValueError(f'未知/不可比对星级口径: {caliber!r} '
                         f'(可选 {STARS_CALIBER_PRE_SWOT}/{STARS_CALIBER_POST_SWOT}, '
                         f'别名 file/pred)')
    return c

_SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshot_runs(
    run_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,        -- 批次自身时间 (预测文件 saved_at)
    archived_at TEXT NOT NULL,       -- 归档时间
    label TEXT,                      -- 可选变体标签 (如 baseline / draw-cover)
    source_type TEXT NOT NULL,       -- pred_file / pred_data
    source_path TEXT,                -- 预测文件路径 (可回溯批次)
    source_sha1 TEXT,                -- 文件或内存载荷内容 sha1 (内容变更可识别)
    engine_version TEXT,
    mode TEXT,                       -- predict / update
    update_count INTEGER,
    match_dates TEXT,                -- JSON 列表 (本批次覆盖的比赛日)
    match_count INTEGER,
    stars_caliber TEXT,              -- 本运行星级口径 (pre_swot/post_swot/unknown)
    ticket_caliber TEXT,             -- 本运行票单来源口径 (pre_swot/post_swot/mixed/unknown)
    note TEXT
)
"""

_STAR_SCHEMA = """
CREATE TABLE IF NOT EXISTS star_snapshots(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    match_date TEXT,
    match_key TEXT NOT NULL,
    league TEXT,
    home TEXT,
    away TEXT,
    market TEXT NOT NULL,
    stars REAL,                      -- 0.5 星步进; 生产无星级或未开盘时 NULL
    stars_text TEXT,                 -- 原始星级文本 (如 ★★★½ / —)
    stars_source TEXT,               -- HAD.conf / HHAD.conf / none_by_design
    stars_caliber TEXT,              -- 口径: pre_swot/post_swot/unknown (无星级为 NULL)
    star_inputs TEXT,                -- 复算星级输入 JSON (仅 HAD/HHAD)
    pick TEXT,
    pick_p REAL,
    pick_odds REAL,
    engine_version TEXT,
    created_at TEXT,                 -- 归档时间
    UNIQUE(run_id, match_key, market)
)
"""

_ROW_SCHEMA = """
CREATE TABLE IF NOT EXISTS pred_row_archive(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    match_date TEXT,
    match_key TEXT NOT NULL,
    market TEXT NOT NULL,
    probs TEXT,                    -- 冻结的生产概率 JSON (仅 bind_status=bound)
    pick TEXT,
    pick_p REAL,
    pick_odds REAL,
    stars REAL,
    stars_caliber TEXT,            -- 冻结行的星级口径 (随 pred_snapshots 一起冻结)
    probs_caliber TEXT,            -- 冻结行的概率口径 (随 pred_snapshots 一起冻结)
    engine_version TEXT,
    row_created_at TEXT,           -- 冻结时 pred_snapshots.created_at
    bound_at TEXT,
    input_sha1 TEXT,               -- 本批次该场输入指纹 (概率/盘口/模型前置)
    bind_status TEXT NOT NULL,     -- bound / db_overwritten / other_batch / no_db_row
    bind_note TEXT,
    UNIQUE(run_id, match_date, match_key, market)
)
"""

_TICKET_SCHEMA = """
CREATE TABLE IF NOT EXISTS ticket_snapshots(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    ticket_key TEXT NOT NULL,        -- 结构内容哈希 (成员+串型)
    kind TEXT,                       -- single / main / coverage / special
    bet_type TEXT,                   -- 单关 / 3串1 / 3串3 / 4串5 ...
    special_market TEXT,             -- 高赔玩法: 总进球 / 半全场 / 比分
    legs INTEGER,
    n_bets INTEGER,
    total_odds REAL,
    members_json TEXT,               -- [{match_date,key,market,option,odds,conf,prob,star_score}]
    ticket_caliber TEXT,             -- 该票构建时的来源口径 (pre_swot/post_swot/mixed/unknown)
    created_at TEXT,
    UNIQUE(run_id, ticket_key)
)
"""


def _ensure_column(conn, table, column, decl):
    cols = {r[1] for r in conn.execute(f'PRAGMA table_info({table})')}
    if column not in cols:
        conn.execute(f'ALTER TABLE {table} ADD COLUMN {column} {decl}')
        return True
    return False


def _migrate_archive(conn):
    _ensure_column(conn, 'snapshot_runs', 'binding_summary', 'TEXT')
    _ensure_column(conn, 'snapshot_runs', 'stars_caliber', 'TEXT')
    _ensure_column(conn, 'snapshot_runs', 'ticket_caliber', 'TEXT')
    _ensure_column(conn, 'star_snapshots', 'stars_caliber', 'TEXT')
    _ensure_column(conn, 'pred_row_archive', 'stars_caliber', 'TEXT')
    _ensure_column(conn, 'pred_row_archive', 'probs_caliber', 'TEXT')
    _ensure_column(conn, 'ticket_snapshots', 'ticket_caliber', 'TEXT')
    # 回填只对"有星级但无口径"的存量行生效; 新写入必带口径, 不会命中
    conn.execute("UPDATE star_snapshots SET stars_caliber=? "
                 "WHERE stars IS NOT NULL AND stars_caliber IS NULL",
                 (STARS_CALIBER_UNKNOWN,))
    # 冻结行是 bind_run_rows 从 pred_snapshots 复制而来; bound 行必然来自
    # 该批次的生产写入 (log_pred_snapshots 先于 SWOT) → pre_swot
    conn.execute("UPDATE pred_row_archive SET stars_caliber=? "
                 "WHERE bind_status='bound' AND stars IS NOT NULL "
                 "AND stars_caliber IS NULL", (STARS_CALIBER_PRE_SWOT,))
    conn.execute("UPDATE pred_row_archive SET stars_caliber=? "
                 "WHERE stars IS NOT NULL AND stars_caliber IS NULL",
                 (STARS_CALIBER_UNKNOWN,))
    conn.execute("UPDATE pred_row_archive SET probs_caliber=? "
                 "WHERE bind_status='bound' AND probs IS NOT NULL "
                 "AND probs_caliber IS NULL", (STARS_CALIBER_PRE_SWOT,))
    conn.execute("UPDATE pred_row_archive SET probs_caliber=? "
                 "WHERE probs IS NOT NULL AND probs_caliber IS NULL",
                 (STARS_CALIBER_UNKNOWN,))
    # 历史运行的票单口径未记录, 按已有 stars_caliber 推导 (规则见模块文档):
    #   pre_swot  → 票单输入全为 SWOT 前 → pre_swot
    #   post_swot → 文件归档: HAD.conf 已融合, HHAD.conf 未融合 → mixed
    #   其它/缺失 → unknown
    conn.execute(
        "UPDATE snapshot_runs SET ticket_caliber=CASE stars_caliber "
        f"WHEN '{STARS_CALIBER_PRE_SWOT}' THEN '{TICKET_CALIBER_PRE_SWOT}' "
        f"WHEN '{STARS_CALIBER_POST_SWOT}' THEN '{TICKET_CALIBER_MIXED}' "
        f"ELSE '{TICKET_CALIBER_UNKNOWN}' END "
        "WHERE ticket_caliber IS NULL")
    conn.execute(
        "UPDATE ticket_snapshots SET ticket_caliber=COALESCE("
        "(SELECT r.ticket_caliber FROM snapshot_runs r "
        "WHERE r.run_id=ticket_snapshots.run_id), ?) "
        "WHERE ticket_caliber IS NULL", (TICKET_CALIBER_UNKNOWN,))
    # 历史文件归档的正证据: 同一键 HAD 星级 file != 冻结 pred, 说明文件已被 SWOT
    # 改写 (HAD post_swot + HHAD pre_swot) → ticket=mixed。无此证据仍保持 unknown。
    conn.execute(
        "UPDATE snapshot_runs SET ticket_caliber=? WHERE ticket_caliber=? AND EXISTS ("
        " SELECT 1 FROM star_snapshots s JOIN pred_row_archive p "
        "   ON p.run_id=s.run_id AND p.match_date=s.match_date AND p.match_key=s.match_key "
        "   AND p.market=s.market "
        " WHERE s.run_id=snapshot_runs.run_id AND s.market='HAD' AND p.bind_status='bound' "
        "   AND s.stars IS NOT NULL AND p.stars IS NOT NULL "
        "   AND ABS(s.stars - p.stars) > 1e-9)",
        (TICKET_CALIBER_MIXED, TICKET_CALIBER_UNKNOWN))
    conn.execute(
        "UPDATE ticket_snapshots SET ticket_caliber=? WHERE run_id IN "
        "(SELECT run_id FROM snapshot_runs WHERE ticket_caliber=?)",
        (TICKET_CALIBER_MIXED, TICKET_CALIBER_MIXED))


def _migrate_market_calibers(conn):
    # 文件归档的 post_swot 只适用于 HAD; HHAD 从不参与 SWOT 融合。
    conn.execute(
        "UPDATE star_snapshots SET stars_caliber=? "
        "WHERE market='HHAD' AND stars IS NOT NULL AND stars_caliber=? "
        "AND EXISTS (SELECT 1 FROM snapshot_runs r "
        "WHERE r.run_id=star_snapshots.run_id AND r.stars_caliber=?)",
        (STARS_CALIBER_PRE_SWOT, STARS_CALIBER_POST_SWOT,
         STARS_CALIBER_POST_SWOT))
    # 高赔玩法按概率选场, 不读取星级, 票单来源口径不适用。
    conn.execute("UPDATE ticket_snapshots SET ticket_caliber=NULL WHERE kind='special'")


def _drop_ticket_money_columns(conn):
    """重建 ticket_snapshots 去除金额列, 保留全部票单结构/赔率/口径行。"""
    cols = {row[1] for row in conn.execute('PRAGMA table_info(ticket_snapshots)')}
    if not (cols & {'stake', 'multiplier', 'potential_payout'}):
        return
    conn.execute('ALTER TABLE ticket_snapshots RENAME TO ticket_snapshots_money_legacy')
    conn.execute(_TICKET_SCHEMA)
    conn.execute('''INSERT INTO ticket_snapshots
        (run_id, ticket_key, kind, bet_type, special_market, legs, n_bets,
         total_odds, members_json, ticket_caliber, created_at)
        SELECT run_id, ticket_key, kind, bet_type, special_market, legs, n_bets,
               total_odds, members_json, ticket_caliber, created_at
        FROM ticket_snapshots_money_legacy''')
    conn.execute('DROP TABLE ticket_snapshots_money_legacy')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_ticket_run_kind '
                 'ON ticket_snapshots(run_id, kind)')


_SCHEMA_MIGRATIONS = (
    Migration(1, 'legacy_columns_and_caliber', apply=_migrate_archive,
              fingerprint='snapshot_archive.legacy_columns.caliber_backfill.v1'),
    Migration(2, 'query_indexes', statements=(
        'CREATE INDEX IF NOT EXISTS idx_snapshot_runs_created '
        'ON snapshot_runs(created_at, run_id)',
        'CREATE INDEX IF NOT EXISTS idx_star_match_caliber '
        'ON star_snapshots(match_date, match_key, market, stars_caliber)',
        'CREATE INDEX IF NOT EXISTS idx_star_run_market_inputs '
        'ON star_snapshots(run_id, market, id) WHERE star_inputs IS NOT NULL',
        'CREATE INDEX IF NOT EXISTS idx_ticket_run_kind '
        'ON ticket_snapshots(run_id, kind)',
        'CREATE INDEX IF NOT EXISTS idx_row_match_bind '
        'ON pred_row_archive(match_date, match_key, bind_status)',
    )),
    Migration(3, 'per_market_star_and_special_ticket_caliber',
              apply=_migrate_market_calibers,
              fingerprint='snapshot_archive.per_market_caliber.v3'),
    Migration(4, 'drop_ticket_money_columns', apply=_drop_ticket_money_columns,
              fingerprint='snapshot_archive.drop_ticket_money_columns.v4'),
)


def connect(path=None):
    """打开归档库 (与 pred_snapshots 同库), 仅迁移归档域 (不触碰生产表)"""
    p = path or db_path()
    conn = sqlite_store.connect(p)
    try:
        with transaction(conn, immediate=True):
            conn.execute(_SCHEMA)
            conn.execute(_STAR_SCHEMA)
            conn.execute(_TICKET_SCHEMA)
            conn.execute(_ROW_SCHEMA)
            migrate(conn, _SCHEMA_MIGRATIONS, domain='snapshot_archive')
        return conn
    except Exception:
        conn.close()
        raise


def _now():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def _sha1_file(path):
    try:
        h = hashlib.sha1()
        with open(path, 'rb') as f:
            for chunk in iter(lambda: f.read(1 << 16), b''):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def _sha1_data(pred_data):
    payload = json.dumps(pred_data, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return hashlib.sha1(payload.encode('utf-8')).hexdigest()


def _source_sha1(pred_data, source_path):
    return _sha1_file(source_path) if source_path else _sha1_data(pred_data)


def input_fingerprint(result):
    """单场输入指纹: 只含影响预测的输入, 不含规则选择后的 dir/赔率

    用于判定"两次运行是否同一份输入"; 概率不同/盘口不同/模型前置不同 → 指纹不同。
    """
    res = result or {}
    ps = res.get('prob_state') or {}
    had = res.get('HAD') or {}
    hhad = res.get('HHAD') or {}
    payload = {
        'had_final': (ps.get('had') or {}).get('final'),
        'hhad_final': (ps.get('hhad') or {}).get('final_probs'),
        'hhad_no_pull': (ps.get('hhad') or {}).get('final_probs_no_pull'),
        'model_pre_anchor': (ps.get('had') or {}).get('model_pre_anchor'),
        'had_odds': had.get('odds'),
        'hhad_handicap': hhad.get('handicap'),
    }
    return hashlib.sha1(json.dumps(payload, ensure_ascii=False, sort_keys=True)
                        .encode('utf-8')).hexdigest()


def _probs_equal(db_probs, run_probs, tol=1e-9):
    """比较概率字典; 忽略 DB 侧 `_handicap` 等下划线元数据键"""
    if not isinstance(db_probs, dict) or not isinstance(run_probs, dict):
        return False
    run_keys = {k for k in run_probs if not str(k).startswith('_')}
    db_keys = {k for k in db_probs if not str(k).startswith('_')}
    if db_keys != run_keys:
        return False
    for k in run_keys:
        v = run_probs[k]
        try:
            if abs(float(db_probs[k]) - float(v)) > tol:
                return False
        except (TypeError, ValueError):
            return False
    return True


_BIND_SQL = (
    "INSERT INTO pred_row_archive(run_id, match_date, match_key, market, probs, pick, "
    "pick_p, pick_odds, stars, stars_caliber, probs_caliber, engine_version, "
    "row_created_at, bound_at, input_sha1, bind_status, bind_note) "
    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
    "ON CONFLICT(run_id, match_date, match_key, market) DO UPDATE SET "
    "probs=excluded.probs, pick=excluded.pick, pick_p=excluded.pick_p, "
    "pick_odds=excluded.pick_odds, stars=excluded.stars, "
    "stars_caliber=excluded.stars_caliber, probs_caliber=excluded.probs_caliber, "
    "engine_version=excluded.engine_version, row_created_at=excluded.row_created_at, "
    "bound_at=excluded.bound_at, input_sha1=excluded.input_sha1, "
    "bind_status=excluded.bind_status, bind_note=excluded.bind_note "
    "WHERE pred_row_archive.bind_status <> 'bound'"
)


def bind_run_rows(conn, run_id, pred_data):
    """把本批次在 pred_snapshots 里的行冻结到 pred_row_archive (只读生产表)

    只有"概率与本批次输入一致 且 写入时间==批次 saved_at"的行才冻结为 bound;
    已被后续批次覆盖 / 写入时点不同 / 无行 一律不冻结, 明确记录原因, 不补造。
    写事务由调用方管理, 以便与运行记录、星级和票单一起提交或回滚。
    """
    results = pred_data.get('results') or {}
    meta = pred_data.get('meta') or {}
    saved_at = str(pred_data.get('saved_at') or '')
    now = _now()
    summary = {'bound': 0, 'db_overwritten': 0, 'other_batch': 0, 'no_db_row': 0,
               'markets': 0, 'matches': len(results)}
    for key, res in results.items():
        res = res or {}
        md = (meta.get(key) or {}).get('match_date')
        expected = build_markets(res)
        sha = input_fingerprint(res)
        for market, info in expected.items():
            summary['markets'] += 1
            row = conn.execute(
                "SELECT probs, pick, pick_p, pick_odds, stars, created_at, engine_version, "
                "stars_caliber, probs_caliber FROM pred_snapshots "
                "WHERE match_date=? AND match_key=? AND market=?",
                (md, key, market)).fetchone()
            status, note, vals = 'no_db_row', 'pred_snapshots 无该市场行', None
            if row is not None:
                try:
                    db_probs = json.loads(row[0]) if row[0] else None
                except ValueError:
                    db_probs = None
                if not _probs_equal(db_probs, info.get('probs')):
                    status = 'db_overwritten'
                    note = '当前库概率与本批次输入不同 (已被后续批次覆盖)'
                elif str(row[5] or '') != saved_at:
                    status = 'other_batch'
                    note = f'概率相同但写入时间 {row[5]} != 批次 {saved_at}'
                else:
                    status, note, vals = 'bound', None, row
            summary[status] += 1
            if vals is None:
                conn.execute(_BIND_SQL, (run_id, md, key, market, None, None, None, None,
                                         None, None, None, None, None, now, sha, status, note))
            else:
                conn.execute(_BIND_SQL, (run_id, md, key, market, vals[0], vals[1], vals[2],
                                         vals[3], vals[4], vals[7], vals[8], vals[6], vals[5],
                                         now, sha, status, note))
    conn.execute("UPDATE snapshot_runs SET binding_summary=? WHERE run_id=?",
                 (json.dumps(summary, ensure_ascii=False), run_id))
    return summary


def load_locked_rows(conn, run_id):
    """读取某批次冻结的生产行 (含未绑定状态) -> {(match_date,key,market): dict}"""
    rows = conn.execute(
        "SELECT match_date, match_key, market, probs, pick, pick_p, pick_odds, stars, "
        "stars_caliber, probs_caliber, bind_status, bind_note, input_sha1, row_created_at "
        "FROM pred_row_archive WHERE run_id=?", (run_id,)).fetchall()
    out = {}
    for (md, key, market, probs, pick, pick_p, pick_odds, stars, caliber,
         probs_caliber, status, note, sha, at) in rows:
        try:
            d = json.loads(probs) if probs else None
        except ValueError:
            d = None
        out[(md or '', key, market)] = {
            'probs': d, 'pick': pick, 'pick_p': pick_p, 'pick_odds': pick_odds,
            'stars': stars, 'stars_caliber': caliber or STARS_CALIBER_UNKNOWN,
            'probs_caliber': probs_caliber or STARS_CALIBER_UNKNOWN,
            'bind_status': status, 'bind_note': note,
            'input_sha1': sha, 'row_created_at': at}
    return out


def load_star_inputs(conn, run_id):
    """读取某批次的 star_inputs (HAD/HHAD) -> {(match_date,key,market): dict}

    归档输入可脱离预测文件独立重放; 只返回落盘时保存的输入, 缺失即不存在。
    """
    rows = conn.execute(
        "SELECT match_date, match_key, market, star_inputs FROM star_snapshots "
        "WHERE run_id=? AND market IN ('HAD','HHAD')", (run_id,)).fetchall()
    out = {}
    for md, key, market, raw in rows:
        if not raw:
            continue
        try:
            si = json.loads(raw)
        except ValueError:
            continue
        if isinstance(si, dict):
            out[(md or '', key, market)] = si
    return out


def bind_existing_runs(conn, tokens=None):
    """对已归档运行补做行冻结 (历史行若已被覆盖则保持未绑定, 不补造)"""
    rows = conn.execute(
        "SELECT run_id, source_path, source_sha1 FROM snapshot_runs ORDER BY created_at").fetchall()
    out = []
    for run_id, path, source_sha1 in rows:
        if tokens and run_id not in tokens:
            continue
        if not path or not os.path.exists(path):
            summary = {'error': 'source_missing', 'source_path': path}
        else:
            try:
                with open(path, 'r', encoding='utf-8') as f:
                    data = json.load(f)
            except (OSError, ValueError) as e:
                summary = {'error': f'load_failed: {e}', 'source_path': path}
            else:
                if run_identity(data, path) != run_id:
                    summary = {'error': 'run_identity_mismatch', 'source_path': path}
                elif source_sha1 is not None and _sha1_file(path) != source_sha1:
                    summary = {'error': 'source_sha1_mismatch', 'source_path': path}
                else:
                    with transaction(conn, immediate=True):
                        summary = bind_run_rows(conn, run_id, data)
        out.append((run_id, os.path.basename(path or '') or None, summary))
    return out


def _match_dates(meta):
    return sorted({(m or {}).get('match_date') for m in (meta or {}).values()
                   if (m or {}).get('match_date')})


def run_identity(pred_data, source_path=None):
    """批次身份 (run_id) —— 同批次重复归档幂等, 重跑 (saved_at 变) 为新运行"""
    parts = [
        os.path.basename(source_path) if source_path else '',
        str(pred_data.get('saved_at') or ''),
        str(pred_data.get('mode') or ''),
        str(pred_data.get('update_count') or 0),
        str(pred_data.get('engine_version') or ''),
        ','.join(_match_dates(pred_data.get('meta'))),
    ]
    return 'RUN_' + hashlib.sha1('|'.join(parts).encode('utf-8')).hexdigest()[:16]


def detect_ticket_caliber(pred_data, stars_caliber=None):
    """判定选场实际读取的 HAD/HHAD.conf 来源口径。

    调用方声明的归档阶段优先: pre_swot → 两处均为 pre; post_swot → HAD post、
    HHAD pre, 即 mixed。未声明阶段时仅合法且发生变化的 conf_old 能证明 HAD
    已融合; 缺失、非法或与 conf 相同的 conf_old 均不足以证明, 返回 unknown。
    """
    if stars_caliber == STARS_CALIBER_PRE_SWOT:
        return TICKET_CALIBER_PRE_SWOT
    if stars_caliber == STARS_CALIBER_POST_SWOT:
        return TICKET_CALIBER_MIXED
    results = (pred_data or {}).get('results') or {}
    had_post = had_ambiguous = hhad_pre = False
    for res in results.values():
        res = res or {}
        had = res.get('HAD') or {}
        hhad = res.get('HHAD') or {}
        had_score = _stars(had.get('conf'))
        if had_score is not None:
            old_score = _stars(had.get('conf_old'))
            if old_score is not None and old_score != had_score:
                had_post = True
            else:
                had_ambiguous = True
        if _stars(hhad.get('conf')) is not None:
            hhad_pre = True
    if had_ambiguous:
        return TICKET_CALIBER_UNKNOWN
    if had_post and hhad_pre:
        return TICKET_CALIBER_MIXED
    if had_post:
        return TICKET_CALIBER_POST_SWOT
    if hhad_pre:
        return TICKET_CALIBER_PRE_SWOT
    return TICKET_CALIBER_UNKNOWN


def _star_meta(market, result):
    """返回 (stars, stars_text, stars_source); 本无星级的市场一律 (None, None, 'none_by_design')"""
    if market == 'HAD':
        conf = (result.get('HAD') or {}).get('conf')
        return _stars(conf), conf, 'HAD.conf'
    if market == 'HHAD':
        conf = (result.get('HHAD') or {}).get('conf')
        return _stars(conf), conf, 'HHAD.conf'
    return None, None, 'none_by_design'


def _insert_run(conn, run_id, pred_data, source_path, label, note=None,
                stars_caliber=STARS_CALIBER_POST_SWOT,
                ticket_caliber=TICKET_CALIBER_UNKNOWN):
    conn.execute(
        "INSERT OR IGNORE INTO snapshot_runs(run_id, created_at, archived_at, label, "
        "source_type, source_path, source_sha1, engine_version, mode, update_count, "
        "match_dates, match_count, stars_caliber, ticket_caliber, note) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (run_id,
         str(pred_data.get('saved_at') or ''),
         _now(), label,
         'pred_file' if source_path else 'pred_data',
         source_path, _source_sha1(pred_data, source_path),
         pred_data.get('engine_version'), pred_data.get('mode'),
         pred_data.get('update_count') or 0,
         json.dumps(_match_dates(pred_data.get('meta')), ensure_ascii=False),
         len(pred_data.get('results') or {}), stars_caliber, ticket_caliber, note))


def _ticket_key(bet, members):
    sig = {
        'kind': bet.get('kind'), 'bet_type': bet.get('bet_type'),
        'special_market': bet.get('special_market'),
        'members': [(m.get('match_date'), m.get('key'), m.get('market'), m.get('option'),
                     round(float(m['odds']), 4) if m.get('odds') is not None else None)
                    for m in members],
    }
    return hashlib.sha1(json.dumps(sig, ensure_ascii=False, sort_keys=True)
                        .encode('utf-8')).hexdigest()[:20]


def _enrich_members(bet, meta, cand_map):
    """注单成员补 match_date / star_score (展示层 legs 不含, 归档需要且数据已存在)"""
    out = []
    for m in bet.get('matches') or []:
        key = m.get('key')
        c = cand_map.get((key, m.get('option'))) or cand_map.get((key, None))
        md = (meta.get(key) or {}).get('match_date')
        market = m.get('market')
        has_stars = market in ('HAD', 'HHAD')
        out.append({
            'match_date': md, 'key': key, 'home': m.get('home'), 'away': m.get('away'),
            'market': market, 'option': m.get('option'),
            'odds': m.get('odds'), 'conf': m.get('conf') if has_stars else None,
            'prob': m.get('prob'),
            'star_score': (c or {}).get('star_score') if has_stars else None,
        })
    return out


def archive_pred_data(pred_data, source_path=None, label=None, conn=None, note=None,
                      stars_caliber=None, ticket_caliber=None):
    """归档一次运行的星级与票单结构; 已归档的同批次直接复用 (幂等)

    stars_caliber: 本次归档的 HAD 来源时点。内存输入默认 'pre_swot',
      带 source_path 的文件输入默认 'post_swot'; 其他来源必须显式声明。
      生产主流程在 Phase 5 SWOT 融合前归档 → 传 'pre_swot';
      从已融合的预测文件归档 (CLI 默认) → 传 'post_swot'。
      HHAD 始终写 'pre_swot'; 无星级市场写 NULL 口径。
    ticket_caliber: 星级票单来源口径。缺省按归档阶段判定: pre_swot → pre_swot,
      post_swot → mixed (HAD post + HHAD pre); 高赔概率票不适用, 写 NULL。
      调用方也可显式传入覆盖。与 stars_caliber 独立, 不假设两者一致。
    返回 {'run_id','reused','star_rows','ticket_rows','note','ticket_caliber'}。
    重复归档只复用同口径、同内容记录; 显式口径或文件哈希冲突时抛错, 不覆盖旧快照。
    任何写库异常向上抛给调用方决定是否忽略 (生产主流程按"不影响预测"忽略)。
    """
    if stars_caliber is None:
        stars_caliber = (STARS_CALIBER_POST_SWOT if source_path
                         else STARS_CALIBER_PRE_SWOT)
    stars_caliber = normalize_caliber(stars_caliber)
    if ticket_caliber is not None and ticket_caliber not in TICKET_CALIBERS:
        raise ValueError(f'未知票单来源口径: {ticket_caliber!r}')
    own = conn is None
    conn = conn or connect()
    try:
        run_id = run_identity(pred_data, source_path)
        old = conn.execute(
            "SELECT stars_caliber, ticket_caliber, source_sha1 FROM snapshot_runs WHERE run_id=?",
            (run_id,)).fetchone()
        if old:
            if old[2] is not None and _source_sha1(pred_data, source_path) != old[2]:
                raise ValueError(f'归档内容冲突: {run_id} 的 source_sha1 已变化, 不覆盖旧快照')
            if old[0] != stars_caliber:
                raise ValueError(f'归档口径冲突: {run_id} 已冻结 stars_caliber={old[0]}, '
                                 f'本次请求={stars_caliber}')
            if ticket_caliber is not None and old[1] != ticket_caliber:
                raise ValueError(f'归档口径冲突: {run_id} 已冻结 ticket_caliber={old[1]}, '
                                 f'本次请求={ticket_caliber}')
            return {'run_id': run_id, 'reused': True, 'star_rows': 0, 'ticket_rows': 0,
                    'ticket_caliber': old[1], 'note': None}

        results = pred_data.get('results') or {}
        meta = pred_data.get('meta') or {}
        if not results:
            # 元数据文件/空批次: 无星级与票单可回溯, 不建运行、不补造
            return {'run_id': None, 'reused': False, 'star_rows': 0, 'ticket_rows': 0,
                    'skipped': True, 'ticket_caliber': None, 'note': 'no_results'}
        engine_version = pred_data.get('engine_version')
        now = _now()
        ticket_caliber = ticket_caliber or detect_ticket_caliber(pred_data, stars_caliber)
        with transaction(conn, immediate=True):
            # 先建运行行, 再冻结本批次在 pred_snapshots 里的生产行 (只读生产表)
            _insert_run(conn, run_id, pred_data, source_path, label,
                        stars_caliber=stars_caliber, ticket_caliber=ticket_caliber)
            binding = bind_run_rows(conn, run_id, pred_data)
            star_rows = 0
            for key, res in results.items():
                res = res or {}
                m = meta.get(key) or {}
                markets = build_markets(res)
                star_inputs = build_star_inputs(res, m.get('league'), m,
                                                stars_caliber=stars_caliber)
                star_json = (json.dumps(star_inputs, ensure_ascii=False)
                             if isinstance(star_inputs, dict) else None)
                for market, info in markets.items():
                    stars, stars_text, src = _star_meta(market, res)
                    row_caliber = None
                    if stars is not None:
                        row_caliber = (STARS_CALIBER_PRE_SWOT if market == 'HHAD'
                                       else stars_caliber)
                    conn.execute(
                        "INSERT OR IGNORE INTO star_snapshots(run_id, match_date, match_key, league, "
                        "home, away, market, stars, stars_text, stars_source, stars_caliber, "
                        "star_inputs, pick, pick_p, pick_odds, engine_version, created_at) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (run_id, m.get('match_date'), key, m.get('league'),
                         m.get('home'), m.get('away'), market, stars, stars_text, src,
                         row_caliber,
                         star_json if market in ('HAD', 'HHAD') else None,
                         info.get('pick'), info.get('pick_p'), info.get('pick_odds'),
                         engine_version, now))
                    star_rows += 1

            ticket_rows = 0
            ticket_note = None
            try:
                candidates = build_candidates(results, meta)
                cand_map = {}
                for c in candidates:
                    cand_map[(c['key'], c.get('option'))] = c
                    cand_map.setdefault((c['key'], None), c)
                bets = build_all_bets(candidates, results, meta)
            except Exception as e:  # 票单重建失败只记录, 不伪造
                bets, ticket_note = [], f'ticket_build_failed: {e}'
            for bet in bets:
                members = _enrich_members(bet, meta, cand_map)
                tk = _ticket_key(bet, members)
                bet_caliber = None if bet.get('kind') == 'special' else ticket_caliber
                conn.execute(
                    "INSERT OR IGNORE INTO ticket_snapshots(run_id, ticket_key, kind, bet_type, "
                    "special_market, legs, n_bets, total_odds, "
                    "members_json, ticket_caliber, created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (run_id, tk, bet.get('kind'), bet.get('bet_type'), bet.get('special_market'),
                     bet.get('legs'), bet.get('n_bets'), bet.get('total_odds'),
                     json.dumps(members, ensure_ascii=False), bet_caliber, now))
                ticket_rows += 1

            if note or ticket_note:
                conn.execute("UPDATE snapshot_runs SET note=? WHERE run_id=?",
                             (note or ticket_note, run_id))
        return {'run_id': run_id, 'reused': False, 'star_rows': star_rows,
                'ticket_rows': ticket_rows, 'ticket_caliber': ticket_caliber,
                'note': ticket_note, 'binding': binding}
    finally:
        if own:
            conn.close()


def archive_pred_file(path, label=None, stars_caliber=STARS_CALIBER_POST_SWOT,
                      ticket_caliber=None):
    """从预测文件归档一次运行

    stars_caliber 默认 'post_swot': 正常落盘的预测文件已过 Phase 5 SWOT 融合,
    仅 HAD 属于该口径; HHAD 始终为 'pre_swot'。若归档的是融合前文件,
    必须显式传 'pre_swot'。ticket_caliber 缺省按该阶段判定, 不依赖 conf_old。
    """
    with open(path, 'r', encoding='utf-8') as f:
        data = json.load(f)
    return archive_pred_data(data, source_path=path, label=label,
                             stars_caliber=stars_caliber, ticket_caliber=ticket_caliber)


def list_runs(conn=None, limit=None):
    own = conn is None
    conn = conn or connect()
    try:
        sql = ("SELECT run_id, created_at, archived_at, label, source_path, engine_version, "
               "match_count, match_dates, stars_caliber, ticket_caliber, note "
               "FROM snapshot_runs ORDER BY archived_at DESC")
        rows = conn.execute(sql).fetchall()
        if limit:
            rows = rows[:limit]
        return [dict(zip(('run_id', 'created_at', 'archived_at', 'label', 'source_path',
                          'engine_version', 'match_count', 'match_dates', 'stars_caliber',
                          'ticket_caliber', 'note'), r))
                for r in rows]
    finally:
        if own:
            conn.close()


def resolve_run(conn, token):
    """按 run_id / label / 文件名 解析唯一运行; 找不到或歧义返回 (None, 原因)"""
    row = conn.execute("SELECT run_id FROM snapshot_runs WHERE run_id=?", (token,)).fetchone()
    if row:
        return row[0], None
    rows = conn.execute(
        "SELECT run_id FROM snapshot_runs WHERE label=? OR source_path LIKE ?",
        (token, f'%{token}')).fetchall()
    if len(rows) == 1:
        return rows[0][0], None
    if not rows:
        return None, f'未找到运行: {token}'
    return None, f'运行标识不唯一: {token} -> {[r[0] for r in rows]}'


# ---------------- diff ----------------

def _load_stars(conn, run_id):
    """归档星级 (file 口径) —— 每条带 stars_caliber, 缺失按 unknown 处理"""
    rows = conn.execute(
        "SELECT match_date, match_key, market, stars, stars_text, stars_source, "
        "pick, pick_p, stars_caliber FROM star_snapshots WHERE run_id=?", (run_id,)).fetchall()
    out = {}
    for r in rows:
        caliber = r[8]
        if r[3] is not None and not caliber:
            caliber = STARS_CALIBER_UNKNOWN
        out[(r[0] or '', r[1], r[2])] = {
            'match_date': r[0], 'match_key': r[1], 'market': r[2],
            'stars': r[3], 'stars_text': r[4], 'stars_source': r[5],
            'pick': r[6], 'pick_p': r[7], 'stars_caliber': caliber}
    return out


def _load_pred_stars(conn, run_id):
    """预测时点星级 (pred_snapshots 冻结行), 每条带库内 stars_caliber

    只取 bind_status='bound' 的行: 未被后续批次覆盖、created_at 与本批次
    saved_at 一致。口径为 unknown/post_swot 的行仍返回, 由 diff 判定为
    caliber_na, 不用当前库或估算值冒充。
    """
    rows = conn.execute(
        "SELECT match_date, match_key, market, stars, pick, pick_p, bind_status, "
        "stars_caliber FROM pred_row_archive WHERE run_id=?", (run_id,)).fetchall()
    out = {}
    for r in rows:
        if r[6] != 'bound':
            continue
        caliber = r[7]
        if r[3] is not None and not caliber:
            caliber = STARS_CALIBER_UNKNOWN
        out[(r[0] or '', r[1], r[2])] = {
            'match_date': r[0], 'match_key': r[1], 'market': r[2],
            'stars': r[3], 'stars_text': None, 'stars_source': 'pred_snapshot',
            'pick': r[4], 'pick_p': r[5], 'bind_status': r[6],
            'stars_caliber': caliber}
    return out


def caliber_inventory(conn, run_id):
    """该运行两侧存档的星级口径分布 (供 diff 前自查)"""
    out = {'run': None, 'ticket': None}
    row = conn.execute("SELECT stars_caliber, ticket_caliber FROM snapshot_runs "
                       "WHERE run_id=?", (run_id,)).fetchone()
    if row:
        out['run'] = row[0] or STARS_CALIBER_UNKNOWN
        out['ticket'] = row[1] or TICKET_CALIBER_UNKNOWN
    for table in ('star_snapshots', 'pred_row_archive'):
        dist = {}
        for cal, n in conn.execute(
                f"SELECT stars_caliber, COUNT(*) FROM {table} WHERE run_id=? "
                "GROUP BY stars_caliber", (run_id,)).fetchall():
            dist[cal or 'null(无星级)'] = n
        out[table] = dist
    dist = {}
    for cal, n in conn.execute(
            "SELECT ticket_caliber, COUNT(*) FROM ticket_snapshots WHERE run_id=? "
            "GROUP BY ticket_caliber", (run_id,)).fetchall():
        dist[cal or 'null(高赔概率票不适用)'] = n
    out['ticket_snapshots'] = dist
    return out


def _load_tickets(conn, run_id):
    rows = conn.execute(
        "SELECT kind, bet_type, special_market, legs, n_bets, total_odds, "
        "members_json, ticket_caliber "
        "FROM ticket_snapshots WHERE run_id=? ORDER BY id", (run_id,)).fetchall()
    out = []
    for r in rows:
        try:
            members = json.loads(r[6] or '[]')
        except (TypeError, ValueError):
            members = []
        out.append({
            'kind': r[0], 'bet_type': r[1], 'special_market': r[2], 'legs': r[3],
            'n_bets': r[4], 'total_odds': r[5], 'members': members,
            'ticket_caliber': r[7]})
    return out


def _ticket_slot(t):
    kind = t.get('kind')
    if kind == 'special':
        return f"special:{t.get('special_market') or ''}"
    if kind == 'single':
        m = (t.get('members') or [{}])[0]
        return f"single:{m.get('match_date')}|{m.get('key')}|{m.get('market')}|{m.get('option')}"
    return str(kind)


def _member_sig(m):
    return (m.get('match_date'), m.get('key'), m.get('market'), m.get('option'))


def _leg_label(m):
    """成员展示标签: option 已含市场前缀(如 HAD胜)时不重复拼接"""
    market = str(m.get('market') or '')
    option = str(m.get('option') or '')
    return option if option.startswith(market) else f'{market}{option}'


def _member_label(m):
    return f"{m.get('match_date')} {m.get('key')} {_leg_label(m)}"


def _member_brief(m):
    return f"{_member_label(m)}{format_odds_display(m.get('odds'))}"


def _odds_key(value):
    return None if value is None else round(float(value), 4)


def _diff_ticket(a, b):
    # 槽位只在一侧存在时另一侧为 None, 这里归一为空 dict (缺失保持 None, 不补造)
    a, b = a or {}, b or {}
    a_members = {_member_sig(m): m for m in a.get('members') or []}
    b_members = {_member_sig(m): m for m in b.get('members') or []}
    added = [b_members[k] for k in b_members if k not in a_members]
    removed = [a_members[k] for k in a_members if k not in b_members]
    member_odds_changed = [
        f"{_member_label(a_members[k])}{format_odds_display(a_members[k].get('odds'))}"
        f"→{format_odds_display(b_members[k].get('odds'))}"
        for k in a_members if k in b_members
        and _odds_key(a_members[k].get('odds')) != _odds_key(b_members[k].get('odds'))
    ]
    odds_changed = _odds_key(a.get('total_odds')) != _odds_key(b.get('total_odds'))

    changed = bool(added or removed or member_odds_changed
                   or a.get('bet_type') != b.get('bet_type')
                   or a.get('legs') != b.get('legs') or a.get('n_bets') != b.get('n_bets')
                   or odds_changed)
    return {
        'slot': _ticket_slot(b if b else a),
        'status': 'changed' if changed else 'same',
        'only_a': a if not b else None,
        'only_b': b if not a else None,
        'added': [_member_brief(m) for m in added],
        'removed': [_member_brief(m) for m in removed],
        'member_odds_changed': member_odds_changed,
        'bet_type': (a.get('bet_type'), b.get('bet_type')) if a and b else None,
        'legs': (a.get('legs'), b.get('legs')) if a and b else None,
        'n_bets': (a.get('n_bets'), b.get('n_bets')) if a and b else None,
        'total_odds': (a.get('total_odds'), b.get('total_odds')) if a and b else None,
        'ticket_caliber_a': a.get('ticket_caliber'),
        'ticket_caliber_b': b.get('ticket_caliber'),
    }


def _run_ticket_caliber(conn, run_id):
    """运行级票单来源口径; 无运行行返回 None (不猜)"""
    row = conn.execute("SELECT ticket_caliber FROM snapshot_runs WHERE run_id=?",
                       (run_id,)).fetchone()
    if not row:
        return None
    return row[0] or TICKET_CALIBER_UNKNOWN


def _ticket_pair_comparable(a, b, run_comparable):
    if ((a or {}).get('kind') == 'special'
            or (b or {}).get('kind') == 'special'):
        return ((a is None or (a.get('kind') == 'special'
                               and a.get('ticket_caliber') is None))
                and (b is None or (b.get('kind') == 'special'
                                   and b.get('ticket_caliber') is None)))
    if not run_comparable:
        return False
    cal_a = (a or {}).get('ticket_caliber')
    cal_b = (b or {}).get('ticket_caliber')
    if a is not None and cal_a in (None, TICKET_CALIBER_UNKNOWN):
        return False
    if b is not None and cal_b in (None, TICKET_CALIBER_UNKNOWN):
        return False
    return cal_a == cal_b if a is not None and b is not None else True


def diff_runs(conn, run_a, run_b, caliber=STARS_CALIBER_PRE_SWOT):
    """两次运行的星级 + 票单 diff (只读), 返回结构化结果

    caliber: 唯一起作用的星级口径, 不接受跨口径混比。
      'pre_swot' (别名 pred) —— pred_row_archive 冻结的生产星级 (SWOT 前);
      'post_swot' (别名 file) —— star_snapshots 里的预测文件星级 (SWOT 后)。
    行级 stars_caliber 与所选口径不符 (含 unknown/NULL) 时记 caliber_na,
    不参与 up/down/same; 无星级市场 (stars 为 NULL) 仍记 none。

    票单: 运行与行级 ticket_caliber 都必须可证明 (非 unknown); 成对星级票
    两侧行级口径还须相同。成员赔率逐腿比较, 总赔率缺失不补 0。
    高赔概率票不读取星级, ticket_caliber 为 NULL 时可直接比较。
    """
    canonical = normalize_caliber(caliber)
    loader = (_load_stars if canonical == STARS_CALIBER_POST_SWOT
              else _load_pred_stars)
    a_stars, b_stars = loader(conn, run_a), loader(conn, run_b)
    keys = sorted(set(a_stars) | set(b_stars), key=lambda k: (k[0], k[1], k[2]))
    rows = []
    counts = {'up': 0, 'down': 0, 'same': 0, 'none': 0, 'caliber_na': 0,
              'only_a': 0, 'only_b': 0}
    by_market = {}
    dist = {}
    caliber_mismatch = {'a': 0, 'b': 0}
    for k in keys:
        a, b = a_stars.get(k), b_stars.get(k)
        market = k[2]
        dm = by_market.setdefault(market, {'up': 0, 'down': 0, 'same': 0, 'none': 0,
                                           'caliber_na': 0, 'only_a': 0, 'only_b': 0})
        ca = (a or {}).get('stars_caliber')
        cb = (b or {}).get('stars_caliber')
        if a is None or b is None:
            # pred 口径: 单边缺冻结行属于口径覆盖缺口, 不当作市场仅一侧存在
            status = 'caliber_na' if canonical == STARS_CALIBER_PRE_SWOT else (
                'only_a' if b is None else 'only_b')
        elif a['stars'] is None or b['stars'] is None:
            status = 'caliber_na' if canonical == STARS_CALIBER_PRE_SWOT else 'none'
        elif ca != canonical or cb != canonical:
            status = 'caliber_na'
            if a is not None and ca != canonical:
                caliber_mismatch['a'] += 1
            if b is not None and cb != canonical:
                caliber_mismatch['b'] += 1
        elif b['stars'] > a['stars']:
            status = 'up'
        elif b['stars'] < a['stars']:
            status = 'down'
        else:
            status = 'same'
        counts[status] += 1
        dm[status] += 1
        rows.append({'match_date': k[0] or None, 'match_key': k[1], 'market': market,
                     'status': status, 'stars_a': (a or {}).get('stars'),
                     'stars_b': (b or {}).get('stars'),
                     'caliber_a': ca, 'caliber_b': cb,
                     'text_a': (a or {}).get('stars_text'), 'text_b': (b or {}).get('stars_text'),
                     'source_a': (a or {}).get('stars_source'),
                     'source_b': (b or {}).get('stars_source'),
                     'pick_a': (a or {}).get('pick'), 'pick_b': (b or {}).get('pick')})
        for side, data in (('a', a), ('b', b)):
            if data is not None and data.get('stars') is not None:
                bucket = dist.setdefault(market, {'a': {}, 'b': {}})[side]
                sv = str(data['stars'])
                bucket[sv] = bucket.get(sv, 0) + 1

    # 口径自查: 只统计"文件=post_swot 且 冻结行=pre_swot"的键, 量化两口径差异;
    # 任一侧口径不符 (unknown 等) 只计入 skipped, 不当作差异。
    f_a, f_b = _load_stars(conn, run_a), _load_stars(conn, run_b)
    p_a, p_b = _load_pred_stars(conn, run_a), _load_pred_stars(conn, run_b)
    caliber_check = {'file_pred_mismatch': {'a': 0, 'b': 0}, 'samples': [],
                     'skipped': {'a': 0, 'b': 0}}
    for side, run_id, fset, pset in (('a', run_a, f_a, p_a), ('b', run_b, f_b, p_b)):
        for k, fv in fset.items():
            pv_row = pset.get(k) or {}
            fs, pv = fv.get('stars'), pv_row.get('stars')
            if fs is None or pv is None:
                continue
            if (fv.get('stars_caliber') != STARS_CALIBER_POST_SWOT
                    or pv_row.get('stars_caliber') != STARS_CALIBER_PRE_SWOT):
                caliber_check['skipped'][side] += 1
                continue
            if abs(float(fs) - float(pv)) > 1e-9:
                caliber_check['file_pred_mismatch'][side] += 1
                if len(caliber_check['samples']) < 10:
                    caliber_check['samples'].append({
                        'run': run_id, 'side': side, 'match_date': k[0],
                        'match_key': k[1], 'market': k[2],
                        'file': fs, 'pred': pv})

    a_ticks = _load_tickets(conn, run_a)
    b_ticks = _load_tickets(conn, run_b)
    # 票单口径门槛: 选场读 HAD/HHAD.conf, 两侧来源时点必须一致才可直接比较。
    # unknown / 缺失 / 不同 (pre_swot vs mixed) 一律不判"变化", 只列槽位。
    ta_cal = _run_ticket_caliber(conn, run_a)
    tb_cal = _run_ticket_caliber(conn, run_b)
    ticket_comparable = (ta_cal is not None and ta_cal == tb_cal
                         and ta_cal != TICKET_CALIBER_UNKNOWN)
    ticket_reason = None
    if not ticket_comparable:
        ticket_reason = (f'票单来源口径不一致/不可证明: a={ta_cal or "null"} '
                         f'b={tb_cal or "null"}; 星级票不直接比较, '
                         '高赔概率票仍按结构比较')
    a_slots, b_slots = {}, {}
    for t in a_ticks:
        slot = _ticket_slot(t)
        a_slots[slot] = a_slots.get(slot) or t  # 同槽位仅保留首张 (单关身份已区分)
    for t in b_ticks:
        slot = _ticket_slot(t)
        b_slots[slot] = b_slots.get(slot) or t
    ticket_pairs = []
    for slot in sorted(set(a_slots) | set(b_slots)):
        a_t, b_t = a_slots.get(slot), b_slots.get(slot)
        p = _diff_ticket(a_t, b_t)
        p['status'] = 'only_a' if b_t is None else ('only_b' if a_t is None else p['status'])
        if not _ticket_pair_comparable(a_t, b_t, ticket_comparable):
            p['status'] = 'caliber_na'
        ticket_pairs.append(p)
    tcounts = {'same': 0, 'changed': 0, 'only_a': 0, 'only_b': 0, 'caliber_na': 0}
    for p in ticket_pairs:
        tcounts[p['status']] += 1
    return {'run_a': run_a, 'run_b': run_b, 'caliber': canonical,
            'caliber_input': caliber,
            'caliber_inventory': {'a': caliber_inventory(conn, run_a),
                                  'b': caliber_inventory(conn, run_b)},
            'caliber_mismatch': caliber_mismatch,
            'stars': {'rows': rows, 'counts': counts, 'by_market': by_market, 'dist': dist,
                      'caliber_check': caliber_check},
            'tickets': {'pairs': ticket_pairs, 'counts': tcounts,
                        'comparable': ticket_comparable,
                        'caliber_a': ta_cal, 'caliber_b': tb_cal,
                        'reason': ticket_reason}}


# ---------------- 回溯覆盖 ----------------

def coverage(conn, workspace=None):
    """说明哪些批次无法回溯 (没有可用星级/票单快照), 不补造

    分类口径:
      archived    —— 已有归档运行 (星级/票单行可直接查);
      no_results  —— 文件无 results (归档版本文件仅存元数据 / 空批次), 结构性不可回溯;
      unarchived  —— 有 results 但尚未归档 (运行 archive --all 即可补齐)。
    另比对 pred_snapshots 已结算行是否被任一已归档运行覆盖。
    """
    ws = workspace or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    pred_dir = os.path.join(ws, 'predictions')
    versions_dir = os.path.join(pred_dir, 'archive', 'versions')
    archived = {os.path.basename(r[0]) for r in conn.execute(
        "SELECT source_path FROM snapshot_runs WHERE source_path IS NOT NULL")}

    def _scan(pattern):
        out = {'total': 0, 'archived': [], 'no_results': [], 'unarchived': []}
        for f in sorted(glob.glob(pattern)):
            out['total'] += 1
            try:
                with open(f, 'r', encoding='utf-8') as fh:
                    n = len((json.load(fh) or {}).get('results') or {})
            except (OSError, ValueError):
                n = 0
            if n == 0:
                out['no_results'].append(f)
            elif os.path.basename(f) in archived:
                out['archived'].append(f)
            else:
                out['unarchived'].append(f)
        return out

    main_files = _scan(os.path.join(pred_dir, 'pred_*.json'))
    version_files = _scan(os.path.join(versions_dir, 'pred_*.json'))

    covered = {(r[0] or '', r[1], r[2]) for r in conn.execute(
        "SELECT DISTINCT match_date, match_key, market FROM star_snapshots")}
    settled_rows = conn.execute(
        "SELECT match_date, match_key, market, engine_version FROM pred_snapshots "
        "WHERE home_score IS NOT NULL").fetchall()
    settled, backfill = {}, {}
    for d, k, m, ver in settled_rows:
        settled[(d or '', k, m)] = (d, k, m)
        if ver and 'BACKFILL' in ver:
            backfill[(d or '', k, m)] = True
    uncovered = [v for key, v in settled.items() if key not in covered]
    uncovered_backfill = [v for key, v in settled.items()
                          if key not in covered and backfill.get(key)]
    by_date = {}
    for d, _k, _m in uncovered:
        by_date[d] = by_date.get(d, 0) + 1

    # 已归档运行的星级缺失情况 (HAD/HHAD 有值, 其它市场按口径为 NULL)
    null_stats = {}
    for market, n_null, n_all in conn.execute(
            "SELECT market, SUM(stars IS NULL), COUNT(*) FROM star_snapshots GROUP BY market"):
        null_stats[market] = {'null': n_null, 'total': n_all}

    return {'pred_files': main_files, 'version_files': version_files,
            'settled_rows': len(settled), 'uncovered_rows': len(uncovered),
            'uncovered_backfill': len(uncovered_backfill), 'uncovered': uncovered,
            'uncovered_by_date': dict(sorted(by_date.items())),
            'uncovered_samples': uncovered[:20], 'star_null_stats': null_stats}

"""data.snapshot_archive — 星级与票单结构的运行快照归档 + diff

目标: 每次预测运行后, 能直接回答"这次改动有没有连带改变星级分布和出票结构"。

设计:
  - 只新增 snapshot_runs / star_snapshots / ticket_snapshots 三张表,
    绝不 UPDATE/覆盖 pred_snapshots 的任何生产行。
  - 星级与星级输入只取预测文件中已落盘的结果 (build_markets / build_star_inputs),
    缺失一律 None, 不用 0/均值/估算兜底。
  - 票单结构复用生产同一路径 (build_candidates + build_all_bets), 成员/串型/注额/
    赔率连乘全部来自预测文件, 不另立规则, 不动 60/30/10 与 2/3/5 串关结构。
  - run_id 由批次身份决定 (文件名|saved_at|mode|update_count|engine_version|比赛日集合),
    同一批次重复归档幂等; 文件重跑 (saved_at 变化) 视为新运行。

diff 口径:
  - 星级: 键 (match_date, match_key, market); 数值比较 (0.5 星步进),
    升/降/不变; 任一侧为 NULL → 不可比(None), 不计入升/降/不变, 不填充。
  - 票单: 槽位配对 —— 单关按成员身份, 主串/容错按 kind, 高赔按 kind+special_market;
    成员键 (match_date, match_key, market, option); 总赔率差>1e-4、注额差>0.001 记为变化。

DB 与 pred_snapshots.db 同库 (data.pred_log.db_path), 便于与生产快照联合查询。
"""
import glob
import hashlib
import json
import os
import sqlite3
from datetime import datetime

from data.pred_log import db_path, build_markets, build_star_inputs, _stars
from engine.bet_decision import build_candidates, build_all_bets

_SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshot_runs(
    run_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,        -- 批次自身时间 (预测文件 saved_at)
    archived_at TEXT NOT NULL,       -- 归档时间
    label TEXT,                      -- 可选变体标签 (如 baseline / draw-cover)
    source_type TEXT NOT NULL,       -- pred_file / pred_data
    source_path TEXT,                -- 预测文件路径 (可回溯批次)
    source_sha1 TEXT,                -- 文件内容 sha1 (内容变更可识别)
    engine_version TEXT,
    mode TEXT,                       -- predict / update
    update_count INTEGER,
    match_dates TEXT,                -- JSON 列表 (本批次覆盖的比赛日)
    match_count INTEGER,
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
    ticket_key TEXT NOT NULL,        -- 结构内容哈希 (成员+串型+注额)
    kind TEXT,                       -- single / main / coverage / special
    bet_type TEXT,                   -- 单关 / 3串1 / 3串3 / 4串5 ...
    special_market TEXT,             -- 高赔玩法: 总进球 / 半全场 / 比分
    legs INTEGER,
    n_bets INTEGER,
    stake REAL,
    multiplier INTEGER,
    total_odds REAL,
    potential_payout REAL,
    members_json TEXT,               -- [{match_date,key,market,option,odds,conf,prob,star_score}]
    created_at TEXT,
    UNIQUE(run_id, ticket_key)
)
"""


def _ensure_column(conn, table, column, decl):
    cols = {r[1] for r in conn.execute(f'PRAGMA table_info({table})')}
    if column not in cols:
        conn.execute(f'ALTER TABLE {table} ADD COLUMN {column} {decl}')


def connect(path=None):
    """打开归档库 (与 pred_snapshots 同库), 仅保证归档表存在 (不触碰生产表)"""
    p = path or db_path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    conn = sqlite3.connect(p)
    conn.execute(_SCHEMA)
    conn.execute(_STAR_SCHEMA)
    conn.execute(_TICKET_SCHEMA)
    conn.execute(_ROW_SCHEMA)
    _ensure_column(conn, 'snapshot_runs', 'binding_summary', 'TEXT')
    conn.commit()
    return conn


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
    "pick_p, pick_odds, stars, engine_version, row_created_at, bound_at, input_sha1, "
    "bind_status, bind_note) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
    "ON CONFLICT(run_id, match_date, match_key, market) DO UPDATE SET "
    "probs=excluded.probs, pick=excluded.pick, pick_p=excluded.pick_p, "
    "pick_odds=excluded.pick_odds, stars=excluded.stars, "
    "engine_version=excluded.engine_version, row_created_at=excluded.row_created_at, "
    "bound_at=excluded.bound_at, input_sha1=excluded.input_sha1, "
    "bind_status=excluded.bind_status, bind_note=excluded.bind_note "
    "WHERE pred_row_archive.bind_status <> 'bound'"
)


def bind_run_rows(conn, run_id, pred_data, commit=False):
    """把本批次在 pred_snapshots 里的行冻结到 pred_row_archive (只读生产表)

    只有"概率与本批次输入一致 且 写入时间==批次 saved_at"的行才冻结为 bound;
    已被后续批次覆盖 / 写入时点不同 / 无行 一律不冻结, 明确记录原因, 不补造。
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
                "SELECT probs, pick, pick_p, pick_odds, stars, created_at, engine_version "
                "FROM pred_snapshots WHERE match_date=? AND match_key=? AND market=?",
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
                                         None, None, None, now, sha, status, note))
            else:
                conn.execute(_BIND_SQL, (run_id, md, key, market, vals[0], vals[1], vals[2],
                                         vals[3], vals[4], vals[6], vals[5], now, sha,
                                         status, note))
    conn.execute("UPDATE snapshot_runs SET binding_summary=? WHERE run_id=?",
                 (json.dumps(summary, ensure_ascii=False), run_id))
    if commit:
        conn.commit()
    return summary


def load_locked_rows(conn, run_id):
    """读取某批次冻结的生产行 (含未绑定状态) -> {(match_date,key,market): dict}"""
    rows = conn.execute(
        "SELECT match_date, match_key, market, probs, pick, pick_p, pick_odds, stars, "
        "bind_status, bind_note, input_sha1, row_created_at FROM pred_row_archive "
        "WHERE run_id=?", (run_id,)).fetchall()
    out = {}
    for md, key, market, probs, pick, pick_p, pick_odds, stars, status, note, sha, at in rows:
        try:
            d = json.loads(probs) if probs else None
        except ValueError:
            d = None
        out[(md or '', key, market)] = {
            'probs': d, 'pick': pick, 'pick_p': pick_p, 'pick_odds': pick_odds,
            'stars': stars, 'bind_status': status, 'bind_note': note,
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
    rows = conn.execute("SELECT run_id, source_path FROM snapshot_runs ORDER BY created_at").fetchall()
    out = []
    for run_id, path in rows:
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
                else:
                    summary = bind_run_rows(conn, run_id, data)
                    conn.commit()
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


def _star_meta(market, result):
    """返回 (stars, stars_text, stars_source); 本无星级的市场一律 (None, None, 'none_by_design')"""
    if market == 'HAD':
        conf = (result.get('HAD') or {}).get('conf')
        return _stars(conf), conf, 'HAD.conf'
    if market == 'HHAD':
        conf = (result.get('HHAD') or {}).get('conf')
        return _stars(conf), conf, 'HHAD.conf'
    return None, None, 'none_by_design'


def _insert_run(conn, run_id, pred_data, source_path, label, note=None):
    conn.execute(
        "INSERT OR IGNORE INTO snapshot_runs(run_id, created_at, archived_at, label, "
        "source_type, source_path, source_sha1, engine_version, mode, update_count, "
        "match_dates, match_count, note) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (run_id,
         str(pred_data.get('saved_at') or ''),
         _now(), label,
         'pred_file' if source_path else 'pred_data',
         source_path, _sha1_file(source_path) if source_path else None,
         pred_data.get('engine_version'), pred_data.get('mode'),
         pred_data.get('update_count') or 0,
         json.dumps(_match_dates(pred_data.get('meta')), ensure_ascii=False),
         len(pred_data.get('results') or {}), note))


def _ticket_key(bet, members):
    sig = {
        'kind': bet.get('kind'), 'bet_type': bet.get('bet_type'),
        'special_market': bet.get('special_market'),
        'stake': bet.get('stake'),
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
        out.append({
            'match_date': md, 'key': key, 'home': m.get('home'), 'away': m.get('away'),
            'market': m.get('market'), 'option': m.get('option'),
            'odds': m.get('odds'), 'conf': m.get('conf'), 'prob': m.get('prob'),
            'star_score': (c or {}).get('star_score'),
        })
    return out


def archive_pred_data(pred_data, source_path=None, label=None, conn=None, note=None):
    """归档一次运行的星级与票单结构; 已归档的同批次直接复用 (幂等)

    返回 {'run_id','reused','star_rows','ticket_rows','note'}。
    任何写库异常向上抛给调用方决定是否忽略 (生产主流程按"不影响预测"忽略)。
    """
    own = conn is None
    conn = conn or connect()
    try:
        run_id = run_identity(pred_data, source_path)
        if conn.execute("SELECT 1 FROM snapshot_runs WHERE run_id=?", (run_id,)).fetchone():
            return {'run_id': run_id, 'reused': True, 'star_rows': 0, 'ticket_rows': 0,
                    'note': None}

        results = pred_data.get('results') or {}
        meta = pred_data.get('meta') or {}
        if not results:
            # 元数据文件/空批次: 无星级与票单可回溯, 不建运行、不补造
            return {'run_id': None, 'reused': False, 'star_rows': 0, 'ticket_rows': 0,
                    'skipped': True, 'note': 'no_results'}
        engine_version = pred_data.get('engine_version')
        now = _now()
        # 先建运行行, 再冻结本批次在 pred_snapshots 里的生产行 (只读生产表)
        _insert_run(conn, run_id, pred_data, source_path, label)
        binding = bind_run_rows(conn, run_id, pred_data)
        star_rows = 0
        for key, res in results.items():
            res = res or {}
            m = meta.get(key) or {}
            markets = build_markets(res)
            star_inputs = build_star_inputs(res, m.get('league'), m)
            star_json = (json.dumps(star_inputs, ensure_ascii=False)
                         if isinstance(star_inputs, dict) else None)
            for market, info in markets.items():
                stars, stars_text, src = _star_meta(market, res)
                conn.execute(
                    "INSERT OR IGNORE INTO star_snapshots(run_id, match_date, match_key, league, "
                    "home, away, market, stars, stars_text, stars_source, star_inputs, pick, "
                    "pick_p, pick_odds, engine_version, created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (run_id, m.get('match_date'), key, m.get('league'),
                     m.get('home'), m.get('away'), market, stars, stars_text, src,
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
            conn.execute(
                "INSERT OR IGNORE INTO ticket_snapshots(run_id, ticket_key, kind, bet_type, "
                "special_market, legs, n_bets, stake, multiplier, total_odds, potential_payout, "
                "members_json, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (run_id, tk, bet.get('kind'), bet.get('bet_type'), bet.get('special_market'),
                 bet.get('legs'), bet.get('n_bets'), bet.get('stake'), bet.get('multiplier'),
                 bet.get('total_odds'), bet.get('potential_payout'),
                 json.dumps(members, ensure_ascii=False), now))
            ticket_rows += 1

        if note or ticket_note:
            conn.execute("UPDATE snapshot_runs SET note=? WHERE run_id=?",
                         (note or ticket_note, run_id))
        conn.commit()
        return {'run_id': run_id, 'reused': False, 'star_rows': star_rows,
                'ticket_rows': ticket_rows, 'note': ticket_note, 'binding': binding}
    finally:
        if own:
            conn.close()


def archive_pred_file(path, label=None):
    """从预测文件归档一次运行"""
    with open(path, 'r', encoding='utf-8') as f:
        data = json.load(f)
    return archive_pred_data(data, source_path=path, label=label)


def list_runs(conn=None, limit=None):
    own = conn is None
    conn = conn or connect()
    try:
        sql = ("SELECT run_id, created_at, archived_at, label, source_path, engine_version, "
               "match_count, match_dates, note FROM snapshot_runs ORDER BY archived_at DESC")
        rows = conn.execute(sql).fetchall()
        if limit:
            rows = rows[:limit]
        return [dict(zip(('run_id', 'created_at', 'archived_at', 'label', 'source_path',
                          'engine_version', 'match_count', 'match_dates', 'note'), r))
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
    rows = conn.execute(
        "SELECT match_date, match_key, market, stars, stars_text, stars_source, "
        "pick, pick_p FROM star_snapshots WHERE run_id=?", (run_id,)).fetchall()
    out = {}
    for r in rows:
        out[(r[0] or '', r[1], r[2])] = {
            'match_date': r[0], 'match_key': r[1], 'market': r[2],
            'stars': r[3], 'stars_text': r[4], 'stars_source': r[5],
            'pick': r[6], 'pick_p': r[7]}
    return out


def _load_pred_stars(conn, run_id):
    """预测时点星级 (pred_snapshots 冻结行) —— 口径=pred

    只取 bind_status='bound' 的行: 未被后续批次覆盖、created_at 与本批次
    saved_at 一致。未绑定行不参与该口径比较 (缺失即 caliber_na, 不用当前库冒充)。
    """
    rows = conn.execute(
        "SELECT match_date, match_key, market, stars, pick, pick_p, bind_status "
        "FROM pred_row_archive WHERE run_id=?", (run_id,)).fetchall()
    out = {}
    for r in rows:
        if r[6] != 'bound':
            continue
        out[(r[0] or '', r[1], r[2])] = {
            'match_date': r[0], 'match_key': r[1], 'market': r[2],
            'stars': r[3], 'stars_text': None, 'stars_source': 'pred_snapshot',
            'pick': r[4], 'pick_p': r[5], 'bind_status': r[6]}
    return out


def _load_tickets(conn, run_id):
    rows = conn.execute(
        "SELECT kind, bet_type, special_market, legs, n_bets, stake, multiplier, "
        "total_odds, potential_payout, members_json FROM ticket_snapshots WHERE run_id=? "
        "ORDER BY id", (run_id,)).fetchall()
    out = []
    for r in rows:
        try:
            members = json.loads(r[9] or '[]')
        except (TypeError, ValueError):
            members = []
        out.append({
            'kind': r[0], 'bet_type': r[1], 'special_market': r[2], 'legs': r[3],
            'n_bets': r[4], 'stake': r[5], 'multiplier': r[6], 'total_odds': r[7],
            'potential_payout': r[8], 'members': members})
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


def _member_brief(m):
    return f"{m.get('match_date')} {m.get('key')} {_leg_label(m)}@{m.get('odds')}"


def _diff_ticket(a, b):
    # 槽位只在一侧存在时另一侧为 None, 这里归一为空 dict (缺失保持 None, 不补造)
    a, b = a or {}, b or {}
    a_members = {_member_sig(m): m for m in a.get('members') or []}
    b_members = {_member_sig(m): m for m in b.get('members') or []}
    added = [b_members[k] for k in b_members if k not in a_members]
    removed = [a_members[k] for k in a_members if k not in b_members]
    odds_changed = (round(float(a.get('total_odds') or 0), 4) != round(float(b.get('total_odds') or 0), 4))
    stake_changed = (round(float(a.get('stake') or 0), 3) != round(float(b.get('stake') or 0), 3))
    changed = bool(added or removed or a.get('bet_type') != b.get('bet_type')
                   or a.get('legs') != b.get('legs') or a.get('n_bets') != b.get('n_bets')
                   or odds_changed or stake_changed)
    return {
        'slot': _ticket_slot(b if b else a),
        'status': 'changed' if changed else 'same',
        'only_a': a if not b else None,
        'only_b': b if not a else None,
        'added': [_member_brief(m) for m in added],
        'removed': [_member_brief(m) for m in removed],
        'bet_type': (a.get('bet_type'), b.get('bet_type')) if a and b else None,
        'legs': (a.get('legs'), b.get('legs')) if a and b else None,
        'n_bets': (a.get('n_bets'), b.get('n_bets')) if a and b else None,
        'stake': (a.get('stake'), b.get('stake')) if a and b else None,
        'total_odds': (a.get('total_odds'), b.get('total_odds')) if a and b else None,
    }


def diff_runs(conn, run_a, run_b, caliber='file'):
    """两次运行的星级 + 票单 diff (只读), 返回结构化结果

    caliber 决定星级取值口径 (二者不可混合比较):
      'file' —— star_snapshots.stars, 即预测文件 conf (SWOT 融合后);
      'pred' —— pred_row_archive 冻结的 pred_snapshots.stars, 即预测时点 (SWOT 前)。
    pred 口径下任一侧无 bound 冻结行或星级为 NULL 时记 caliber_na,
    不参与 up/down/same (不用当前库/估算顶替)。
    """
    if caliber not in ('file', 'pred'):
        raise ValueError(f'未知星级口径: {caliber}')
    loader = _load_stars if caliber == 'file' else _load_pred_stars
    a_stars, b_stars = loader(conn, run_a), loader(conn, run_b)
    keys = sorted(set(a_stars) | set(b_stars), key=lambda k: (k[0], k[1], k[2]))
    rows = []
    counts = {'up': 0, 'down': 0, 'same': 0, 'none': 0, 'caliber_na': 0,
              'only_a': 0, 'only_b': 0}
    by_market = {}
    dist = {}
    for k in keys:
        a, b = a_stars.get(k), b_stars.get(k)
        market = k[2]
        dm = by_market.setdefault(market, {'up': 0, 'down': 0, 'same': 0, 'none': 0,
                                           'caliber_na': 0, 'only_a': 0, 'only_b': 0})
        if a is None or b is None:
            # pred 口径: 单边缺冻结行属于口径覆盖缺口, 不当作市场仅一侧存在
            status = 'caliber_na' if caliber == 'pred' else (
                'only_a' if b is None else 'only_b')
        elif a['stars'] is None or b['stars'] is None:
            status = 'caliber_na' if caliber == 'pred' else 'none'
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
                     'text_a': (a or {}).get('stars_text'), 'text_b': (b or {}).get('stars_text'),
                     'source_a': (a or {}).get('stars_source'),
                     'source_b': (b or {}).get('stars_source'),
                     'pick_a': (a or {}).get('pick'), 'pick_b': (b or {}).get('pick')})
        for side, data in (('a', a), ('b', b)):
            if data is not None and data.get('stars') is not None:
                bucket = dist.setdefault(market, {'a': {}, 'b': {}})[side]
                sv = str(data['stars'])
                bucket[sv] = bucket.get(sv, 0) + 1

    # 口径自查: 对每个运行分别比较 文件conf(SWOT后) 与 冻结预测时点星级(SWOT前),
    # 只统计两侧均有值的键, 用于量化"两种口径会差多少" (不改本次 diff 口径)。
    f_a, f_b = _load_stars(conn, run_a), _load_stars(conn, run_b)
    p_a, p_b = _load_pred_stars(conn, run_a), _load_pred_stars(conn, run_b)
    caliber_check = {'file_pred_mismatch': {'a': 0, 'b': 0}, 'samples': []}
    for side, run_id, fset, pset in (('a', run_a, f_a, p_a), ('b', run_b, f_b, p_b)):
        for k, fv in fset.items():
            pv = (pset.get(k) or {}).get('stars')
            fs = fv.get('stars')
            if fs is None or pv is None:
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
        ticket_pairs.append(p)
    tcounts = {'same': 0, 'changed': 0, 'only_a': 0, 'only_b': 0}
    for p in ticket_pairs:
        tcounts[p['status']] += 1
    return {'run_a': run_a, 'run_b': run_b, 'caliber': caliber,
            'stars': {'rows': rows, 'counts': counts, 'by_market': by_market, 'dist': dist,
                      'caliber_check': caliber_check},
            'tickets': {'pairs': ticket_pairs, 'counts': tcounts}}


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

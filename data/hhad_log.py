"""data.hhad_log — HHAD 多源概率快照数据层

把每次预测算出的让球胜平负 (HHAD) 各概率源持久化到
predictions/hhad_backtest.db, 并支持用历史赔率回填 shin/power 概率,
供校准回测累积样本 (≥1,000 场)。

纯数据读写: 不参与任何模型/预测决策, 失败不得中断预测主流程。
数据库路径: 优先环境变量 SPORTTERY_WORKSPACE, 否则项目根目录。
"""
import json
import os
import time

from storage import sqlite as sqlite_store
from storage.migrations import Migration, migrate
from storage.sqlite import transaction


_SCHEMA = """
CREATE TABLE IF NOT EXISTS hhad_snapshots(
    origin TEXT NOT NULL,          -- 'pred' 预测时落库 / 'odds' 历史赔率回填
    match_date TEXT NOT NULL,      -- YYYY-MM-DD
    match_key TEXT,                -- 如 周二002；odds 回填为空
    league TEXT,
    home TEXT NOT NULL,
    away TEXT NOT NULL,
    handicap REAL,
    odds_h REAL, odds_d REAL, odds_a REAL,
    p_shin TEXT, p_power TEXT, p_poisson TEXT, p_post_draw TEXT, p_final TEXT,
    engine_version TEXT,
    created_at TEXT,
    PRIMARY KEY(origin, match_date, home, away)
)
"""

_SCHEMA_MIGRATIONS = (
    Migration(1, 'query_indexes', statements=(
        'CREATE INDEX IF NOT EXISTS idx_hhad_date_teams '
        'ON hhad_snapshots(match_date, home, away)',
        'CREATE INDEX IF NOT EXISTS idx_hhad_origin_date '
        'ON hhad_snapshots(origin, match_date DESC)',
    )),
)

_COLS = ('origin, match_date, match_key, league, home, away, handicap, '
         'odds_h, odds_d, odds_a, p_shin, p_power, p_poisson, p_post_draw, '
         'p_final, engine_version, created_at')

_PLACEHOLDERS = ', '.join(['?'] * 17)


def db_path():
    """hhad_backtest.db 路径: SPORTTERY_WORKSPACE 优先, 否则项目根目录"""
    root = os.environ.get('SPORTTERY_WORKSPACE') or os.path.dirname(
        os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(root, 'predictions', 'hhad_backtest.db')


def connect(path=None):
    """打开快照库 (不存在则创建), 并原子应用版本化迁移"""
    p = path or db_path()
    conn = sqlite_store.connect(p)
    try:
        with transaction(conn, immediate=True):
            conn.execute(_SCHEMA)
            migrate(conn, _SCHEMA_MIGRATIONS, domain='hhad_backtest')
        return conn
    except Exception:
        conn.close()
        raise


def _pjson(vec):
    """概率数组 -> 6 位小数 JSON 字符串; 缺失或非法返回 None"""
    if not vec:
        return None
    try:
        vals = [round(float(x), 6) for x in vec]
    except (TypeError, ValueError):
        return None
    if len(vals) != 3:
        return None
    return json.dumps(vals)


def _fnum(x):
    """安全转 float, 失败返回 None"""
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def log_pred_snapshots(pred_data):
    """把一次预测产物中的 HHAD 多源概率写入快照库 (origin='pred')

    只处理含 prob_state.hhad.matrix_sources 的场次; 缺 meta 的场次跳过。
    同 (日期, 主队, 客队) 覆盖写入。返回写入行数。
    任何异常只打印一行警告, 绝不抛出 (保存预测文件不能因数据层失败而中断)。
    """
    n = 0
    try:
        if not isinstance(pred_data, dict):
            return 0
        results = pred_data.get('results') or {}
        meta = pred_data.get('meta') or {}
        ver = pred_data.get('engine_version')
        now = time.strftime('%Y-%m-%d %H:%M:%S')
        rows = []
        for match_key, res in results.items():
            if not isinstance(res, dict):
                continue
            hhad_state = ((res.get('prob_state') or {}).get('hhad') or {})
            sources = hhad_state.get('matrix_sources') or {}
            if not sources:
                continue
            m = meta.get(match_key) or {}
            home, away = m.get('home'), m.get('away')
            match_date = m.get('match_date')
            if not (home and away and match_date):
                continue
            hhad = res.get('HHAD') or {}
            rows.append((
                'pred', str(match_date), match_key, m.get('league'),
                home, away, _fnum(hhad.get('handicap')),
                None, None, None,
                _pjson(sources.get('shin')),
                _pjson(sources.get('power')),
                _pjson(sources.get('poisson')),
                _pjson(hhad_state.get('post_draw_calib_probs')),
                _pjson(hhad_state.get('final_probs')),
                ver, now,
            ))
        if not rows:
            return 0
        conn = connect()
        try:
            with transaction(conn, immediate=True):
                conn.executemany(
                    f"INSERT OR REPLACE INTO hhad_snapshots({_COLS}) "
                    f"VALUES({_PLACEHOLDERS})", rows)
            n = len(rows)
        finally:
            conn.close()
    except Exception as e:
        print(f"[hhad_log] 快照写入失败(已忽略): {e}")
        return 0
    return n

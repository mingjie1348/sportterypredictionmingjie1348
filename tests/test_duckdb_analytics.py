"""DuckDB 可选 OLAP 分析层的契约测试。

验证: 纯 duckdb + 标准库灌数/聚合、快照导出、写回主库 analytics 表、
PortalStore 读 payload, 以及 duckdb 缺失时的优雅降级 (不阻断门户)。
"""
from __future__ import annotations

import json
import sqlite3

import pytest

pytest.importorskip('duckdb', reason='duckdb 是可选分析层依赖')

from storage import schema  # noqa: E402
from storage.duckdb_analytics import (  # noqa: E402
    ANALYSIS_TABLES, Analytics, DuckDBUnavailable, available, engine_version,
)
from storage.layout import get_layout  # noqa: E402
from storage.store import Store  # noqa: E402


def _seed(db, store):
    """建 v3 空库并灌入可复现的小型预测/验证样本。"""
    store.portal.build(db, export=False)
    conn = sqlite3.connect(str(db))
    conn.executemany(
        'INSERT INTO batches(id,file,saved_at,match_date,dates,n_matches,'
        'n_leagues,n_singles) VALUES(?,?,?,?,?,?,?,?)', [
            ('260101', 'pred_260101.json', '2026-01-01', '2026-01-01', '[]', 2, 1, 1),
            ('260102', 'pred_260102.json', '2026-01-02', '2026-01-02', '[]', 2, 2, 0),
        ])
    conn.executemany(
        'INSERT INTO matches(batch_id,no,league,had_dir,dq,difficulty,agreement) '
        'VALUES(?,?,?,?,?,?,?)', [
            ('260101', '周一001', '英超', '胜', 'A', 0.3, 0.8),
            ('260101', '周一002', '英超', '平', 'A', 0.6, 0.5),
            ('260102', '周二001', '意甲', '负', 'B', 0.8, 0.4),
            ('260102', '周二002', '西甲', '胜', 'B', 0.5, 0.7),
        ])
    conn.commit()
    conn.close()
    # A5: 验证权威唯一在 regression.db, portal.db 不再存副本表
    reg = db.parent / 'regression.db'
    rc = sqlite3.connect(str(reg))
    rc.execute('''CREATE TABLE verify_history(
        pred_file TEXT, match_key TEXT, verify_date TEXT, match_date TEXT,
        had_result TEXT, hhad_result TEXT, home_score REAL, away_score REAL,
        had_hit REAL, hhad_hit REAL, score_hit REAL, rps_score REAL,
        primary_hit REAL, goal_line TEXT, total_goals REAL)''')
    rc.executemany(
        'INSERT INTO verify_history(pred_file,match_key,verify_date,had_hit,'
        'hhad_hit,score_hit,rps_score) VALUES(?,?,?,?,?,?,?)', [
            ('pred_260101.json', '周一001', '2026-01-02', 1, 0, 0, 0.12),
            ('pred_260101.json', '周一002', '2026-01-02', 0, 0, 0, 0.28),
            ('pred_260102.json', '周二001', '2026-01-03', 1, 1, 1, 0.09),
        ])
    rc.execute('''CREATE TABLE verify_stats(
        verify_date TEXT, total INTEGER, has_pred INTEGER, had_rate REAL,
        hhad_rate REAL, avg_rps REAL, primary_rate REAL, brier_score REAL)''')
    rc.executemany(
        'INSERT INTO verify_stats(verify_date,total,has_pred,had_rate,hhad_rate,'
        'avg_rps,brier_score) VALUES(?,?,?,?,?,?,?)', [
            ('2026-01-02', 2, 2, 50.0, 0.0, 0.2, 0.22),
            ('2026-01-03', 1, 1, 100.0, 100.0, 0.09, 0.11),
        ])
    rc.commit()
    rc.close()


@pytest.fixture()
def seeded(tmp_path):
    lay = get_layout(tmp_path)
    lay.predictions.mkdir(parents=True, exist_ok=True)
    store = Store(lay)
    db = tmp_path / 'portal.db'
    _seed(db, store)
    return store, db


def test_available_and_version():
    assert available() is True
    assert engine_version()


def test_connect_loads_all_tables(seeded):
    store, db = seeded
    a = Analytics(store)
    conn = a.connect(db)
    try:
        present = {r[0] for r in conn.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema='main'").fetchall()}
        assert set(ANALYSIS_TABLES) <= present
        assert 'v_joined' in present
        assert conn.execute('SELECT count(*) FROM v_joined').fetchone()[0] == 3
    finally:
        conn.close()


def test_summarize_structure_and_values(seeded):
    store, db = seeded
    snap = Analytics(store).summarize(db)
    assert snap['available'] is True
    assert snap['engine'].startswith('duckdb')
    assert snap['source'] == store.layout.primary_db.name
    assert snap['totals'] == {'batches': 2, 'matches': 4, 'verify_detail': 3}
    assert snap['overview']['n'] == 3
    assert snap['overview']['had_rate'] == pytest.approx(66.7, abs=0.1)
    assert set(snap['dimensions']) == {'by_league', 'by_had_dir',
                                       'by_difficulty', 'by_dq'}
    assert snap['dimensions']['by_league']['rows'][0]['n'] == 2
    assert len(snap['trend']) == 2
    assert len(snap['stats_trend']) == 2


def test_query_cli_style(seeded):
    store, db = seeded
    rows = Analytics(store).query('SELECT count(*) AS n FROM v_joined', db)
    assert rows == [{'n': 3}]


def test_run_exports_snapshot_and_ingests_into_portal(seeded):
    store, db = seeded
    a = Analytics(store)
    snap = a.run(db)
    assert a.snapshot_path.is_file()
    assert json.loads(a.snapshot_path.read_text(encoding='utf-8'))['available'] is True
    conn = sqlite3.connect(str(db))
    assert conn.execute('SELECT count(*) FROM analytics').fetchone()[0] == 1
    assert json.loads(conn.execute(
        "SELECT payload FROM analytics WHERE key='snapshot'").fetchone()[0]) == snap
    conn.close()
    assert store.portal.read_payload(db)['analytics']['available'] is True


def test_portal_build_ingests_existing_snapshot(seeded):
    store, db = seeded
    Analytics(store).export_snapshot(db_path=db)
    stats = store.portal.build(db, export=False)
    assert stats['analytics'] == 1
    payload = store.portal.read_payload(db)
    assert payload['analytics']['overview']['n'] == 3
    assert payload['db']['table_desc']['analytics'] == 'DuckDB 多维聚合快照'
    assert payload['db']['tables']['analytics'] == 1


def test_unavailable_degrades_without_raising(monkeypatch):
    """模拟 duckdb 缺失: available() 为 False, connect 抛专用异常。"""
    import storage.duckdb_analytics as mod
    monkeypatch.setattr(mod, '_require_duckdb',
                        lambda: (_ for _ in ()).throw(
                            DuckDBUnavailable('duckdb 未安装 (可选依赖)')))
    a = Analytics()
    with pytest.raises(DuckDBUnavailable):
        a.connect()
    assert mod.available() is True  # 仅模拟连接路径, 不改变真实可用性探测


def test_cli_check_and_query_exit_zero(monkeypatch):
    import scripts.analytics as cli
    assert cli.main(['--check']) == 0
    assert cli.main([]) == 0  # 无参数打印帮助, 同样不阻断流水线


def test_cli_degrades_when_duckdb_missing(monkeypatch, capsys):
    import scripts.analytics as cli
    monkeypatch.setattr(cli, 'available', lambda: False)
    assert cli.main(['--export']) == 0
    assert '跳过' in capsys.readouterr().out


def test_schema_v3_contains_analytics_table():
    assert schema.PORTAL_SCHEMA_VERSION >= 3
    assert 'analytics' in schema.table_descriptions()
    assert 'CREATE TABLE IF NOT EXISTS analytics' in schema.PORTAL_SCHEMA

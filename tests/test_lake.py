"""storage.lake 影子导出 + 全量对账回归测试 (临时 SQLite, 纯内存级规模)。"""
from __future__ import annotations

import json
import sqlite3

import pytest

from storage.lake.export import export_lake, load_manifest
from storage.lake.reconcile import reconcile_lake
from storage.lake.spec import MANIFEST_NAME, TABLES

DDL = {
    'historical_matches': '''
        CREATE TABLE historical_matches(
          match_date TEXT, league TEXT, home_team TEXT, away_team TEXT,
          home_score INTEGER, sp_had_h REAL)''',
    'odds_change_history': '''
        CREATE TABLE odds_change_history(
          match_date TEXT, league TEXT, home_team TEXT, away_team TEXT,
          odds_type TEXT, seq INTEGER, update_time TEXT,
          sporttery_match_id, h REAL, crs_data TEXT)''',
    'team_xg': '''
        CREATE TABLE team_xg(
          match_date TEXT, league TEXT, home_team TEXT, away_team TEXT,
          home_xg REAL)''',
    'team_rolling_stats': '''
        CREATE TABLE team_rolling_stats(
          match_date TEXT, sporttery_match_id INTEGER, team_name TEXT,
          is_home INTEGER, form_wr REAL)''',
    'team_elo_history': '''
        CREATE TABLE team_elo_history(
          match_date TEXT, sporttery_match_id INTEGER, team_name TEXT,
          is_home INTEGER, elo_post REAL)''',
}

ROWS = {
    'historical_matches': [
        ('2026-01-05', '英超', '曼城', '利物浦', 2, 1.8),
        ('2026-02-03', '英超', '阿森纳', '切尔西', 1, 2.4),
    ],
    'odds_change_history': [
        ('2026-01-05', '英超', '曼城', '利物浦', 'HAD', 1, '10:00', 26001, 1.85, None),
        ('2026-01-05', '英超', '曼城', '利物浦', 'HAD', 2, '11:00', 26001, None, '{"h":2}'),
        ('2026-02-03', '英超', '阿森纳', '切尔西', 'HHAD', 1, '10:00', '周日001', 2.10, None),
        ('2026-02-03', '英超', '阿森纳', '切尔西', 'HHAD', 2, '12:00', None, None, None),
    ],
    'team_xg': [
        ('2026-01-05', '英超', '曼城', '利物浦', 1.7),
        ('2026-02-03', '英超', '阿森纳', '切尔西', 2.1),
    ],
    'team_rolling_stats': [
        ('2026-01-05', 26001, '曼城', 1, 0.7),
        ('2026-01-05', 26001, '利物浦', 0, 0.5),
    ],
    'team_elo_history': [
        ('2026-01-05', 26001, '曼城', 1, 1900.0),
        ('2026-01-05', 26001, '利物浦', 0, 1850.0),
    ],
}


@pytest.fixture
def tiny_db(tmp_path):
    db = tmp_path / 'source.db'
    conn = sqlite3.connect(db)
    for name, ddl in DDL.items():
        conn.execute(ddl)
        conn.executemany('INSERT INTO %s VALUES (%s)'
                         % (name, ','.join('?' * len(ROWS[name][0]))), ROWS[name])
    conn.commit()
    conn.close()
    return db


def test_export_and_reconcile_pass(tiny_db, tmp_path):
    out = tmp_path / 'silver'
    report_file = tmp_path / 'report.json'
    manifest = export_lake(tiny_db, out)
    assert manifest['contract_version'] == 1
    assert set(manifest['tables']) == set(TABLES)
    assert (out / MANIFEST_NAME).exists()

    # 按月分区: 2026-01 / 2026-02 各一个文件
    files = manifest['tables']['odds_change_history']['files']
    assert len(files) == 2
    assert all('season=2026/month=' in f['path'] for f in files)

    report = reconcile_lake(tiny_db, out, report_path=report_file)
    assert report['ok'], report['errors']
    assert report_file.exists()
    for name in TABLES:
        t = report['tables'][name]
        assert t['exact_table_equal'] is True
        assert t['unique_key_duplicates'] == {'sqlite': 0, 'duckdb': 0}
        assert t['numeric_summary_equal'] is True
    # 混合 ID 列拆分无损: 2 个 int + 1 个 str + 1 个 NULL
    split = report['tables']['odds_change_history']['mixed_id_split']
    assert split['int_kept'] == 2 and split['str_moved'] == 1 and split['null'] == 1
    assert split['lossless'] is True
    assert load_manifest(out)['reconciliation']['ok'] is True


def test_partition_schema_uniform(tiny_db, tmp_path):
    import pyarrow.parquet as pq
    out = tmp_path / 'silver'
    export_lake(tiny_db, out)
    files = sorted((out / 'odds_change_history').glob('*/*/*.parquet'))
    schemas = [pq.read_schema(p).remove_metadata() for p in files]
    assert len(schemas) == 2
    assert schemas[0].equals(schemas[1])
    assert 'match_num' in schemas[0].names


def test_export_is_idempotent(tiny_db, tmp_path):
    out = tmp_path / 'silver'
    m1 = export_lake(tiny_db, out)
    h1 = {n: [f['sha256'] for f in t['files']] for n, t in m1['tables'].items()}
    m2 = export_lake(tiny_db, out)
    h2 = {n: [f['sha256'] for f in t['files']] for n, t in m2['tables'].items()}
    assert h1 == h2
    assert reconcile_lake(tiny_db, out)['ok'] is True


def test_reconcile_detects_content_drift(tiny_db, tmp_path):
    out = tmp_path / 'silver'
    export_lake(tiny_db, out)
    # 改动源库一行, 并同步 manifest 的源 sha256, 迫使其进入行级比对
    conn = sqlite3.connect(tiny_db)
    conn.execute("UPDATE historical_matches SET home_score=99 WHERE match_date='2026-01-05'")
    conn.commit()
    conn.close()

    from storage.lake.export import sha256_file
    manifest = load_manifest(out)
    manifest['source']['sha256'] = sha256_file(tiny_db)
    (out / MANIFEST_NAME).write_text(json.dumps(manifest, ensure_ascii=False), encoding='utf-8')

    report = reconcile_lake(tiny_db, out)
    assert report['ok'] is False
    assert report['tables']['historical_matches']['exact_table_equal'] is False
    assert any('行级内容不一致' in e for e in report['errors'])

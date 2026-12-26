"""storage.lake.query 只读查询门面回归测试 (临时 SQLite, 纯内存级规模)。"""
from __future__ import annotations

import json
import sqlite3

import pytest

from tests.test_lake import DDL, ROWS
from storage.lake.export import export_lake, sha256_file
from storage.lake.query import (
    LakeReadOnlyViolation, LakeStale, LakeUnavailable, LakeReader, validate_readonly_sql,
)
from storage.lake.spec import MANIFEST_NAME, TABLES


@pytest.fixture
def lake_dir(tmp_path):
    db = tmp_path / 'source.db'
    conn = sqlite3.connect(db)
    for name, ddl in DDL.items():
        conn.execute(ddl)
        conn.executemany('INSERT INTO %s VALUES (%s)'
                         % (name, ','.join('?' * len(ROWS[name][0]))), ROWS[name])
    conn.commit()
    conn.close()
    out = tmp_path / 'silver'
    export_lake(db, out)
    return out, db


def test_views_match_sqlite_counts(lake_dir):
    out, db = lake_dir
    sq = sqlite3.connect(db)
    with LakeReader(out, db_path=db) as lake:
        assert set(lake.manifest['tables']) == set(TABLES)
        for name in TABLES:
            n = sq.execute('SELECT count(*) FROM %s' % name).fetchone()[0]
            assert lake.count(name) == n
        # 跨月分区查询: 混合 ID 拆分出的 match_num 可正常读取
        rows = lake.query('SELECT match_num, sporttery_match_id FROM odds_change_history '
                          'WHERE match_num IS NOT NULL')
        assert rows == [{'match_num': '周日001', 'sporttery_match_id': None}]
    sq.close()


def test_read_table_columns_where_order_limit(lake_dir):
    out, db = lake_dir
    with LakeReader(out, db_path=db, verify=False) as lake:
        rows = lake.read_table('historical_matches',
                               columns=['match_date', 'home_score'],
                               where='league = ?', params=['英超'],
                               order_by='match_date DESC', limit=1)
        assert rows == [{'match_date': '2026-02-03', 'home_score': 1}]
        with pytest.raises(ValueError):
            lake.read_table('historical_matches', columns=['no_such_col'])
        with pytest.raises(ValueError):
            lake.read_table('historical_matches', order_by='home_score; DROP TABLE x')
        with pytest.raises(ValueError):
            lake.read_table('no_such_table')


def test_query_df_and_stats(lake_dir):
    out, db = lake_dir
    with LakeReader(out, db_path=db) as lake:
        df = lake.query_df('SELECT league, count(*) AS n FROM historical_matches GROUP BY 1')
        assert df['n'].sum() == 2
        stats = lake.stats()
        assert stats['contract_version'] == 1
        assert stats['tables']['historical_matches']['date_range'] == {
            'min': '2026-01-05', 'max': '2026-02-03'}


@pytest.mark.parametrize('sql', [
    "INSERT INTO historical_matches VALUES('2026-01-01','英超','a','b',1,2)",
    'DROP VIEW historical_matches',
    "SELECT * FROM read_parquet('/etc/passwd')",
    "SELECT * FROM historical_matches; SELECT 1",
    "SELECT 1; DELETE FROM historical_matches",
    "COPY historical_matches TO '/tmp/x.csv'",
    "SELECT * FROM sqlite_scan('predictions/historical_odds.db', 'historical_matches')",
    "SELECT * FROM historical_matches WHERE league = 'x' UNION SELECT * FROM read_csv('/tmp/x')",
])
def test_readonly_guard_rejects_writes_and_external_reads(sql):
    with pytest.raises(LakeReadOnlyViolation):
        validate_readonly_sql(sql)


def test_string_literals_do_not_trigger_false_positive():
    clean = validate_readonly_sql("SELECT 'DROP TABLE x' AS s, '-- set' AS c FROM historical_matches")
    assert 'historical_matches' in clean


@pytest.mark.parametrize('sql', [
    'WITH t AS (SELECT 1 AS a) SELECT * FROM t',
    'DESCRIBE SELECT * FROM historical_matches',
    'SHOW TABLES',
    'EXPLAIN SELECT count(*) FROM historical_matches',
])
def test_allowed_readonly_statements(sql):
    validate_readonly_sql(sql)


def test_stale_detection_and_allow_stale(lake_dir):
    out, db = lake_dir
    # 源库变化 → 默认拒绝
    conn = sqlite3.connect(db)
    conn.execute("UPDATE historical_matches SET home_score=99 WHERE match_date='2026-01-05'")
    conn.commit()
    conn.close()
    with pytest.raises(LakeStale):
        LakeReader(out, db_path=db).connect()
    with LakeReader(out, db_path=db, allow_stale=True) as lake:
        assert lake.count('historical_matches') == 2
    # 同步源 sha 后篡改某个 Parquet → 仍应拒绝
    m = json.loads((out / MANIFEST_NAME).read_text(encoding='utf-8'))
    m['source']['sha256'] = sha256_file(db)
    (out / MANIFEST_NAME).write_text(json.dumps(m, ensure_ascii=False), encoding='utf-8')
    p = out / 'historical_matches' / 'data.parquet'
    p.write_bytes(p.read_bytes()[:-1] + bytes([p.read_bytes()[-1] ^ 1]))
    with pytest.raises(LakeStale):
        LakeReader(out, db_path=db).connect()


def test_missing_lake_raises_unavailable(tmp_path):
    with pytest.raises(LakeUnavailable):
        LakeReader(tmp_path / 'none').connect()


def test_query_lake_shortcut(lake_dir):
    from storage.lake.query import query_lake
    out, db = lake_dir
    rows = query_lake('SELECT count(*) AS n FROM team_xg', out_dir=out, db_path=db)
    assert rows == [{'n': 2}]

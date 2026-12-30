"""P1-3: SQLite 与 DuckDB Parquet 湖仓 SQL 方言一致性回归测试。

覆盖生产链路 (backtest_ttg / lake_dc / lake_stats / verification.stats) 中
实际使用的查询形态, 并固化已知方言差异: SQLite 双引号字符串字面量在 DuckDB
会被解释为列名, 因此跨后端 SQL 必须使用单引号字面量。
"""
from __future__ import annotations

import sqlite3
import pytest

pytest.importorskip('pyarrow', reason='pyarrow 是湖仓导出依赖')
pytest.importorskip('duckdb', reason='duckdb 是湖仓查询依赖')

from storage.lake.full import export_full_lake  # noqa: E402
from storage.lake.full_query import FullLakeReader  # noqa: E402
from storage.lake.layers import LayeredLakeReader  # noqa: E402
from storage.lake.query import LakeReadOnlyViolation  # noqa: E402
from storage.sqlite import connect as db_connect  # noqa: E402


def _seed(path, tables):
    import os
    path.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(str(path))
    for ddl, rows in tables:
        c.execute(ddl)
        name = ddl.split('CREATE TABLE')[1].split('(')[0].strip()
        if rows:
            c.executemany('INSERT INTO %s VALUES (%s)'
                          % (name, ', '.join(['?'] * len(rows[0]))), rows)
    c.commit()
    c.close()


def _norm(rows):
    out = []
    for row in rows:
        vals = []
        for v in row:
            if isinstance(v, float):
                vals.append(round(v, 6))
            elif isinstance(v, bytes):
                vals.append(v.decode('utf-8', 'replace'))
            else:
                vals.append(v)
        out.append(tuple(vals))
    return out


@pytest.fixture
def dialect_env(tmp_path):
    pred = tmp_path / 'predictions'
    _seed(pred / 'historical_odds.db', [
        ('CREATE TABLE historical_matches(id INTEGER PRIMARY KEY, match_date TEXT, '
         'league TEXT, home_team TEXT, away_team TEXT, home_score INTEGER, away_score INTEGER)',
         [(1, '2026-01-05', '英超', 'A', 'B', 2, 1),
          (2, '2026-01-05', '英超', 'C', 'D', 1, 1),
          (3, '2026-01-06', '西甲', 'E', 'F', 0, 2),
          (4, '2026-01-06', '西甲', 'G', 'H', 3, 2)]),
        ('CREATE TABLE odds_change_history(id INTEGER PRIMARY KEY, match_date TEXT, '
         'odds_type TEXT, h REAL, d REAL, a REAL)',
         [(1, '2026-01-05', 'had', 1.8, 3.4, 4.5),
          (2, '2026-01-05', 'ttg', 2.1, 3.2, 4.1),
          (3, '2026-01-06', 'had', 1.5, 3.8, 6.0)]),
    ])
    _seed(pred / 'regression.db', [
        ('CREATE TABLE verify_history(id INTEGER PRIMARY KEY, verify_date TEXT, '
         'match_key TEXT, home TEXT, away TEXT, had_result TEXT, tg_hit INTEGER)',
         [(1, '2026-01-05', '周一001', 'A', 'B', '胜', 1),
          (2, '2026-01-06', '周二002', 'E', 'F', '负', 0)]),
    ])
    _seed(pred / 'portal.db', [
        ('CREATE TABLE batches(id TEXT PRIMARY KEY, match_date TEXT)',
         [('b1', '2026-01-05'), ('b2', '2026-01-06')]),
    ])
    out = tmp_path / 'lake' / 'databases'
    export_full_lake(root=tmp_path, out_dir=out)
    return tmp_path, pred / 'historical_odds.db', out


CASES = [
    ('日期范围过滤',
     'SELECT COUNT(*) AS n, AVG(home_score + away_score) AS g '
     'FROM historical_matches WHERE match_date >= ? AND match_date <= ?',
     ('2026-01-05', '2026-01-06')),
    ('联赛聚合',
     'SELECT league, COUNT(*) AS n, SUM(home_score) AS hs, SUM(away_score) AS as_ '
     'FROM historical_matches GROUP BY league ORDER BY league',
     ()),
    ('单引号字面量筛选',
     "SELECT odds_type, COUNT(*) AS n FROM odds_change_history "
     "WHERE odds_type = 'ttg' GROUP BY odds_type",
     ()),
    ('赔率均值按日聚合',
     'SELECT match_date, odds_type, ROUND(AVG(h), 4) AS avg_h '
     'FROM odds_change_history GROUP BY match_date, odds_type ORDER BY match_date, odds_type',
     ()),
    ('CASE 分桶',
     'SELECT SUM(CASE WHEN home_score > away_score THEN 1 ELSE 0 END) AS h, '
     'SUM(CASE WHEN home_score = away_score THEN 1 ELSE 0 END) AS d, '
     'SUM(CASE WHEN home_score < away_score THEN 1 ELSE 0 END) AS a '
     'FROM historical_matches',
     ()),
    ('HAVING 过滤',
     'SELECT league, COUNT(*) AS n FROM historical_matches '
     'GROUP BY league HAVING COUNT(*) >= 2 ORDER BY league',
     ()),
]


@pytest.mark.parametrize('label,sql,params', CASES, ids=[c[0] for c in CASES])
def test_sqlite_parquet_dialect_parity(dialect_env, label, sql, params):
    _root, hist_db, out = dialect_env
    con = db_connect(hist_db, read_only=True)
    try:
        expected = _norm(con.execute(sql, params).fetchall())
    finally:
        con.close()
    with FullLakeReader(out, root=_root, point_route=False) as lake:
        actual = _norm(lake.query_tuples(sql, params))
    assert actual == expected, label


def test_double_quoted_string_literal_is_rejected_in_duckdb(dialect_env):
    """固化方言差异: 跨后端 SQL 必须使用单引号表示字符串字面量。"""
    _root, _hist_db, out = dialect_env
    bad_sql = 'SELECT COUNT(*) AS n FROM odds_change_history WHERE odds_type = "ttg"'
    with FullLakeReader(out, root=_root, point_route=False) as lake:
        with pytest.raises(Exception):
            lake.query(bad_sql)
    good_sql = "SELECT COUNT(*) AS n FROM odds_change_history WHERE odds_type = 'ttg'"
    with FullLakeReader(out, root=_root, point_route=False) as lake:
        assert lake.query(good_sql) == [{'n': 1}]


def test_layered_gold_matches_sqlite_aggregation(dialect_env):
    """gold 分层聚合结果必须与 SQLite 等价聚合逐行一致。"""
    root, hist_db, out = dialect_env
    sql = ('SELECT league, COUNT(*) AS n, ROUND(AVG(home_score + away_score), 4) '
           'AS avg_total_goals FROM silver_matches '
           'WHERE home_score IS NOT NULL AND away_score IS NOT NULL '
           'GROUP BY league ORDER BY league')
    con = db_connect(hist_db, read_only=True)
    try:
        expected = _norm(con.execute(
            'SELECT league, COUNT(*) AS n, ROUND(AVG(home_score + away_score), 4) '
            'AS avg_total_goals FROM historical_matches '
            'WHERE home_score IS NOT NULL AND away_score IS NOT NULL '
            'GROUP BY league ORDER BY league'
        ).fetchall())
    finally:
        con.close()
    with LayeredLakeReader(out, root=root) as lake:
        assert _norm(lake.query_tuples(sql)) == expected
        assert 'gold_league_goal_profile' in lake.layers()['gold']
        with pytest.raises(LakeReadOnlyViolation):
            lake.query('DELETE FROM silver_matches')

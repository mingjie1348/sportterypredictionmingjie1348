"""storage.lake 全量湖仓共享夹具 + 基础导出/读取回归 (临时 SQLite, 纯内存级规模)。"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

pytest.importorskip('pyarrow', reason='pyarrow 是湖仓导出依赖')
pytest.importorskip('duckdb', reason='duckdb 是湖仓查询依赖')

from storage.lake.full import (  # noqa: E402
    FULL_MANIFEST_NAME, export_full_lake, full_lake_fresh, load_full_manifest,
)
from storage.lake.full_query import FullLakeReader  # noqa: E402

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


def write_tiny_db(db):
    """把 DDL/ROWS 写成临时 SQLite 库 (放 predictions/ 下即命名空间 historical_odds)。"""
    db = Path(db)
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db))
    try:
        for name, ddl in DDL.items():
            conn.execute(ddl)
            conn.executemany('INSERT INTO %s VALUES (%s)'
                             % (name, ','.join('?' * len(ROWS[name][0]))), ROWS[name])
        conn.commit()
    finally:
        conn.close()
    return db


@pytest.fixture
def tiny_db(tmp_path):
    return write_tiny_db(tmp_path / 'predictions' / 'historical_odds.db')


@pytest.fixture
def tiny_lake(tmp_path):
    db = write_tiny_db(tmp_path / 'predictions' / 'historical_odds.db')
    out = tmp_path / 'databases'
    export_full_lake(root=tmp_path, out_dir=out)
    return out, db


def test_export_and_alias_views(tiny_lake):
    out, _db = tiny_lake
    m = load_full_manifest(out)
    assert m is not None
    assert m['contract_version'] == 2
    assert (out / FULL_MANIFEST_NAME).is_file()
    assert set(m['databases']) == {'historical_odds'}
    tabs = m['databases']['historical_odds']['tables']
    assert set(tabs) == set(DDL)
    # 按月分区: 2026-01 / 2026-02 各一个文件
    files = tabs['odds_change_history']['files']
    assert len(files) == 2
    assert all('season=2026/month=' in f['path'] for f in files)
    # 混合类型无损拆分: sporttery_match_id → 数值列 + match_num
    assert 'match_num' in tabs['odds_change_history']['columns']
    assert full_lake_fresh(out) is True

    with FullLakeReader(out) as lake:
        for name in DDL:
            assert lake.count('historical_odds__' + name) == len(ROWS[name])
        # 无前缀别名 (兼容历史数据集 SQL)
        assert lake.count('historical_matches') == 2
        rows = lake.query('SELECT match_num, sporttery_match_id FROM odds_change_history '
                          'WHERE match_num IS NOT NULL')
        assert rows == [{'match_num': '周日001', 'sporttery_match_id': None}]


def test_partition_schema_uniform(tiny_lake):
    import pyarrow.parquet as pq
    out, _db = tiny_lake
    files = sorted((out / 'historical_odds' / 'odds_change_history').glob('*/*/*.parquet'))
    schemas = [pq.read_schema(p).remove_metadata() for p in files]
    assert len(schemas) == 2
    assert schemas[0].equals(schemas[1])
    assert 'match_num' in schemas[0].names


def test_export_is_idempotent(tiny_db, tmp_path):
    out = tmp_path / 'databases'
    m1 = export_full_lake(root=tmp_path, out_dir=out)
    h1 = {n: [f['sha256'] for f in t['files']]
          for n, t in m1['databases']['historical_odds']['tables'].items()}
    m2 = export_full_lake(root=tmp_path, out_dir=out)
    h2 = {n: [f['sha256'] for f in t['files']]
          for n, t in m2['databases']['historical_odds']['tables'].items()}
    assert h1 == h2
    assert full_lake_fresh(out) is True

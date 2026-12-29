"""storage.lake.full / full_query 全库全表 Parquet 湖仓回归测试。"""
from __future__ import annotations

import sqlite3

import pytest

pytest.importorskip('pyarrow', reason='pyarrow 是湖仓导出依赖')
pytest.importorskip('duckdb', reason='duckdb 是湖仓查询依赖')

from storage.lake.full import (  # noqa: E402
    FULL_MANIFEST_NAME, export_full_lake, full_lake_fresh, load_full_manifest,
)
from storage.lake.full_query import FullLakeReader  # noqa: E402
from storage.lake.query import LakeReadOnlyViolation  # noqa: E402


def _seed_db(path, tables):
    conn = sqlite3.connect(str(path))
    for ddl, rows in tables:
        conn.execute(ddl)
        if rows:
            cols = ', '.join(['?'] * len(rows[0]))
            conn.executemany('INSERT INTO %s VALUES (%s)'
                             % (ddl.split('CREATE TABLE')[1].split('(')[0].strip(), cols), rows)
    conn.commit()
    conn.close()


def test_export_full_lake_and_direct_parquet_query(tmp_path):
    """多库全表导出 + DuckDB 直读 Parquet + 混合类型无损拆列 + 新鲜度校验。"""
    db1 = tmp_path / 'predictions' / 'portal.db'
    db1.parent.mkdir(parents=True)
    _seed_db(db1, [(
        'CREATE TABLE batches(id TEXT PRIMARY KEY, n INTEGER)',
        [('b1', 2), ('b2', 3)],
    ), (
        'CREATE TABLE matches(batch_id TEXT, no TEXT, score REAL)',
        [('b1', '周一001', 1.5), ('b2', '周一002', None)],
    )])
    db2 = tmp_path / 'predictions' / 'history.db'
    _seed_db(db2, [(
        'CREATE TABLE mixed(id, label TEXT)',
        [(1001, 'a'), ('票号001', 'b'), (None, 'c')],
    ), (
        'CREATE TABLE empty_tbl(x INTEGER)',
        [],
    )])

    out = tmp_path / 'lake' / 'databases'
    m = export_full_lake(root=tmp_path, out_dir=out)
    assert (out / FULL_MANIFEST_NAME).is_file()
    assert m['totals']['databases'] == 2
    assert m['totals']['tables'] == 4
    assert m['totals']['rows'] == 7
    assert m['normalizations'][0]['mixed_type_split']['str_column'] == 'id_str'
    assert full_lake_fresh(out, tmp_path) is True

    with FullLakeReader(out, root=tmp_path) as lake:
        assert lake.count('portal__batches') == 2
        assert lake.count('portal__matches') == 2
        assert lake.count('history__empty_tbl') == 0
        assert lake.count('batches') == 2  # portal 无前缀别名
        mixed = lake.query('SELECT id, id_str FROM history__mixed')
        assert {'id': 1001, 'id_str': None} in mixed
        assert {'id': None, 'id_str': '票号001'} in mixed
        rows = lake.query(
            'SELECT b.id, count(m.no) AS n FROM portal__batches b '
            'JOIN portal__matches m ON b.id=m.batch_id GROUP BY 1 ORDER BY 1')
        assert rows == [{'id': 'b1', 'n': 1}, {'id': 'b2', 'n': 1}]
        with pytest.raises(LakeReadOnlyViolation):
            lake.query('DELETE FROM portal__batches')

    # 源 SQLite 变化后必须判定为过期
    conn = sqlite3.connect(str(db1))
    conn.execute("INSERT INTO batches VALUES('b3', 1)")
    conn.commit()
    conn.close()
    assert full_lake_fresh(out, tmp_path) is False
    assert load_full_manifest(out, tmp_path)['totals']['rows'] == 7


def test_export_full_lake_subset_and_namespace(tmp_path):
    """显式 db_paths 单库导出与命名空间回退。"""
    db = tmp_path / 'custom.db'
    _seed_db(db, [('CREATE TABLE t(k TEXT PRIMARY KEY, v INTEGER)', [('a', 1)])])
    out = tmp_path / 'out'
    m = export_full_lake(root=tmp_path, out_dir=out, db_paths=[db])
    assert list(m['databases']) == ['custom']
    assert m['databases']['custom']['tables']['t']['view'] == 'custom__t'
    assert full_lake_fresh(out, tmp_path) is True


def test_alias_namespaces_skip_schema_migrations(tmp_path):
    """portal 与 historical_odds 共有的系统表不注册无前缀别名, 避免视图重名。"""
    portal = tmp_path / 'predictions' / 'portal.db'
    portal.parent.mkdir(parents=True)
    _seed_db(portal, [('CREATE TABLE schema_migrations(version INTEGER)', [(1,)])])
    history = tmp_path / 'predictions' / 'historical_odds.db'
    _seed_db(history, [
        ('CREATE TABLE schema_migrations(version INTEGER)', [(1,)]),
        ('CREATE TABLE team_xg(home_xg REAL)', [(1.5,)]),
    ])
    out = tmp_path / 'databases'
    export_full_lake(root=tmp_path, out_dir=out)
    with FullLakeReader(out, root=tmp_path) as lake:
        assert lake.count('portal__schema_migrations') == 1
        assert lake.count('historical_odds__schema_migrations') == 1
        assert lake.count('team_xg') == 1


def test_frozen_namespace_survives_source_db_retirement(tmp_path):
    """退役源 SQLite 删除后, 冻结归档命名空间仍随全量导出保留且可通过湖仓查询。"""
    pred = tmp_path / 'predictions'
    pred.mkdir(parents=True)
    portal = pred / 'portal.db'
    hist = pred / 'sporttery_history.db'
    _seed_db(portal, [('CREATE TABLE batches(id TEXT PRIMARY KEY)', [('b1',)])])
    _seed_db(hist, [(
        'CREATE TABLE matches(matchDate TEXT, home TEXT, away TEXT, score TEXT)',
        [('2026-11-11', 'A', 'B', '2:1'), ('2026-11-12', 'C', 'D', '0:0')],
    )])
    out = tmp_path / 'databases'
    export_full_lake(root=tmp_path, out_dir=out)

    hist.unlink()  # 彻底退役旧库文件
    m = export_full_lake(root=tmp_path, out_dir=out)
    assert set(m['databases']) == {'portal', 'sporttery_history'}
    assert m['databases']['sporttery_history'].get('frozen_archive') is True
    assert m['databases']['sporttery_history']['tables']['matches']['rows'] == 2
    assert m['totals']['rows'] == 3
    assert full_lake_fresh(out, tmp_path) is True

    with FullLakeReader(out, root=tmp_path) as lake:
        assert lake.count('sporttery_history__matches') == 2
        assert lake.query_tuples(
            'SELECT matchDate, score FROM sporttery_history__matches ORDER BY matchDate'
        ) == [('2026-11-11', '2:1'), ('2026-11-12', '0:0')]
        assert lake.query_one('SELECT count(1) FROM sporttery_history__matches') == (2,)

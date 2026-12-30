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


def test_p02_fast_and_per_view_freshness(tmp_path):
    """P0-2: size+mtime 快检、按库/按视图粒度新鲜度、全量 sha256 复核。"""
    import os
    from storage.lake.full import full_lake_freshness, view_freshness
    from storage.lake.full_query import FullLakeReader
    from storage.lake.query import LakeStale

    pred = tmp_path / 'predictions'
    pred.mkdir(parents=True)
    db1 = pred / 'portal.db'
    db2 = pred / 'history.db'
    _seed_db(db1, [('CREATE TABLE batches(id TEXT PRIMARY KEY)', [('b1',)])])
    _seed_db(db2, [('CREATE TABLE matches(id INTEGER)', [(1,)])])
    out = tmp_path / 'lake' / 'databases'
    m = export_full_lake(root=tmp_path, out_dir=out)
    assert 'mtime_ns' in m['databases']['portal']
    assert 'mtime_ns' in m['databases']['portal']['tables']['batches']['files'][0]

    rep = full_lake_freshness(out, tmp_path)
    assert rep['fresh'] is True and rep['mode'] == 'fast_stat'
    assert full_lake_freshness(out, tmp_path, verify_full=True)['fresh'] is True

    # 仅更新 history.db: portal__batches 保持 FRESH, history__matches 变 STALE
    conn = sqlite3.connect(str(db2))
    conn.execute('INSERT INTO matches VALUES (2)')
    conn.commit()
    conn.close()
    rep = full_lake_freshness(out, tmp_path)
    assert rep['fresh'] is False
    assert rep['databases']['portal'] == 'FRESH'
    assert rep['databases']['history'] == 'STALE'
    assert rep['views']['portal__batches'] == 'FRESH'
    assert rep['views']['history__matches'] == 'STALE'
    assert view_freshness(['portal__batches'], out, tmp_path)['fresh'] is True
    with FullLakeReader(out, root=tmp_path, views=['portal__batches']) as lake:
        assert lake.count('portal__batches') == 1
    with pytest.raises(LakeStale):
        FullLakeReader(out, root=tmp_path).connect()

    # 纯 mtime 触碰不改内容: sha256 复核避免误报 STALE
    before = full_lake_freshness(out, tmp_path, databases=['history'])
    assert before['fresh'] is False  # 内容确实变了
    export_full_lake(root=tmp_path, out_dir=out)
    st = db2.stat()
    os.utime(db2, ns=(st.st_atime_ns, st.st_mtime_ns + 10 ** 9))
    assert full_lake_freshness(out, tmp_path, databases=['history'])['fresh'] is True


def test_p03_versioned_directories_pointer_and_retention(tmp_path):
    """P0-3: versions/vN + 原子指针 + 活动目录兼容 + 保留最近 2 版。"""
    from storage.lake.full import (
        POINTER_NAME, VERSIONS_DIRNAME, cleanup_old_versions,
        full_lake_freshness, lake_export_lock, read_lake_pointer, resolve_lake_dir,
    )
    from storage.lake.full_query import FullLakeReader

    pred = tmp_path / 'predictions'
    pred.mkdir(parents=True)
    db = pred / 'portal.db'
    _seed_db(db, [('CREATE TABLE t(id INTEGER)', [(1,)])])
    out = tmp_path / 'lake' / 'databases'
    versions = out / VERSIONS_DIRNAME

    for i in range(3):
        conn = sqlite3.connect(str(db))
        conn.execute('INSERT INTO t VALUES (?)', (i + 2,))
        conn.commit()
        conn.close()
        m = export_full_lake(root=tmp_path, out_dir=out, async_cleanup=False)
        assert m['version'] == 'v%d' % (i + 1)
        assert (versions / m['version'] / '_manifest.json').is_file()
        assert read_lake_pointer(out)['version'] == m['version']
        assert full_lake_freshness(out, tmp_path)['fresh'] is True
        # 活动目录保持旧布局, 旧消费者无需改动
        assert (out / '_manifest.json').is_file()
        assert (out / 'portal' / 't' / 'data.parquet').is_file()
        assert resolve_lake_dir(out) == versions / m['version']
        with FullLakeReader(out, root=tmp_path) as lake:
            assert lake.count('portal__t') == i + 2

    assert sorted(p.name for p in versions.iterdir()) == ['v2', 'v3']
    assert cleanup_old_versions(out, keep=1, async_cleanup=False) == ['v2']
    assert sorted(p.name for p in versions.iterdir()) == ['v3']
    assert (out / POINTER_NAME).is_file()

    # 跨进程锁可重入于同进程外层, 解锁后可再次获取
    with lake_export_lock(out, timeout=1):
        pass
    with lake_export_lock(out, timeout=1):
        pass


def test_p11_incremental_export_by_sha_and_partition(tmp_path):
    """P1-1: 未变库整库复用, 变更库按分区键复用, 变更表逐字段对账。"""
    from storage.lake.full import full_lake_freshness
    from storage.lake.full_query import FullLakeReader

    pred = tmp_path / 'predictions'
    pred.mkdir(parents=True)
    db1 = pred / 'portal.db'
    db2 = pred / 'history.db'
    _seed_db(db1, [('CREATE TABLE t(id INTEGER)', [(1,)])])
    _seed_db(db2, [(
        'CREATE TABLE odds(match_date TEXT, v INTEGER)',
        [('2026-01-05', 1), ('2026-02-05', 2)],
    )])
    out = tmp_path / 'lake' / 'databases'
    # 将 odds_change_history 分区策略临时套到测试表, 验证分区级复用
    import storage.lake.full as lake_full
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(lake_full, 'MONTH_PARTITION_TABLES', {('history', 'odds')})
    try:
        m1 = export_full_lake(root=tmp_path, out_dir=out)
        m2 = export_full_lake(root=tmp_path, out_dir=out, incremental=True)
        inc = m2['incremental']
        assert inc['enabled'] is True
        assert set(inc['reused_databases']) == {'portal', 'history'}
        assert inc['written_files'] == 0
        assert inc['changed_tables'] == []
        assert full_lake_freshness(out, tmp_path)['fresh'] is True

        conn = sqlite3.connect(str(db2))
        conn.execute("INSERT INTO odds VALUES('2026-01-06', 3)")
        conn.commit()
        conn.close()
        m3 = export_full_lake(root=tmp_path, out_dir=out, incremental=True)
        inc = m3['incremental']
        assert inc['reused_databases'] == ['portal']
        assert inc['rebuilt_databases'] == ['history']
        assert inc['changed_tables'] == [{
            'view': 'history__odds', 'exact_equal': True,
            'files_reused': 1, 'files_written': 1,
        }]
        assert full_lake_freshness(out, tmp_path, verify_full=True)['fresh'] is True
        with FullLakeReader(out, root=tmp_path) as lake:
            assert lake.count('history__odds') == 3
            assert lake.count('portal__t') == 1
    finally:
        monkeypatch.undo()


def test_p12_lazy_views_connection_reuse_and_point_route(tmp_path):
    """P1-2: 惰性视图注册、连接复用、唯一键点查路由 SQLite。"""
    pred = tmp_path / 'predictions'
    pred.mkdir(parents=True)
    db = pred / 'portal.db'
    _seed_db(db, [('CREATE TABLE t(id INTEGER PRIMARY KEY, v TEXT)', [(1, 'a'), (2, 'b')])])
    out = tmp_path / 'lake' / 'databases'
    export_full_lake(root=tmp_path, out_dir=out)

    with FullLakeReader(out, root=tmp_path) as lake:
        assert lake.registered_views() == []
        rows = lake.query('SELECT id, v FROM portal__t WHERE id = ?', (1,))
        assert rows == [{'id': 1, 'v': 'a'}]
        assert lake.routing_stats() == {'duckdb': 0, 'sqlite_point': 1}
        assert lake.registered_views() == []  # 点查未触发任何视图注册
        agg = lake.query('SELECT count(*) AS n FROM portal__t')
        assert agg == [{'n': 2}]
        assert lake.registered_views() == ['portal__t', 't']
        assert lake.routing_stats()['duckdb'] == 1
        # 禁用点查路由时 DuckDB 结果一致
        direct = lake.query('SELECT id, v FROM portal__t WHERE id = ?', (1,))
        assert direct == rows

    with FullLakeReader(out, root=tmp_path, point_route=False) as lake:
        assert lake.query('SELECT id, v FROM portal__t WHERE id = ?', (1,)) == rows
        assert lake.routing_stats()['duckdb'] == 1

    with FullLakeReader(out, root=tmp_path, reuse_connection=True) as a, \
            FullLakeReader(out, root=tmp_path, reuse_connection=True) as b:
        assert a.connect() is b.connect()
        assert a.query_tuples('SELECT id, v FROM portal__t ORDER BY id') == [(1, 'a'), (2, 'b')]

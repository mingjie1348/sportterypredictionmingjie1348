"""统一存储基础层 (layout / schema / store) 的契约测试。"""
from __future__ import annotations

import json
import sqlite3

import pytest

from storage import LAYOUT, PORTAL_SCHEMA_VERSION, PORTAL_TABLES, PortalStore, Store, get_store
from storage import schema
from storage.layout import (DATABASE_DOMAINS, PORTAL_SOURCE_FILENAMES,
                            SECONDARY_DB_FILENAMES, STATE_FILENAMES, get_layout)
from storage.migrations import Migration, MigrationError, migrate


# ---------------------------------------------------------------------------
# layout
# ---------------------------------------------------------------------------

def test_layout_is_single_source_of_truth(tmp_path):
    lay = get_layout(tmp_path)
    assert lay.root == tmp_path.resolve()
    assert lay.predictions == tmp_path / 'predictions'
    assert lay.primary_db == tmp_path / 'predictions' / 'portal.db'
    assert lay.regression_db == tmp_path / 'predictions' / 'regression.db'
    assert lay.baseline == tmp_path / 'baseline'


def test_layout_databases_include_primary_and_secondaries():
    dbs = LAYOUT.databases()
    assert dbs['portal'] == LAYOUT.primary_db
    assert set(dbs) == {'portal'} | set(SECONDARY_DB_FILENAMES)
    for key, name in SECONDARY_DB_FILENAMES.items():
        assert dbs[key].name == name


def test_layout_domains_and_sources_are_declared():
    assert set(DATABASE_DOMAINS) == set(SECONDARY_DB_FILENAMES.values())
    assert LAYOUT.database_domains() == DATABASE_DOMAINS
    sources = LAYOUT.portal_sources()
    assert set(sources) == set(PORTAL_SOURCE_FILENAMES)
    assert LAYOUT.state_files().keys() == set(STATE_FILENAMES)


def test_layout_rejects_unknown_keys():
    with pytest.raises(KeyError):
        LAYOUT.secondary_db('nope')
    with pytest.raises(KeyError):
        LAYOUT.portal_source('nope')
    with pytest.raises(KeyError):
        LAYOUT.state_file('nope')


def test_layout_resolve_and_is_within(tmp_path):
    lay = get_layout(tmp_path)
    assert lay.resolve('predictions/x.json') == (tmp_path / 'predictions' / 'x.json').resolve()
    assert lay.is_within(lay.predictions / 'a.db')
    assert not lay.is_within(tmp_path.parent / 'outside')


# ---------------------------------------------------------------------------
# schema
# ---------------------------------------------------------------------------

def test_portal_migrations_are_contiguous_and_checksummed():
    versions = [m.version for m in schema.PORTAL_MIGRATIONS]
    assert versions == list(range(1, len(versions) + 1))
    assert all(isinstance(m, type(schema.PORTAL_MIGRATIONS[0])) for m in schema.PORTAL_MIGRATIONS)
    assert all(m.checksum for m in schema.PORTAL_MIGRATIONS)
    assert schema.PORTAL_SCHEMA_VERSION == versions[-1] == PORTAL_SCHEMA_VERSION


def test_portal_tables_and_descriptions():
    assert list(PORTAL_TABLES) == list(schema.table_descriptions())
    assert all(isinstance(v, str) and v for v in PORTAL_TABLES.values())
    assert 'CREATE TABLE IF NOT EXISTS batches' in schema.PORTAL_SCHEMA
    assert 'CREATE INDEX' in schema.PORTAL_SCHEMA


def test_migrate_applies_portal_migrations_with_ledger(tmp_path):
    db = tmp_path / 'portal.db'
    conn = sqlite3.connect(str(db))
    done = migrate(conn, schema.PORTAL_MIGRATIONS, domain=schema.PORTAL_DOMAIN)
    assert done == [1, 2, 3]
    rows = conn.execute(
        'SELECT domain,version,name,checksum FROM schema_migrations ORDER BY version').fetchall()
    assert [r[1] for r in rows] == [1, 2, 3]
    assert all(r[0] == 'portal' for r in rows)
    assert conn.execute('PRAGMA user_version').fetchone()[0] == 3
    for t in PORTAL_TABLES:
        assert conn.execute(f'SELECT count(*) FROM {t}').fetchone()[0] == 0
    # 幂等: 二次应用无新增
    assert migrate(conn, schema.PORTAL_MIGRATIONS, domain=schema.PORTAL_DOMAIN) == []
    conn.close()


def test_migrate_rejects_fingerprint_change(tmp_path):
    conn = sqlite3.connect(str(tmp_path / 'p.db'))
    migrate(conn, (schema.PORTAL_MIGRATIONS[0],), domain='portal', target=1)
    tampered = (Migration(version=1, name='portal_core',
                          statements=('CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)',)),)
    with pytest.raises(MigrationError):
        migrate(conn, tampered, domain='portal')
    conn.close()


# ---------------------------------------------------------------------------
# store 门面
# ---------------------------------------------------------------------------

def test_get_store_and_layers():
    s = get_store()
    assert isinstance(s, Store)
    assert isinstance(s.portal, PortalStore)
    assert s.portal.db_path == LAYOUT.primary_db
    layers = s.layers()
    assert layers['primary']['count'] == 1
    assert layers['secondary']['count'] == len(SECONDARY_DB_FILENAMES)
    assert layers['portal_sources']['count'] == len(PORTAL_SOURCE_FILENAMES)
    assert layers['prediction_files']['count'] == len(LAYOUT.prediction_files())
    assert layers['state_files']['count'] == len(STATE_FILENAMES)


def test_store_connection_and_atomic_json(tmp_path):
    lay = get_layout(tmp_path)
    s = Store(lay)
    with s.connection(':memory:') as conn:
        assert conn.execute('SELECT 1').fetchone()[0] == 1
    target = 'predictions/artifacts/check.json'
    s.write_json(target, {'a': 1}, ensure_ascii=False)
    assert s.read_json(target) == {'a': 1}
    assert json.loads((lay.predictions / 'artifacts' / 'check.json').read_text(encoding='utf-8')) == {'a': 1}


def test_portal_store_build_and_payload(tmp_path):
    """用独立空布局建库, 验证迁移台账与 payload 结构。"""
    lay = get_layout(tmp_path)
    lay.predictions.mkdir(parents=True, exist_ok=True)
    s = Store(lay)
    db = tmp_path / 'portal.db'
    stats = s.portal.build(db, export=False)
    assert set(stats) == {'batches', 'matches', 'verify_detail', 'verify_stats',
                          'v2', 'recheck', 'analytics'}
    conn = sqlite3.connect(str(db))
    assert conn.execute('PRAGMA user_version').fetchone()[0] == PORTAL_SCHEMA_VERSION
    assert conn.execute('SELECT count(*) FROM schema_migrations').fetchone()[0] == len(schema.PORTAL_MIGRATIONS)
    conn.close()
    p = s.portal.read_payload(db)
    assert p['db']['primary'] is True
    assert p['db']['domain'] == schema.PORTAL_DOMAIN
    assert p['db']['schema_version'] == str(PORTAL_SCHEMA_VERSION)
    assert p['db']['table_desc'] == schema.table_descriptions()
    assert set(p['db']['layers']) == set(s.layers())
    assert p['batches'] == [] and p['backtest']['available'] is False
    assert p['analytics'] is None          # 无分析快照时优雅降级
    assert s.portal.stats(db) == {t: 0 for t in PORTAL_TABLES}


def test_portal_store_ensure_creates_missing_db(tmp_path):
    lay = get_layout(tmp_path)
    lay.predictions.mkdir(parents=True, exist_ok=True)
    s = Store(lay)
    db = tmp_path / 'later.db'
    assert not db.is_file()
    s.portal.ensure(db)
    assert db.is_file()
    assert s.portal.ensure(db) is None

from __future__ import annotations

import json
import os
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import pytest

from data import hhad_log, pred_log, snapshot_archive
from storage import json_store, sqlite as sqlite_store
from storage.backup import backup_database, list_backups, rehearse_restore
from storage.health import inspect_backups, inspect_database
from storage.migrations import (
    SCHEMA_VERSION_CATALOG, Migration, MigrationError, audit_ledger, migrate,
)


def test_sqlite_defaults_and_read_only_boundary(tmp_path):
    path = tmp_path / 'data.db'
    conn = sqlite_store.connect(path, busy_timeout=1234, synchronous='NORMAL', row_factory=sqlite3.Row)
    assert conn.execute('PRAGMA journal_mode').fetchone()[0] == 'wal'
    assert conn.execute('PRAGMA busy_timeout').fetchone()[0] == 1234
    assert conn.execute('PRAGMA synchronous').fetchone()[0] == 1
    assert conn.execute('PRAGMA foreign_keys').fetchone()[0] == 0
    conn.execute('CREATE TABLE items(value TEXT)')
    conn.execute('INSERT INTO items VALUES(?)', ('kept',))
    conn.commit()
    conn.close()

    reader = sqlite_store.connect(path, read_only=True, row_factory=sqlite3.Row)
    assert reader.execute('SELECT value FROM items').fetchone()['value'] == 'kept'
    with pytest.raises(sqlite3.OperationalError):
        reader.execute('INSERT INTO items VALUES(?)', ('blocked',))
    with pytest.raises(sqlite3.OperationalError):
        reader.execute('PRAGMA journal_mode=DELETE')
    reader.close()
    with pytest.raises(FileNotFoundError):
        sqlite_store.connect(tmp_path / 'missing.db', read_only=True)


def test_nested_transaction_rolls_back_only_inner_work(tmp_path):
    conn = sqlite_store.connect(tmp_path / 'tx.db')
    conn.execute('CREATE TABLE items(value INTEGER)')
    conn.commit()
    with sqlite_store.transaction(conn, immediate=True):
        conn.execute('INSERT INTO items VALUES(1)')
        with pytest.raises(RuntimeError):
            with sqlite_store.transaction(conn):
                conn.execute('INSERT INTO items VALUES(2)')
                raise RuntimeError('inner')
        assert conn.execute('SELECT value FROM items').fetchall() == [(1,)]
    assert conn.execute('SELECT value FROM items').fetchall() == [(1,)]
    with pytest.raises(RuntimeError):
        with sqlite_store.transaction(conn, immediate=True):
            conn.execute('INSERT INTO items VALUES(3)')
            raise RuntimeError('outer')
    assert conn.execute('SELECT value FROM items').fetchall() == [(1,)]
    conn.close()


def test_migrations_are_domain_aware_and_ordered():
    conn = sqlite3.connect(':memory:')
    alpha = (
        Migration(1, 'alpha_base', statements=('CREATE TABLE alpha(id INTEGER)',)),
        Migration(2, 'alpha_index', statements=('CREATE INDEX alpha_id ON alpha(id)',)),
    )
    beta = (Migration(1, 'beta_base', statements=('CREATE TABLE beta(id INTEGER)',)),)
    assert migrate(conn, alpha, domain='alpha', target=1) == [1]
    assert migrate(conn, beta, domain='beta') == [1]
    assert conn.execute('PRAGMA user_version').fetchone()[0] == 1
    assert migrate(conn, alpha, domain='alpha') == [2]
    assert conn.execute('PRAGMA user_version').fetchone()[0] == 2
    assert conn.execute('SELECT domain, version FROM schema_migrations ORDER BY domain, version').fetchall() == [
        ('alpha', 1), ('alpha', 2), ('beta', 1)]
    assert migrate(conn, alpha, domain='alpha') == []
    conn.close()


def test_migration_rejects_changed_fingerprint():
    conn = sqlite3.connect(':memory:')
    migrate(conn, (Migration(1, 'base', statements=('CREATE TABLE items(id INTEGER)',)),), domain='core')
    with pytest.raises(MigrationError, match='指纹'):
        migrate(conn, (Migration(1, 'base', statements=('CREATE TABLE items(id TEXT)',)),), domain='core')
    conn.execute("UPDATE schema_migrations SET checksum='tampered' WHERE domain='core'")
    with pytest.raises(MigrationError, match='指纹'):
        migrate(conn, (Migration(1, 'base', statements=('CREATE TABLE items(id INTEGER)',)),), domain='core')
    conn.close()


def test_schema_version_catalog_matches_current_definitions():
    import sporttery_history
    import v215_simulate as sim
    from scripts import build_historical_odds as historical
    from storage.schema import portal_migrations
    from verification.migrations import VERIFICATION_MIGRATIONS

    definitions = {
        'portal': portal_migrations(),
        'historical_base': historical._BASE_MIGRATIONS,
        'historical_derived': historical._DERIVED_MIGRATIONS,
        'pred_snapshots': pred_log._SCHEMA_MIGRATIONS,
        'snapshot_archive': snapshot_archive._SCHEMA_MIGRATIONS,
        'hhad_backtest': hhad_log._SCHEMA_MIGRATIONS,
        'sim_bets': sim._SIM_MIGRATIONS,
        'verification': VERIFICATION_MIGRATIONS,
        'sporttery_history': sporttery_history._HISTORY_MIGRATIONS,
    }
    assert {domain: max(item.version for item in migrations)
            for domain, migrations in definitions.items()} == SCHEMA_VERSION_CATALOG


def test_migration_ledger_audit_reports_healthy_domains():
    conn = sqlite3.connect(':memory:')
    migrate(conn, (
        Migration(1, 'base', statements=('CREATE TABLE items(id INTEGER)',)),
        Migration(2, 'items_index', statements=('CREATE INDEX items_id ON items(id)',)),
    ), domain='core')
    migrate(conn, (Migration(1, 'audit_base', statements=('CREATE TABLE audit(id INTEGER)',)),),
            domain='audit')

    report = audit_ledger(conn)
    assert report['status'] == 'ok'
    assert report['ledger_present'] is True
    assert report['fingerprint_scope'] == 'format_only'
    assert report['migration_count'] == 3
    assert report['user_version'] == report['expected_user_version'] == 2
    assert [item['domain'] for item in report['domains']] == ['audit', 'core']
    assert all(item['status'] == 'ok' for item in report['domains'])
    conn.close()


def test_migration_ledger_audit_compares_code_versions():
    conn = sqlite3.connect(':memory:')
    migrate(conn, (
        Migration(1, 'base', statements=('CREATE TABLE items(id INTEGER)',)),
        Migration(2, 'items_index', statements=('CREATE INDEX items_id ON items(id)',)),
    ), domain='core')

    pending = audit_ledger(conn, expected_versions={'core': 3})
    assert pending['status'] == 'warn'
    assert pending['fingerprint_scope'] == 'format_and_versions'
    assert pending['expected_domains'] == [{
        'domain': 'core', 'status': 'warn', 'current_version': 2, 'code_version': 3,
    }]
    future = audit_ledger(conn, expected_versions={'core': 1})
    assert future['status'] == 'fail'
    assert any('高于当前代码要求' in error for error in future['errors'])
    conn.close()


@pytest.mark.parametrize(('statement', 'message'), [
    ("UPDATE schema_migrations SET checksum='tampered' WHERE version=1", 'checksum'),
    ("UPDATE schema_migrations SET name='Invalid' WHERE version=1", '名称'),
    ("UPDATE schema_migrations SET applied_at='' WHERE version=1", 'applied_at'),
    ("UPDATE schema_migrations SET applied_at='not-a-time' WHERE version=1", 'applied_at'),
    ('DELETE FROM schema_migrations WHERE version=1', '不连续'),
    ('PRAGMA user_version=99', 'user_version=99'),
])
def test_migration_ledger_audit_detects_drift(statement, message):
    conn = sqlite3.connect(':memory:')
    migrate(conn, (
        Migration(1, 'base', statements=('CREATE TABLE items(id INTEGER)',)),
        Migration(2, 'items_index', statements=('CREATE INDEX items_id ON items(id)',)),
    ), domain='core')
    conn.execute(statement)
    conn.commit()

    report = audit_ledger(conn)
    assert report['status'] == 'fail'
    assert any(message in error for error in report['errors'])
    conn.close()


def test_migration_ledger_audit_handles_missing_and_empty_ledgers():
    conn = sqlite3.connect(':memory:')
    missing = audit_ledger(conn)
    assert missing['status'] == 'warn'
    assert missing['ledger_present'] is False
    conn.execute('PRAGMA user_version=9')
    unmanaged = audit_ledger(conn)
    assert unmanaged['status'] == 'fail'
    assert any('缺少迁移台账' in error for error in unmanaged['errors'])
    conn.execute('PRAGMA user_version=0')
    conn.execute('''CREATE TABLE schema_migrations(
        domain TEXT, version INTEGER, name TEXT, checksum TEXT, applied_at TEXT)''')
    empty = audit_ledger(conn)
    assert empty['status'] == 'warn'
    assert empty['ledger_present'] is True
    conn.execute('PRAGMA user_version=2')
    stale = audit_ledger(conn)
    assert stale['status'] == 'fail'
    assert any('台账为空' in error for error in stale['errors'])
    conn.close()


def test_migration_ledger_audit_detects_duplicate_versions():
    conn = sqlite3.connect(':memory:')
    conn.execute('''CREATE TABLE schema_migrations(
        domain TEXT, version INTEGER, name TEXT, checksum TEXT, applied_at TEXT)''')
    row = ('core', 1, 'base', 'a' * 64, '2026-11-26T00:00:00+00:00')
    conn.executemany('INSERT INTO schema_migrations VALUES(?,?,?,?,?)', [row, row])
    conn.execute('PRAGMA user_version=1')
    report = audit_ledger(conn)
    assert report['status'] == 'fail'
    assert report['domains'][0]['status'] == 'fail'
    assert any('重复迁移版本 1' in error for error in report['errors'])
    conn.close()


def test_migration_failure_rolls_back_all_statements():
    conn = sqlite3.connect(':memory:')
    migrations = (
        Migration(1, 'base', statements=('CREATE TABLE items(id INTEGER)',)),
        Migration(2, 'broken', statements=(
            'CREATE INDEX items_id ON items(id)',
            'INVALID SQL',
        )),
    )
    with pytest.raises(sqlite3.Error):
        migrate(conn, migrations, domain='core')
    assert conn.execute("SELECT name FROM sqlite_master WHERE name='items'").fetchone() is None
    assert conn.execute("SELECT name FROM sqlite_master WHERE name='schema_migrations'").fetchone() is None
    conn.close()


def test_migration_rejects_unmanaged_user_version():
    conn = sqlite3.connect(':memory:')
    conn.execute('PRAGMA user_version=9')
    with pytest.raises(MigrationError, match='user_version'):
        migrate(conn, (Migration(1, 'base', statements=('CREATE TABLE items(id INTEGER)',)),))
    conn.close()


def test_atomic_json_preserves_previous_file_on_invalid_payload(tmp_path):
    path = tmp_path / 'value.json'
    json_store.atomic_write_json(path, {'value': 1})
    with pytest.raises(ValueError):
        json_store.atomic_write_json(path, {'value': float('nan')})
    assert json_store.read_json(path) == {'value': 1}
    assert list(tmp_path.glob('*.tmp')) == []


def test_atomic_json_supports_concurrent_writers(tmp_path):
    path = tmp_path / 'value.json'

    def write(index):
        json_store.atomic_write_json(path, {'value': index}, indent=None)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(write, range(40)))
    payload = json_store.read_json(path)
    assert 0 <= payload['value'] < 40
    assert list(tmp_path.glob('*.tmp')) == []


def test_atomic_json_cleans_temp_file_when_replace_fails(tmp_path, monkeypatch):
    path = tmp_path / 'value.json'
    json_store.atomic_write_json(path, {'value': 1})

    def fail_replace(*_args):
        raise OSError('replace failed')

    monkeypatch.setattr(json_store.os, 'replace', fail_replace)
    with pytest.raises(OSError, match='replace failed'):
        json_store.atomic_write_json(path, {'value': 2})
    assert json_store.read_json(path) == {'value': 1}
    assert list(tmp_path.glob('*.tmp')) == []


def test_online_backup_is_readable_and_retention_is_scoped(tmp_path):
    source = tmp_path / 'source.db'
    backups = tmp_path / 'backups'
    conn = sqlite_store.connect(source)
    conn.execute('CREATE TABLE items(value INTEGER)')
    conn.executemany('INSERT INTO items VALUES(?)', [(1,), (2,)])
    conn.commit()
    conn.close()

    first = backup_database(source, backups, prefix='unit', keep=2)
    second = backup_database(source, backups, prefix='unit', keep=2)
    unrelated = backups / 'other.db'
    unrelated.write_bytes(b'keep')
    check = sqlite3.connect(second)
    assert check.execute('PRAGMA quick_check').fetchone()[0] == 'ok'
    assert check.execute('SELECT value FROM items ORDER BY value').fetchall() == [(1,), (2,)]
    check.close()
    backup_database(source, backups, prefix='unit', keep=2)
    assert not first.exists()
    assert second.exists()
    assert unrelated.read_bytes() == b'keep'
    assert len(list(backups.glob('unit_*.db'))) == 2


def test_restore_rehearsal_uses_backup_snapshot_without_mutating_source(tmp_path):
    source = tmp_path / 'source.db'
    backups = tmp_path / 'backups'
    conn = sqlite_store.connect(source)
    conn.execute('CREATE TABLE items(value INTEGER)')
    conn.executemany('INSERT INTO items VALUES(?)', [(1,), (2,)])
    conn.commit()
    conn.close()
    backup = backup_database(source, backups, prefix='regression')

    conn = sqlite_store.connect(source)
    conn.execute('INSERT INTO items VALUES(3)')
    conn.commit()
    conn.close()
    before = source.read_bytes()

    rehearsal = rehearse_restore(backup, full=True)
    assert rehearsal['status'] == 'ok'
    assert rehearsal['integrity_check'] == ['ok']
    assert rehearsal['migration_audit']['status'] == 'warn'
    assert rehearsal['table_counts'] == {'items': 2}
    assert rehearsal['row_count'] == 2
    assert rehearsal['temporary'] is True
    assert source.read_bytes() == before


def test_backup_health_reports_missing_stale_and_corrupt_backups(tmp_path):
    backups = tmp_path / 'backups'
    missing = inspect_backups(backups, restore_check=True)
    assert missing['status'] == 'warn'
    assert missing['count'] == 0
    assert missing['latest'] is None

    backups.mkdir()
    stale = backups / 'regression_20260101_000000.db'
    conn = sqlite3.connect(stale)
    conn.execute('CREATE TABLE items(value INTEGER)')
    conn.close()
    old = 1_700_000_000
    os.utime(stale, (old, old))
    report = inspect_backups(backups, max_age_hours=48)
    assert report['status'] == 'warn'
    assert report['latest']['name'] == stale.name
    assert report['latest']['age_hours'] > 48
    assert any('超过' in warning for warning in report['warnings'])

    stale.write_bytes(b'not a sqlite database')
    corrupt = inspect_backups(backups, restore_check=True)
    assert corrupt['status'] == 'fail'
    assert corrupt['errors']
    assert 'restore_rehearsal' not in corrupt


@pytest.mark.parametrize('value', [0, -1, float('nan'), float('inf'), True, '48'])
def test_backup_health_rejects_invalid_max_age(tmp_path, value):
    with pytest.raises(ValueError, match='max_age_hours'):
        inspect_backups(tmp_path, max_age_hours=value)


def test_storage_doctor_json_restore_check_is_read_only_for_workspace(tmp_path, capsys):
    from scripts import storage_doctor

    pred_dir = tmp_path / 'predictions'
    pred_dir.mkdir()
    from storage.schema import PORTAL_DOMAIN, PORTAL_MIGRATIONS
    portal = sqlite_store.connect(pred_dir / 'portal.db')
    migrate(portal, PORTAL_MIGRATIONS, domain=PORTAL_DOMAIN)
    portal.close()
    for name in ('historical_odds.db', 'regression.db', 'pred_snapshots.db',
                 'hhad_backtest.db', 'sporttery_history.db'):
        conn = sqlite_store.connect(pred_dir / name)
        conn.execute('CREATE TABLE probe(value INTEGER)')
        conn.execute('INSERT INTO probe VALUES(1)')
        conn.commit()
        conn.close()
    backup = backup_database(pred_dir / 'regression.db', pred_dir / 'backups')
    before = {path.name: path.read_bytes() for path in pred_dir.glob('*.db')}

    rc = storage_doctor.main(['--workspace', str(tmp_path), '--restore-check', '--json'])
    report = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert report['schema'] == 'storage.health.v3'
    assert report['production_changed'] is False
    assert report['restore_rehearsal_writes_temp_only'] is True
    assert report['backup']['latest']['name'] == backup.name
    assert report['backup']['restore_rehearsal']['status'] == 'ok'
    assert {path.name: path.read_bytes() for path in pred_dir.glob('*.db')} == before
    assert list_backups(pred_dir / 'backups') == [backup]


def test_health_detects_migration_drift_without_mutating_database(tmp_path):
    path = tmp_path / 'items.db'
    conn = sqlite_store.connect(path)
    migrate(conn, (
        Migration(1, 'base', statements=('CREATE TABLE items(id INTEGER)',)),
        Migration(2, 'items_index', statements=('CREATE INDEX items_id ON items(id)',)),
    ), domain='core')
    conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    conn.close()
    before = path.read_bytes()

    healthy = inspect_database(path, 'items')
    assert healthy['status'] == 'ok'
    assert healthy['migration_audit']['status'] == 'ok'
    assert path.read_bytes() == before

    conn = sqlite_store.connect(path)
    conn.execute("UPDATE schema_migrations SET checksum='tampered' WHERE version=1")
    conn.commit()
    conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    conn.close()
    before = path.read_bytes()

    drifted = inspect_database(path, 'items')
    assert drifted['status'] == 'fail'
    assert drifted['migration_audit']['status'] == 'fail'
    assert any('checksum' in error for error in drifted['errors'])
    assert path.read_bytes() == before


def test_health_warns_when_database_domains_are_behind_code(tmp_path):
    path = tmp_path / 'pred_snapshots.db'
    conn = sqlite_store.connect(path)
    migrate(conn, (Migration(1, 'base', statements=('CREATE TABLE items(id INTEGER)',)),),
            domain='pred_snapshots')
    conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    conn.close()
    before = path.read_bytes()

    report = inspect_database(path, 'pred_snapshots')
    expected = {item['domain']: item for item in report['migration_audit']['expected_domains']}
    assert report['status'] == 'warn'
    assert report['migration_audit']['status'] == 'warn'
    assert expected['pred_snapshots']['status'] == 'warn'
    assert expected['pred_snapshots']['current_version'] == 1
    assert expected['pred_snapshots']['code_version'] == SCHEMA_VERSION_CATALOG['pred_snapshots']
    assert expected['snapshot_archive']['current_version'] == 0
    assert any('迁移待应用' in warning for warning in report['warnings'])
    assert path.read_bytes() == before


def test_backup_health_and_restore_reject_migration_drift(tmp_path):
    source = tmp_path / 'source.db'
    backups = tmp_path / 'backups'
    conn = sqlite_store.connect(source)
    migrate(conn, (Migration(1, 'base', statements=('CREATE TABLE items(id INTEGER)',)),),
            domain='core')
    conn.close()
    backup = backup_database(source, backups)
    conn = sqlite3.connect(backup)
    conn.execute("UPDATE schema_migrations SET checksum='tampered'")
    conn.commit()
    conn.close()

    rehearsal = rehearse_restore(backup)
    assert rehearsal['status'] == 'fail'
    assert rehearsal['migration_audit']['status'] == 'fail'
    report = inspect_backups(backups, restore_check=True)
    assert report['status'] == 'fail'
    assert report['latest']['migration_audit']['status'] == 'fail'
    assert any('迁移台账' in error for error in report['errors'])
    assert 'restore_rehearsal' not in report


def test_health_reports_orphans_without_mutating_database(tmp_path):
    path = tmp_path / 'historical_odds.db'
    conn = sqlite_store.connect(path)
    conn.execute('CREATE TABLE historical_matches(id INTEGER PRIMARY KEY)')
    conn.execute('CREATE TABLE odds_change_history(match_db_id INTEGER)')
    conn.execute('INSERT INTO odds_change_history VALUES(999)')
    conn.commit()
    conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    before = path.read_bytes()
    conn.close()

    report = inspect_database(path, 'historical_odds')
    orphan = next(item for item in report['orphan_checks']
                  if item['name'] == 'odds_change_history_missing_match')
    assert orphan['count'] == 1
    assert report['status'] == 'warn'
    assert path.read_bytes() == before


def _prediction(match_key, date):
    return {
        'engine_version': 'test',
        'saved_at': '2026-11-25 12:00:00',
        'meta': {match_key: {'home': 'Home', 'away': 'Away', 'league': 'Test',
                             'match_date': date}},
        'results': {match_key: {'prob_state': {'had': {'final': [0.5, 0.3, 0.2]}},
                                'HAD': {'dir': '胜', 'odds': 2.0, 'conf': '★★★',
                                        'had_open': True}}},
    }


def _star_prediction(saved_at='2026-11-25 12:00:00'):
    data = {
        'engine_version': 'test',
        'saved_at': saved_at,
        'meta': {},
        'results': {},
    }
    for index, key in enumerate(('A', 'B', 'C', 'D'), start=1):
        data['meta'][key] = {
            'home': f'Home{index}', 'away': f'Away{index}', 'league': 'Test',
            'match_date': '2026-11-25',
        }
        data['results'][key] = {
            'prob_state': {
                'had': {'final': [0.5, 0.3, 0.2]},
                'hhad': {'final_probs': [0.45, 0.3, 0.25]},
                'plays': {
                    'total_goals': {'probs': {'0': 0.1, '1': 0.2, '2': 0.3, '3+': 0.4}},
                    'score': {'probs': {'1-0': 0.2, '0-0': 0.15, '2-1': 0.1}},
                    'half_full': {'probs': {'胜胜': 0.35, '平负': 0.15, '负负': 0.1}},
                },
            },
            'HAD': {'dir': '胜', 'odds': 2.0, 'conf': '★★★★½',
                    'conf_old': '★★★★', 'had_open': True},
            'HHAD': {'dir': '让胜', 'odds': 1.8, 'conf': '★★★★',
                     'handicap': -1.0, 'p': '45.0% 30.0% 25.0%'},
            'total_goals': {'main': '3+(40.0%)'},
            'half_full': {'main': '胜胜(35.0%)'},
            'sporttery_pools': {
                'ttg': [{'option': '3+', 'prob': 40.0, 'odds': 3.0 + index / 10},
                        {'option': '2', 'prob': 20.0, 'odds': 5.0}],
                'hafu': [{'option': '胜胜', 'prob': 35.0, 'odds': 4.5},
                         {'option': '平负', 'prob': 10.0, 'odds': 12.0}],
                'crs': [{'option': '1-0', 'prob': 12.0, 'odds': 8.0},
                        {'option': '0-0', 'prob': 8.0, 'odds': 10.0}],
            },
        }
    return data


def test_pred_log_batch_rolls_back_when_outer_transaction_fails(tmp_path, monkeypatch):
    path = tmp_path / 'pred_snapshots.db'
    monkeypatch.setattr(pred_log, 'db_path', lambda: str(path))
    monkeypatch.setattr(pred_log, 'history_db_path', lambda: str(tmp_path / 'missing_history.db'))
    conn = pred_log.connect(str(path))
    conn.close()
    data = _prediction('A', '2026-11-25')
    data['results']['B'] = _prediction('B', '2026-11-25')['results']['B']
    data['meta']['B'] = _prediction('B', '2026-11-25')['meta']['B']
    real_transaction = sqlite_store.transaction

    @contextmanager
    def fail_outer(connection, *, immediate=False):
        with real_transaction(connection, immediate=immediate):
            yield
            if immediate:
                raise RuntimeError('commit failed')

    monkeypatch.setattr(pred_log, 'connect', lambda *_args: sqlite_store.connect(path))
    monkeypatch.setattr(pred_log, 'transaction', fail_outer)
    stats = pred_log.log_pred_snapshots(data)
    assert stats['written'] == 0
    assert stats['ok_matches'] == 0
    assert stats['failed'][-1]['match_key'] == '<batch>'
    conn = sqlite_store.connect(path, read_only=True)
    assert conn.execute('SELECT COUNT(*) FROM pred_snapshots').fetchone()[0] == 0
    conn.close()


def test_pred_log_match_savepoint_keeps_other_matches(tmp_path, monkeypatch):
    path = tmp_path / 'pred_snapshots.db'
    monkeypatch.setattr(pred_log, 'db_path', lambda: str(path))
    monkeypatch.setattr(pred_log, 'history_db_path', lambda: str(tmp_path / 'missing_history.db'))
    data = _prediction('A', '2026-11-25')
    data['results']['B'] = _prediction('B', '2026-11-25')['results']['B']
    data['meta']['B'] = _prediction('B', '2026-11-25')['meta']['B']
    original = pred_log._build_rows

    def fail_second(match_key, *args, **kwargs):
        if match_key == 'B':
            raise RuntimeError('bad match')
        return original(match_key, *args, **kwargs)

    monkeypatch.setattr(pred_log, '_build_rows', fail_second)
    stats = pred_log.log_pred_snapshots(data)
    assert stats['ok_matches'] == 1
    assert stats['written'] == 1
    assert stats['failed'][0]['match_key'] == 'B'
    conn = sqlite_store.connect(path, read_only=True)
    assert conn.execute('SELECT match_key FROM pred_snapshots').fetchall() == [('A',)]
    conn.close()


def test_archive_domain_can_initialize_shared_database_first(tmp_path):
    path = tmp_path / 'pred_snapshots.db'
    archive = snapshot_archive.connect(str(path))
    archive.close()
    snapshots = pred_log.connect(str(path))
    rows = snapshots.execute('SELECT domain, version FROM schema_migrations ORDER BY domain, version').fetchall()
    assert rows == [('pred_snapshots', 1), ('pred_snapshots', 2), ('pred_snapshots', 3),
                    ('snapshot_archive', 1), ('snapshot_archive', 2),
                    ('snapshot_archive', 3)]
    snapshots.close()


def test_archive_write_failure_rolls_back_run_rows_and_tickets(tmp_path, monkeypatch):
    path = tmp_path / 'pred_snapshots.db'
    pred_log.connect(str(path)).close()
    conn = snapshot_archive.connect(str(path))
    data = _prediction('A', '2026-11-25')
    monkeypatch.setattr(snapshot_archive, 'build_candidates',
                        lambda *_args: [{'key': 'A', 'option': '胜'}])
    monkeypatch.setattr(snapshot_archive, 'build_all_bets', lambda *_args: [{
        'kind': 'single', 'bet_type': '单关', 'legs': 1, 'stake': None,
        'multiplier': None, 'total_odds': 2.0, 'potential_payout': None,
        'matches': [{'key': 'A', 'market': 'HAD', 'option': '胜', 'odds': 2.0}],
    }])

    def fail_ticket(*_args):
        raise RuntimeError('ticket failed')

    monkeypatch.setattr(snapshot_archive, '_ticket_key', fail_ticket)
    with pytest.raises(RuntimeError, match='ticket failed'):
        snapshot_archive.archive_pred_data(data, conn=conn)
    assert conn.execute('SELECT COUNT(*) FROM snapshot_runs').fetchone()[0] == 0
    assert conn.execute('SELECT COUNT(*) FROM star_snapshots').fetchone()[0] == 0
    assert conn.execute('SELECT COUNT(*) FROM pred_row_archive').fetchone()[0] == 0
    conn.close()


def test_archive_uses_caller_savepoint_without_committing_outer_transaction(tmp_path, monkeypatch):
    path = tmp_path / 'pred_snapshots.db'
    pred_log.connect(str(path)).close()
    conn = snapshot_archive.connect(str(path))
    data = _prediction('A', '2026-11-25')
    monkeypatch.setattr(snapshot_archive, 'build_candidates', lambda *_args: [])
    monkeypatch.setattr(snapshot_archive, 'build_all_bets', lambda *_args: [])
    with pytest.raises(RuntimeError, match='outer failed'):
        with sqlite_store.transaction(conn, immediate=True):
            assert snapshot_archive.archive_pred_data(data, conn=conn)['reused'] is False
            raise RuntimeError('outer failed')
    assert conn.execute('SELECT COUNT(*) FROM snapshot_runs').fetchone()[0] == 0
    assert conn.execute('SELECT COUNT(*) FROM star_snapshots').fetchone()[0] == 0
    assert snapshot_archive.archive_pred_data(data, conn=conn)['reused'] is False
    assert conn.execute('SELECT COUNT(*) FROM snapshot_runs').fetchone()[0] == 1
    conn.close()


def test_ticket_caliber_requires_valid_changed_conf_old_and_valid_stars():
    data = _star_prediction()
    data['results'] = {'A': data['results']['A']}
    assert snapshot_archive.detect_ticket_caliber(data) == snapshot_archive.TICKET_CALIBER_MIXED

    had = data['results']['A']['HAD']
    had['conf_old'] = None
    assert snapshot_archive.detect_ticket_caliber(data) == snapshot_archive.TICKET_CALIBER_UNKNOWN
    had['conf_old'] = 'not-stars'
    assert snapshot_archive.detect_ticket_caliber(data) == snapshot_archive.TICKET_CALIBER_UNKNOWN
    had['conf_old'] = had['conf']
    assert snapshot_archive.detect_ticket_caliber(data) == snapshot_archive.TICKET_CALIBER_UNKNOWN

    had['conf_old'] = '★★★★'
    data['results']['A']['HHAD']['conf'] = 'not-stars'
    assert snapshot_archive.detect_ticket_caliber(data) == snapshot_archive.TICKET_CALIBER_POST_SWOT
    had['conf'] = 'not-stars'
    data['results']['A']['HHAD']['conf'] = '★★★★'
    assert snapshot_archive.detect_ticket_caliber(data) == snapshot_archive.TICKET_CALIBER_PRE_SWOT


def test_archive_memory_defaults_to_pre_swot(tmp_path):
    path = tmp_path / 'pred_snapshots.db'
    pred_log.connect(str(path)).close()
    conn = snapshot_archive.connect(str(path))
    archived = snapshot_archive.archive_pred_data(_star_prediction(), conn=conn)
    row = conn.execute(
        'SELECT stars_caliber, ticket_caliber FROM snapshot_runs WHERE run_id=?',
        (archived['run_id'],)).fetchone()
    assert row == (pred_log.STARS_CALIBER_PRE_SWOT,
                   snapshot_archive.TICKET_CALIBER_PRE_SWOT)
    conn.close()


def test_archive_reuse_rejects_conflicting_calibers(tmp_path):
    path = tmp_path / 'pred_snapshots.db'
    pred_log.connect(str(path)).close()
    conn = snapshot_archive.connect(str(path))
    data = _star_prediction()
    archived = snapshot_archive.archive_pred_data(data, conn=conn)
    with pytest.raises(ValueError, match='stars_caliber'):
        snapshot_archive.archive_pred_data(
            data, conn=conn, stars_caliber=pred_log.STARS_CALIBER_POST_SWOT)
    with pytest.raises(ValueError, match='ticket_caliber'):
        snapshot_archive.archive_pred_data(
            data, conn=conn, ticket_caliber=snapshot_archive.TICKET_CALIBER_MIXED)
    assert conn.execute('SELECT COUNT(*) FROM snapshot_runs').fetchone()[0] == 1
    assert conn.execute(
        'SELECT stars_caliber, ticket_caliber FROM snapshot_runs WHERE run_id=?',
        (archived['run_id'],)).fetchone() == ('pre_swot', 'pre_swot')
    conn.close()


def test_archive_reuse_rejects_changed_source_content(tmp_path):
    path = tmp_path / 'pred_snapshots.db'
    pred_log.connect(str(path)).close()
    conn = snapshot_archive.connect(str(path))
    data = _star_prediction()
    source = tmp_path / 'pred_20261125.json'
    json_store.atomic_write_json(source, data)
    archived = snapshot_archive.archive_pred_data(
        data, source_path=str(source), conn=conn, stars_caliber='post_swot')

    data['results']['A']['HAD']['conf'] = '★★★★'
    json_store.atomic_write_json(source, data)
    with pytest.raises(ValueError, match='source_sha1'):
        snapshot_archive.archive_pred_data(
            data, source_path=str(source), conn=conn, stars_caliber='post_swot')
    bound = snapshot_archive.bind_existing_runs(conn, [archived['run_id']])
    assert bound[0][2]['error'] == 'source_sha1_mismatch'
    assert conn.execute('SELECT COUNT(*) FROM snapshot_runs').fetchone()[0] == 1
    conn.close()


def test_archive_file_marks_each_market_caliber_and_special_ticket_not_applicable(tmp_path):
    path = tmp_path / 'pred_snapshots.db'
    pred_log.connect(str(path)).close()
    conn = snapshot_archive.connect(str(path))
    data = _star_prediction()
    source = tmp_path / 'pred_20261125.json'
    json_store.atomic_write_json(source, data)

    archived = snapshot_archive.archive_pred_data(
        data, source_path=str(source), conn=conn)
    run_id = archived['run_id']
    assert archived['star_rows'] == 20
    rows = conn.execute(
        'SELECT market, stars, stars_caliber FROM star_snapshots WHERE run_id=?',
        (run_id,)).fetchall()
    by_market = {market: (stars, caliber) for market, stars, caliber in rows}
    assert by_market['HAD'] == (4.5, pred_log.STARS_CALIBER_POST_SWOT)
    assert by_market['HHAD'] == (4.0, pred_log.STARS_CALIBER_PRE_SWOT)
    for market in ('TTG', 'CRS', 'HAFU'):
        assert by_market[market] == (None, None)

    inputs = snapshot_archive.load_star_inputs(conn, run_id)
    assert len(inputs) == 8
    assert {value['had_stars_caliber'] for value in inputs.values()} == {
        pred_log.STARS_CALIBER_POST_SWOT}
    assert {value['hhad_stars_caliber'] for value in inputs.values()} == {
        pred_log.STARS_CALIBER_PRE_SWOT}
    assert conn.execute(
        'SELECT ticket_caliber FROM snapshot_runs WHERE run_id=?', (run_id,)).fetchone()[0] == \
        snapshot_archive.TICKET_CALIBER_MIXED

    special = conn.execute(
        "SELECT members_json, ticket_caliber FROM ticket_snapshots "
        "WHERE run_id=? AND kind='special'", (run_id,)).fetchall()
    assert len(special) == 3
    for raw, caliber in special:
        members = json.loads(raw)
        assert caliber is None
        assert len(members) == 4
        assert all(member['conf'] is None and member['star_score'] is None
                   for member in members)
        assert all(member['prob'] is not None for member in members)
    assert snapshot_archive.detect_ticket_caliber(
        data, pred_log.STARS_CALIBER_POST_SWOT) == snapshot_archive.TICKET_CALIBER_MIXED
    assert snapshot_archive.detect_ticket_caliber(data) == snapshot_archive.TICKET_CALIBER_MIXED
    for result in data['results'].values():
        del result['HAD']['conf_old']
    assert snapshot_archive.detect_ticket_caliber(data) == snapshot_archive.TICKET_CALIBER_UNKNOWN
    conn.close()


def test_archive_production_memory_marks_had_and_hhad_pre_swot(tmp_path):
    path = tmp_path / 'pred_snapshots.db'
    pred_log.connect(str(path)).close()
    conn = snapshot_archive.connect(str(path))
    data = _star_prediction('2026-11-25 12:01:00')
    archived = snapshot_archive.archive_pred_data(
        data, conn=conn, stars_caliber=pred_log.STARS_CALIBER_PRE_SWOT,
        ticket_caliber=snapshot_archive.TICKET_CALIBER_PRE_SWOT)
    rows = conn.execute(
        "SELECT market, stars_caliber FROM star_snapshots "
        "WHERE run_id=? AND market IN ('HAD', 'HHAD')", (archived['run_id'],)).fetchall()
    assert len(rows) == 8
    assert {market: caliber for market, caliber in rows} == {
        'HAD': 'pre_swot', 'HHAD': 'pre_swot'}
    assert archived['ticket_caliber'] == snapshot_archive.TICKET_CALIBER_PRE_SWOT
    conn.close()


def test_archive_reuse_rejects_changed_memory_content(tmp_path):
    path = tmp_path / 'pred_snapshots.db'
    pred_log.connect(str(path)).close()
    conn = snapshot_archive.connect(str(path))
    data = _star_prediction()
    snapshot_archive.archive_pred_data(data, conn=conn)

    data['results']['A']['HAD']['conf'] = '★★★★'
    with pytest.raises(ValueError, match='source_sha1'):
        snapshot_archive.archive_pred_data(data, conn=conn)
    assert conn.execute('SELECT COUNT(*) FROM snapshot_runs').fetchone()[0] == 1
    conn.close()


def test_memory_and_file_archives_keep_distinct_runs_for_same_batch(tmp_path):
    path = tmp_path / 'pred_snapshots.db'
    pred_log.connect(str(path)).close()
    conn = snapshot_archive.connect(str(path))
    data = _star_prediction()
    source = tmp_path / 'pred_20261125.json'
    json_store.atomic_write_json(source, data)

    memory = snapshot_archive.archive_pred_data(
        data, conn=conn, stars_caliber='pre_swot', ticket_caliber='pre_swot')
    file_run = snapshot_archive.archive_pred_data(
        data, source_path=str(source), conn=conn, stars_caliber='post_swot')
    assert memory['run_id'] != file_run['run_id']
    rows = conn.execute(
        'SELECT run_id, source_type, source_path, stars_caliber, ticket_caliber '
        'FROM snapshot_runs').fetchall()
    by_run = {row[0]: (row[1], row[2], row[3], row[4]) for row in rows}
    assert by_run[memory['run_id']] == ('pred_data', None, 'pre_swot', 'pre_swot')
    assert by_run[file_run['run_id']] == ('pred_file', str(source), 'post_swot', 'mixed')
    conn.close()


def test_archive_v3_migration_corrects_only_provable_hhad_and_special_rows(tmp_path):
    path = tmp_path / 'pred_snapshots.db'
    pred_log.connect(str(path)).close()
    conn = sqlite_store.connect(path)
    conn.execute(snapshot_archive._SCHEMA)
    conn.execute(snapshot_archive._STAR_SCHEMA)
    conn.execute(snapshot_archive._ROW_SCHEMA)
    conn.execute(snapshot_archive._TICKET_SCHEMA)
    migrate(conn, snapshot_archive._SCHEMA_MIGRATIONS[:2], domain='snapshot_archive')
    conn.executemany(
        'INSERT INTO snapshot_runs(run_id, created_at, archived_at, source_type, '
        'stars_caliber, ticket_caliber) VALUES(?,?,?,?,?,?)',
        [('post_run', '2026-11-25 12:00:00', '2026-11-25 12:00:00', 'pred_file',
          'post_swot', 'mixed'),
         ('pre_run', '2026-11-25 12:01:00', '2026-11-25 12:01:00', 'pred_data',
          'pre_swot', 'pre_swot')])
    conn.executemany(
        'INSERT INTO star_snapshots(run_id, match_key, market, stars, stars_caliber) '
        'VALUES(?,?,?,?,?)',
        [('post_run', 'A', 'HAD', 4.5, 'post_swot'),
         ('post_run', 'A', 'HHAD', 4.0, 'post_swot'),
         ('post_run', 'A', 'TTG', 2.5, 'post_swot'),
         ('pre_run', 'A', 'HHAD', 4.0, 'pre_swot')])
    conn.executemany(
        'INSERT INTO ticket_snapshots(run_id, ticket_key, kind, ticket_caliber) '
        'VALUES(?,?,?,?)',
        [('post_run', 'special-1', 'special', 'mixed'),
         ('post_run', 'coverage-1', 'coverage', 'mixed'),
         ('pre_run', 'special-2', 'special', 'pre_swot')])
    conn.commit()
    conn.close()

    conn = snapshot_archive.connect(str(path))
    rows = conn.execute(
        'SELECT run_id, market, stars_caliber FROM star_snapshots '
        'ORDER BY run_id, market').fetchall()
    assert rows == [('post_run', 'HAD', 'post_swot'),
                    ('post_run', 'HHAD', 'pre_swot'),
                    ('post_run', 'TTG', 'post_swot'),
                    ('pre_run', 'HHAD', 'pre_swot')]
    tickets = conn.execute(
        'SELECT ticket_key, ticket_caliber FROM ticket_snapshots '
        'ORDER BY ticket_key').fetchall()
    assert tickets == [('coverage-1', 'mixed'), ('special-1', None), ('special-2', None)]
    assert conn.execute('PRAGMA user_version').fetchone()[0] == 3
    conn.close()


def test_diff_post_caliber_excludes_hhad_but_compares_special_tickets(tmp_path, capsys):
    path = tmp_path / 'pred_snapshots.db'
    pred_log.connect(str(path)).close()
    conn = snapshot_archive.connect(str(path))
    data_a = _star_prediction()
    data_b = _star_prediction('2026-11-25 12:01:00')
    data_b['results']['D']['sporttery_pools']['ttg'][0]['odds'] = 9.0
    for result in data_b['results'].values():
        result['sporttery_pools'].pop('hafu')
    run_a = snapshot_archive.archive_pred_data(
        data_a, conn=conn, stars_caliber='post_swot')['run_id']
    run_b = snapshot_archive.archive_pred_data(
        data_b, conn=conn, stars_caliber='post_swot',
        ticket_caliber=snapshot_archive.TICKET_CALIBER_UNKNOWN)['run_id']

    diff = snapshot_archive.diff_runs(conn, run_a, run_b, caliber='post_swot')
    assert diff['stars']['counts']['same'] == 4
    assert diff['stars']['counts']['caliber_na'] == 4
    assert diff['stars']['counts']['none'] == 12
    assert diff['stars']['by_market']['HAD']['same'] == 4
    assert diff['stars']['by_market']['HHAD']['caliber_na'] == 4
    assert diff['tickets']['comparable'] is False
    pairs = {pair['slot']: pair for pair in diff['tickets']['pairs']}
    assert pairs['coverage']['status'] == 'caliber_na'
    assert pairs['special:总进球']['status'] == 'changed'
    assert pairs['special:半全场']['status'] == 'only_a'
    assert pairs['special:比分']['status'] == 'same'
    assert diff['tickets']['counts'] == {
        'same': 1, 'changed': 1, 'only_a': 1, 'only_b': 0, 'caliber_na': 1}
    assert not snapshot_archive._ticket_pair_comparable(
        {'kind': 'special', 'ticket_caliber': 'mixed'}, None, False)

    from scripts import star_ticket_diff

    star_ticket_diff._print_diff(diff)
    output = capsys.readouterr().out
    assert '变化 1 / 一致 1 / 仅A 1 / 仅B 0 / 口径缺失 1' in output
    assert '[special:半全场] 整票移除' in output
    assert '[special:总进球]' in output and '总赔率' in output
    assert '[coverage] 口径缺失, 不判变化' in output
    assert '个槽位记为口径缺失' not in output
    conn.close()


def test_ticket_diff_keeps_missing_odds_distinct_from_zero(capsys):
    ticket = {
        'kind': 'single', 'bet_type': '单关', 'legs': 1, 'n_bets': 1,
        'stake': None, 'total_odds': None,
        'members': [{'match_date': '2026-11-25', 'key': 'A', 'market': 'HAD',
                     'option': '胜', 'odds': None}],
    }
    zero_odds = dict(ticket, total_odds=0.0)
    assert snapshot_archive._diff_ticket(ticket, ticket)['status'] == 'same'
    pair = snapshot_archive._diff_ticket(ticket, zero_odds)
    assert pair['status'] == 'changed'
    assert pair['total_odds'] == (None, 0.0)

    from scripts import star_ticket_diff

    result = {
        'run_a': 'a', 'run_b': 'b', 'caliber': 'pre_swot',
        'stars': {'by_market': {}, 'rows': [], 'caliber_check': {}},
        'tickets': {
            'caliber_a': 'pre_swot', 'caliber_b': 'pre_swot', 'comparable': True,
            'counts': {'same': 0, 'changed': 1, 'only_a': 0, 'only_b': 0,
                       'caliber_na': 0},
            'pairs': [pair],
        },
    }
    star_ticket_diff._print_diff(result)
    assert '总赔率 None→0.0' in capsys.readouterr().out


def test_offline_replay_ticket_diff_keeps_missing_odds_distinct_from_zero():
    from data import offline_replay

    ticket = {
        'kind': 'single', 'bet_type': '单关', 'n_bets': 1, 'stake': None,
        'total_odds': None,
        'matches': [{'key': 'A', 'market': 'HAD', 'option': '胜', 'odds': None}],
    }
    zero_odds = dict(ticket, total_odds=0.0)
    assert offline_replay.ticket_diff([ticket], [ticket]) == []
    diffs = offline_replay.ticket_diff([ticket], [zero_odds])
    assert len(diffs) == 1
    assert diffs[0]['changed'] is True
    assert diffs[0]['total_odds'] == (None, 0.0)


def test_ticket_diff_detects_member_odds_when_total_odds_is_missing(capsys):
    from data import offline_replay
    from scripts import star_ticket_diff

    ticket = {
        'kind': 'single', 'bet_type': '单关', 'legs': 1, 'n_bets': 1,
        'stake': None, 'total_odds': None,
        'members': [{'match_date': '2026-11-25', 'key': 'A', 'market': 'HAD',
                     'option': '胜', 'odds': None}],
    }
    changed = dict(ticket, members=[dict(ticket['members'][0], odds=0.0)])
    pair = snapshot_archive._diff_ticket(ticket, changed)
    assert pair['status'] == 'changed'
    assert pair['total_odds'] == (None, None)
    assert pair['member_odds_changed'] == ['2026-11-25 A HAD胜赔率缺失→赔率缺失']

    result = {
        'run_a': 'a', 'run_b': 'b', 'caliber': 'pre_swot',
        'stars': {'by_market': {}, 'rows': [], 'caliber_check': {}},
        'tickets': {
            'caliber_a': 'pre_swot', 'caliber_b': 'pre_swot', 'comparable': True,
            'counts': {'same': 0, 'changed': 1, 'only_a': 0, 'only_b': 0,
                       'caliber_na': 0},
            'pairs': [pair],
        },
    }
    star_ticket_diff._print_diff(result)
    assert '成员赔率 2026-11-25 A HAD胜赔率缺失→赔率缺失' in capsys.readouterr().out

    replay_a = dict(ticket, matches=ticket['members'])
    replay_b = dict(changed, matches=changed['members'])
    diffs = offline_replay.ticket_diff([replay_a], [replay_b])
    assert len(diffs) == 1
    assert diffs[0]['member_odds_changed'] == ['A HAD胜赔率缺失→赔率缺失']


def test_replay_ticket_summary_labels_missing_member_odds():
    from scripts.replay_offline import _fmt_ticket

    text = _fmt_ticket({
        'bet_type': '单关', 'n_bets': 1, 'stake': None, 'total_odds': None,
        'matches': [{'key': 'A', 'option': 'HAD胜', 'odds': None}],
    })
    assert '赔率缺失' in text
    assert '@None' not in text


def test_star_ticket_requires_provable_matching_row_caliber():
    coverage = {'kind': 'coverage', 'ticket_caliber': 'pre_swot'}
    assert snapshot_archive._ticket_pair_comparable(coverage, coverage, True)
    assert not snapshot_archive._ticket_pair_comparable(
        dict(coverage, ticket_caliber=None), coverage, True)
    assert not snapshot_archive._ticket_pair_comparable(
        coverage, dict(coverage, ticket_caliber='post_swot'), True)
    assert snapshot_archive._ticket_pair_comparable(None, coverage, True)
    assert not snapshot_archive._ticket_pair_comparable(None, coverage, False)


def test_regression_domains_coexist_and_mark_legacy_money(tmp_path, monkeypatch):
    import v215_simulate
    import v215_verify

    path = tmp_path / 'regression.db'
    conn = sqlite_store.connect(path)
    v215_simulate._create_sim_schema(conn)
    conn.execute("INSERT INTO sim_bets(bet_id, status, stake) VALUES('legacy', 'pending', 20)")
    conn.execute("INSERT INTO sim_bets(bet_id, status, stake) VALUES('clean', 'pending', NULL)")
    conn.commit()
    conn.close()
    monkeypatch.setattr(v215_simulate, 'DB_PATH', str(path))
    monkeypatch.setattr(v215_verify, 'DB_PATH', str(path))

    v215_simulate.init_sim_db()
    v215_verify.init_db()
    v215_verify.init_db()

    conn = sqlite_store.connect(path, read_only=True)
    assert conn.execute(
        'SELECT domain, version FROM schema_migrations ORDER BY domain, version').fetchall() == [
            ('sim_bets', 1), ('sim_bets', 2), ('sim_bets', 3), ('verification', 1)]
    assert conn.execute('PRAGMA user_version').fetchone()[0] == 3
    assert conn.execute(
        'SELECT bet_id, legacy FROM sim_bets ORDER BY bet_id').fetchall() == [
            ('clean', 0), ('legacy', 1)]
    indexes = {row[1] for row in conn.execute('PRAGMA index_list(verify_history)')}
    assert {'idx_vh_match_date', 'idx_vh_run_verify', 'idx_vh_league_date'} <= indexes
    conn.close()


def test_verification_confidence_stats_use_strict_half_star_caliber(tmp_path, monkeypatch):
    import v215_verify

    path = tmp_path / 'regression.db'
    monkeypatch.setattr(v215_verify, 'DB_PATH', str(path))
    v215_verify.init_db()
    conn = sqlite_store.connect(path)
    rows = [
        ('A', '★★★★½', 1), ('B', '★★★★', 0), ('C', '★★★½', 1),
        ('D', '½', 0), ('E', '★★★junk', 1), ('F', None, 1), ('G', '★★★★', None),
    ]
    conn.executemany(
        "INSERT INTO verify_history(verify_date, match_key, pred_had_dir, "
        "pred_had_conf, had_hit) VALUES('2026-11-25', ?, '胜', ?, ?)", rows)
    conn.commit()
    conn.close()

    feedback = v215_verify.get_prediction_feedback()
    assert feedback['confidence_stats']['4星']['count'] == 2
    assert feedback['confidence_stats']['4星']['hit_rate'] == 0.5
    assert feedback['confidence_stats']['3星']['count'] == 1
    assert feedback['confidence_stats']['1星']['count'] == 1
    assert '5星' not in feedback['confidence_stats']


def test_historical_stats_exclude_undetermined_labels(tmp_path, monkeypatch):
    import v215_verify

    path = tmp_path / 'regression.db'
    monkeypatch.setattr(v215_verify, 'DB_PATH', str(path))
    v215_verify.init_db()
    conn = sqlite_store.connect(path)
    conn.executemany(
        "INSERT INTO verify_history(verify_date, match_key, pred_file, league, pred_had_dir, "
        "pred_hhad_dir, had_hit, hhad_hit, score_hit, hf_hit, tg_hit) "
        "VALUES('2026-11-25', ?, 'pred_test.json', ?, ?, '让胜', ?, ?, ?, ?, ?)", [
            ('A', 'Test', '胜', 1, None, None, 0, 1),
            ('B', 'Test', '胜', 0, 1, 1, None, None),
        ])
    conn.execute(
        "INSERT INTO verify_history(verify_date, match_key, pred_file, league, "
        "pred_had_dir, had_hit) VALUES('2026-11-25', 'C', '无', 'NoPred', '无预测', 1)")
    conn.execute(
        "INSERT INTO verify_history(verify_date, match_key, pred_file, pred_had_dir, had_hit) "
        "VALUES('2026-11-25', 'D', 'pred_test.json', '胜', NULL)")
    conn.execute(
        "INSERT INTO verify_history(verify_date, match_key, pred_file, league, pred_had_dir, had_hit) "
        "VALUES('2026-11-25', 'E', 'pred_test.json', 'Test', '胜', 1)")
    conn.commit()
    conn.close()

    stats = v215_verify.get_historical_stats()
    assert stats['total_pred'] == 4
    assert (stats['total_had'], stats['total_had_denom']) == (2, 3)
    assert (stats['total_hhad'], stats['total_hhad_denom']) == (1, 1)
    assert (stats['total_score'], stats['total_score_denom']) == (1, 1)
    assert (stats['total_hf'], stats['total_hf_denom']) == (0, 1)
    assert (stats['total_tg'], stats['total_tg_denom']) == (1, 1)
    assert stats['avg_goals'] is None
    assert stats['detail_avg_goals'] is None
    feedback = v215_verify.get_prediction_feedback()
    assert feedback['sample_size'] == 3 and feedback['overall_rate'] == 2 / 3
    from data.feedback import query_historical_feedback
    cached = query_historical_feedback('NoPred', '胜', 0, None, db_path=str(path))
    assert cached['overall_rate'] == 66.7 and cached['sample_size'] == 3
    assert 'league_rate' not in cached


def test_historical_stats_isolate_latest_run_per_date(tmp_path, monkeypatch):
    import v215_verify

    path = tmp_path / 'regression.db'
    monkeypatch.setattr(v215_verify, 'DB_PATH', str(path))
    v215_verify.init_db()
    conn = sqlite_store.connect(path)
    conn.executemany(
        'INSERT INTO verify_stats(verify_date, run_id, verified_at) VALUES(?,?,?)', [
            ('2026-11-27', 'R2', '2026-11-27 11:00:00'),
            ('2026-11-26', None, '2026-11-26 10:00:00'),
        ])
    conn.executemany(
        "INSERT INTO verify_history(verify_date, match_key, run_id, pred_file, "
        "pred_had_dir, pred_hhad_dir, had_hit, hhad_hit) VALUES(?,?,?,?,?,?,?,?)", [
            ('2026-11-27', 'OLD', 'R1', 'pred_test.json', '胜', '让胜', 1, 1),
            ('2026-11-27', 'NEW', 'R2', 'pred_test.json', '胜', '让负', 0, 0),
            ('2026-11-26', 'LEGACY', None, 'pred_test.json', '平', '让平', 1, 1),
        ])
    conn.commit()
    conn.close()

    stats = v215_verify.get_historical_stats()
    assert stats['total_pred'] == 2
    assert (stats['total_had'], stats['total_had_denom']) == (1, 2)
    assert (stats['total_hhad'], stats['total_hhad_denom']) == (1, 2)
    feedback = v215_verify.get_prediction_feedback()
    assert feedback['sample_size'] == 2 and feedback['overall_rate'] == 0.5


def test_drift_statistics_exclude_stale_runs(tmp_path, monkeypatch):
    import gen_drift_state as drift

    path = tmp_path / 'regression.db'
    conn = sqlite3.connect(path)
    conn.execute('''CREATE TABLE verify_history (
        verify_date TEXT, run_id TEXT, pred_had_dir TEXT, had_hit INTEGER)''')
    conn.execute('''CREATE TABLE verify_stats (
        id INTEGER PRIMARY KEY, verify_date TEXT, run_id TEXT, verified_at TEXT)''')
    conn.executemany('INSERT INTO verify_stats VALUES (?,?,?,?)', [
        (1, '2026-11-27', 'R1', '2026-11-27 10:00:00'),
        (2, '2026-11-27', 'R2', '2026-11-27 11:00:00'),
    ])
    conn.executemany('INSERT INTO verify_history VALUES (?,?,?,?)', [
        ('2026-11-26', None, '胜', 1),
        ('2026-11-27', 'R1', '胜', 0),
        ('2026-11-27', 'R2', '胜', 1),
        ('2026-11-27', 'R2', '负', 0),
    ])
    conn.commit()
    conn.close()
    before = path.read_bytes()
    monkeypatch.setattr(drift, 'DB', str(path))

    assert drift.match_rates('2026-11-27') == ((1, 1, 1.0), (2, 1, 0.5))
    assert drift.direction_weakness('2026-11-27') == {'胜': 1.0, '负': 0.0}
    assert drift.match_rates('2026-11-28') == ((3, 2, 2 / 3), (0, 0, None))
    assert path.read_bytes() == before


def test_production_feedback_excludes_stale_runs(tmp_path, monkeypatch):
    import data.feedback as feedback
    import v215_verify

    path = tmp_path / 'regression.db'
    monkeypatch.setattr(v215_verify, 'DB_PATH', str(path))
    monkeypatch.setattr(feedback, '_FEEDBACK_CACHE', {})
    v215_verify.init_db()
    conn = sqlite_store.connect(path)
    conn.executemany(
        'INSERT INTO verify_stats(verify_date, run_id, verified_at) VALUES(?,?,?)', [
            ('2026-11-27', 'R2', '2026-11-27 11:00:00'),
        ])
    conn.executemany(
        "INSERT INTO verify_history(verify_date, match_key, run_id, league, "
        "pred_had_dir, pred_had_conf, had_hit) VALUES(?,?,?,?,?,?,?)", [
            ('2026-11-27', 'OLD', 'R1', 'Test', '胜', '★★★★', 1),
            ('2026-11-27', 'A', 'R2', 'Test', '胜', '★★★★', 1),
            ('2026-11-27', 'B', 'R2', 'Test', '胜', '★★★★', 0),
            ('2026-11-27', 'C', 'R2', 'Test', '胜', '★★★', 1),
        ])
    conn.commit()
    conn.close()

    result = feedback.query_historical_feedback(
        'Test', '胜', 4.0, 2.0, db_path=str(path))
    assert result['sample_size'] == 3
    assert result['overall_rate'] == 66.7
    assert result['direction_samples'] == 3
    assert result['high_conf_samples'] == 2


def test_model_upgrade_training_excludes_stale_runs_and_bad_probabilities(tmp_path, monkeypatch):
    import model_upgrades as upgrades

    path = tmp_path / 'regression.db'
    conn = sqlite3.connect(path)
    conn.execute('''CREATE TABLE verify_history (
        verify_date TEXT, run_id TEXT, pred_had_probs TEXT, pred_had_dir TEXT,
        had_hit INTEGER, hhad_hit INTEGER)''')
    conn.execute('''CREATE TABLE verify_stats (
        id INTEGER PRIMARY KEY, verify_date TEXT, run_id TEXT, verified_at TEXT)''')
    conn.execute("INSERT INTO verify_stats VALUES(1, '2026-11-27', 'R2', '2026-11-27 11:00:00')")
    conn.executemany('INSERT INTO verify_history VALUES(?,?,?,?,?,?)', [
        ('2026-11-27', 'R1', '90%/5%/5%', '胜', 1, 0),
        ('2026-11-27', 'R1', '45%/40%/15%', '平', 0, 1),
        ('2026-11-27', 'R2', '60%/25%/15%', '胜', 1, 0),
        ('2026-11-27', 'R2', '50%/30%/20%', '负', 0, 1),
        ('2026-11-27', 'R2', 'NaN%/30%/70%', '负', 1, 0),
        ('2026-11-27', 'R2', '50%/50%', '胜', 0, 1),
    ])
    conn.commit()
    conn.close()
    before = path.read_bytes()
    monkeypatch.setattr(upgrades, 'MIN_SAMPLES', {'draw_window': 2, 'conf_ece': 2})
    assert upgrades._verified_probabilities('28%/33%/38%') == pytest.approx([28 / 99, 33 / 99, 38 / 99])
    assert upgrades._verified_probabilities('50%/60%/90%') is None

    features, labels = upgrades.build_draw_window_samples(str(path))
    assert len(features) == 2
    assert sorted(labels) == [0.0, 1.0]
    assert sorted(features) == [[0.25, 0.35], [0.3, 0.2]]
    calibrator = upgrades.fit_confidence_calibrator(str(path))
    assert calibrator['n'] == 2
    assert calibrator['xs'] == pytest.approx([-0.3, 0.35])
    assert calibrator['ys'] == pytest.approx([0.0, 1.0])
    assert path.read_bytes() == before


def test_deep_analysis_calibration_excludes_stale_runs_and_invalid_probabilities(tmp_path, monkeypatch):
    from scripts import deep_analysis

    path = tmp_path / 'regression.db'
    conn = sqlite3.connect(path)
    conn.execute('''CREATE TABLE verify_history (
        league TEXT, pred_had_p TEXT, pred_had_conf TEXT, pred_had_odds REAL,
        had_hit INTEGER, verify_date TEXT, run_id TEXT)''')
    conn.execute('''CREATE TABLE verify_stats (
        id INTEGER PRIMARY KEY, verify_date TEXT, run_id TEXT, verified_at TEXT)''')
    conn.execute("INSERT INTO verify_stats VALUES(1, '2026-11-27', 'R2', '2026-11-27 11:00:00')")
    conn.executemany('INSERT INTO verify_history VALUES(?,?,?,?,?,?,?)', [
        ('Old', '90%/5%/5%', '★★★★★', 1.1, 1, '2026-11-27', 'R1'),
        ('Test', '60%/25%/15%', '★★★★', 2.0, 1, '2026-11-27', 'R2'),
        ('Test', '50%/30%/20%', '★★★★', 2.0, 0, '2026-11-27', 'R2'),
        ('Test', '70%/20%/10%', '★★★★', 2.0, 1, '2026-11-27', 'R2'),
        ('Test', '28%/33%/38%', '★★★★', 2.0, 0, '2026-11-27', 'R2'),
        ('Test', 'NaN%/30%/70%', '★★★★', 2.0, 1, '2026-11-27', 'R2'),
        ('Test', '50%/50%', '★★★★', 2.0, 1, '2026-11-27', 'R2'),
        ('Test', '50%/60%/90%', '★★★★', 2.0, 1, '2026-11-27', 'R2'),
    ])
    conn.commit()
    conn.close()
    before = path.read_bytes()
    monkeypatch.setattr(deep_analysis, 'RDB', str(path))

    lines = []
    deep_analysis.task5(lines)
    text = '\n'.join(lines)
    assert 'regression.db, n=4' in text
    assert '| Test | 4 | 50.0% | 55% | -4.6% |' in text
    assert 'Old' not in text and 'nan' not in text.lower()
    assert path.read_bytes() == before


def test_backtest_result_supplements_exclude_stale_runs(tmp_path, monkeypatch, capsys):
    from scripts import backtest_hhad_sources, backtest_ttg, rule_ablation

    history_path = tmp_path / 'sporttery_history.db'
    conn = sqlite3.connect(history_path)
    conn.execute('CREATE TABLE matches(matchDate TEXT, home TEXT, away TEXT, score TEXT, goalLine REAL)')
    conn.commit()
    conn.close()

    verify_path = tmp_path / 'regression.db'
    conn = sqlite3.connect(verify_path)
    conn.execute('''CREATE TABLE verify_history (
        verify_date TEXT, run_id TEXT, match_date TEXT, match_key TEXT, home TEXT, away TEXT,
        home_score INTEGER, away_score INTEGER, goal_line REAL,
        pred_tg_main TEXT, actual_tg INTEGER, tg_hit INTEGER)''')
    conn.execute('''CREATE TABLE verify_stats (
        id INTEGER PRIMARY KEY, verify_date TEXT, run_id TEXT, verified_at TEXT)''')
    conn.execute("INSERT INTO verify_stats VALUES(1, '2026-11-27', 'R2', '2026-11-27 11:00:00')")
    conn.executemany('INSERT INTO verify_history VALUES(?,?,?,?,?,?,?,?,?,?,?,?)', [
        ('2026-11-27', 'R1', '2026-11-28', 'OLD', 'Home', 'Away', 1, 0, 0.0, '1球', 1, 0),
        ('2026-11-27', 'R2', '2026-11-28', 'NEW', 'Home', 'Away', 2, 1, 0.0, '3球', 3, 1),
        ('2026-11-27', 'R2', '2026-11-28', 'PENDING', 'Other', 'Team', None, None, None, None, None, None),
    ])
    conn.commit()
    conn.close()
    history_before = history_path.read_bytes()
    verify_before = verify_path.read_bytes()

    monkeypatch.setattr(rule_ablation, 'VERIFY_DB', str(verify_path))
    merged = {}
    assert rule_ablation._merge_verify_results(merged) == 2
    assert merged[('2026-11-28', 'Home', 'Away')] == {'idx': 0, 'total': 3}
    assert ('2026-11-28', 'OLD') not in merged

    monkeypatch.setattr(backtest_hhad_sources, 'HIST_DB', str(history_path))
    monkeypatch.setattr(backtest_hhad_sources, 'VERIFY_DB', str(verify_path))
    assert backtest_hhad_sources._load_results() == {
        ('2026-11-28', 'Home', 'Away'): (2, 1, 0.0)}

    monkeypatch.setattr(backtest_ttg, 'REG_DB', str(verify_path))
    monkeypatch.setattr(backtest_ttg, 'fuse', lambda *args, **kwargs: {'3球': 1.0})
    backtest_ttg.validate_verify_history([
        {'date': '2026-11-28', 'home': 'Home', 'away': 'Away', 'total': 3,
         'model': {}, 'market': {}, 'league': 'Test'}], {}, {})
    output = capsys.readouterr().out
    assert re.search(r'\n\s*0\.55\s+1\s+100\.0%\s+100\.0%', output)
    assert history_path.read_bytes() == history_before
    assert verify_path.read_bytes() == verify_before


def test_regression_report_empty_denominators_display_na(tmp_path, monkeypatch):
    import v215_verify

    path = tmp_path / 'regression.db'
    monkeypatch.setattr(v215_verify, 'DB_PATH', str(path))
    v215_verify.init_db()
    conn = sqlite_store.connect(path)
    conn.execute(
        "INSERT INTO verify_history(verify_date, match_key, pred_file, pred_had_dir, had_hit) "
        "VALUES('2026-11-25', 'A', 'pred_test.json', '无预测', NULL)")
    conn.commit()
    conn.close()

    stats = v215_verify.get_historical_stats()
    assert (stats['total_had'], stats['total_had_denom']) == (0, 0)


def test_historical_primary_stats_recompute_saved_options(tmp_path, monkeypatch):
    import v215_verify

    path = tmp_path / 'regression.db'
    monkeypatch.setattr(v215_verify, 'DB_PATH', str(path))
    v215_verify.init_db()
    conn = sqlite_store.connect(path)
    conn.executemany(
        "INSERT INTO verify_history(verify_date, match_key, pred_file, primary_market, "
        "pb_option, pb_hit, primary_hit, actual_had, actual_hhad) "
        "VALUES('2026-11-25', ?, 'pred_test.json', ?, ?, ?, ?, ?, ?)", [
            ('A', 'HHAD', 'HHAD受让平', 0, None, None, '让平'),
            ('B', 'HAD', 'HAD胜', 1, 1, '负', None),
            ('C', 'HAD', 'HAD胜', 1, 1, None, None),
        ])
    conn.commit()
    conn.close()

    stats = v215_verify.get_historical_stats()
    assert stats['pb_total'] == 2
    assert stats['pb_hits'] == 1


def test_verification_persists_guide_market_separately(tmp_path, monkeypatch):
    import v215_verify

    path = tmp_path / 'regression.db'
    monkeypatch.setattr(v215_verify, 'DB_PATH', str(path))
    v215_verify.init_db()
    rows = [{
        'key': 'A', 'pred_file': 'pred_test.json',
        'guide_level': 'cover', 'guide_market': 'HHAD', 'guide_bet': '受让胜',
        'guide_hit': True, 'primary_market': 'HAD', 'primary_bet': '胜',
        'primary_hit': False, 'actual_had': '胜', 'actual_hf': '胜/胜',
    }]
    conn = sqlite_store.connect(path)
    v215_verify._save_to_db(conn, rows, {'total': 1}, '2026-11-25', '')
    conn.commit()
    assert conn.execute(
        'SELECT guide_market, primary_market, actual_hf FROM verify_history').fetchone() == (
            'HHAD', 'HAD', '胜/胜')
    conn.close()


def test_verification_empty_denominators_write_null(tmp_path, monkeypatch):
    import v215_verify

    path = tmp_path / 'regression.db'
    monkeypatch.setattr(v215_verify, 'DB_PATH', str(path))
    v215_verify.init_db()
    conn = sqlite_store.connect(path)
    v215_verify._save_to_db(conn, [], {'total': 0}, '2026-11-25', '')
    row = conn.execute(
        'SELECT had_rate, hhad_rate, score_rate, avg_goals, hf_rate, tg_rate, '
        'guide_rate, primary_rate FROM verify_stats').fetchone()
    conn.close()
    assert row == (None,) * 8


def test_verification_missing_primary_odds_writes_null(tmp_path, monkeypatch):
    import v215_verify
    from verification.core import verify_prediction

    path = tmp_path / 'regression.db'
    monkeypatch.setattr(v215_verify, 'DB_PATH', str(path))
    v215_verify.init_db()
    rows = []
    for key, odds in (('A', None), ('B', 'invalid'), ('C', float('inf'))):
        row = verify_prediction({
            'file': 'pred_test.json', 'meta': {},
            'prediction': {
                'HAD': {}, 'HHAD': {},
                'cross_market': {'primary_bet': {
                    'market': 'HAD', 'option': 'HAD胜', 'odds': odds,
                }},
            },
        }, {
            'home': 'Home', 'away': 'Away', 'league': 'Test', 'goal_line': None,
            'home_score': 1, 'away_score': 0, 'had_odds': None,
            'had_result': '胜', 'hhad_result': '', 'total_goals': 1,
        }) | {'key': key, 'match_date': '2026-11-26' if key == 'A' else None}
        for field in ('pred_had_odds', 'pred_had_conf', 'pred_had_p',
                      'pred_hhad_odds', 'pred_hhad_conf', 'pred_hhad_p'):
            row.pop(field)
        rows.append(row)
    conn = sqlite_store.connect(path)
    v215_verify._save_to_db(conn, rows, {'total': 2}, '2026-11-25', '')
    conn.commit()
    assert conn.execute(
        'SELECT match_key, match_date, pb_odds, roi_return, pred_had_odds, '
        'pred_had_conf, pred_had_p, pred_hhad_odds, pred_hhad_conf, pred_hhad_p, '
        'difficulty, model_agreement FROM verify_history ORDER BY match_key'
    ).fetchall() == [
        ('A', '2026-11-26', None, None, None, None, None, None, None, None, None, None),
        ('B', None, None, None, None, None, None, None, None, None, None, None),
        ('C', None, None, None, None, None, None, None, None, None, None, None),
    ]
    conn.close()


def test_simulation_persists_default_money_without_legacy_marking(tmp_path, monkeypatch):
    import v215_simulate as sim

    pred_dir = tmp_path / 'predictions'
    pred_dir.mkdir()
    pred_file = pred_dir / 'pred_20261125_周三.json'
    data = _prediction('A', '2026-11-25')
    data['meta']['A']['betting_single'] = True
    data['results']['A']['HAD']['conf'] = '★★★★'
    json_store.atomic_write_json(pred_file, data)
    monkeypatch.setattr(sim, 'PRED_DIR', str(pred_dir))
    monkeypatch.setattr(sim, 'DB_PATH', str(pred_dir / 'regression.db'))

    sim.run_simulation()
    sim.init_sim_db()

    conn = sqlite_store.connect(pred_dir / 'regression.db', read_only=True)
    row = conn.execute(
        'SELECT stake, multiplier, potential_payout, legacy FROM sim_bets').fetchone()
    assert row == (100, 50, 200, 0)
    assert conn.execute('PRAGMA user_version').fetchone()[0] == 3
    conn.close()


def test_sim_bet_and_verification_writes_roll_back_as_one_unit(tmp_path, monkeypatch):
    import v215_simulate
    import v215_verify

    path = tmp_path / 'regression.db'
    monkeypatch.setattr(v215_simulate, 'DB_PATH', str(path))
    monkeypatch.setattr(v215_verify, 'DB_PATH', str(path))
    v215_simulate.init_sim_db()
    v215_verify.init_db()
    parlay = {'bet_type': '单关', 'legs': 1, 'stake': None, 'multiplier': None,
              'total_odds': 2.0, 'potential_payout': None, 'matches': []}
    v215_simulate.save_bet(parlay, 'pred_20261125.json', {})
    conn = sqlite_store.connect(path, read_only=True)
    assert conn.execute(
        'SELECT stake, multiplier, potential_payout, actual_payout, profit '
        'FROM sim_bets').fetchone() == (None, None, None, None, None)
    conn.close()

    def fail_after_write(conn, *_args):
        conn.execute("INSERT INTO verify_history(verify_date, match_key) VALUES('2026-11-25', 'A')")
        raise RuntimeError('commit failed')

    monkeypatch.setattr(v215_verify, 'backup_db', lambda *_args: None)
    monkeypatch.setattr(v215_verify, '_save_to_db', fail_after_write)
    with pytest.raises(RuntimeError, match='commit failed'):
        v215_verify.save_to_db([], {}, '2026-11-25', '')
    conn = sqlite_store.connect(path, read_only=True)
    assert conn.execute('SELECT COUNT(*) FROM verify_history').fetchone()[0] == 0
    conn.close()


def test_settlement_commits_hit_without_money_and_rolls_back_failures(tmp_path, monkeypatch):
    import v215_simulate
    from verification import settlement

    path = tmp_path / 'regression.db'
    monkeypatch.setattr(v215_simulate, 'DB_PATH', str(path))
    monkeypatch.setattr(settlement, 'DB_PATH', str(path))
    monkeypatch.setattr(settlement, 'backup_db', lambda *_args: None)
    v215_simulate.init_sim_db()
    leg = {'key': 'A', 'home': 'Home', 'away': 'Away', 'market': 'HAD',
           'bet_dir': '胜', 'option': '胜', 'odds': 2.0}
    parlay = {'bet_type': '单关', 'legs': 1, 'stake': None, 'multiplier': None,
              'total_odds': 2.0, 'potential_payout': None, 'matches': [leg]}
    v215_simulate.apply_simulation_amount([parlay])
    bet_id = v215_simulate.save_bet(parlay, 'pred_20261125.json', {})
    settlement.settle_sim_bets([{'key': 'A', 'actual_had': '胜', 'actual_score': '1-0'}])
    conn = sqlite_store.connect(path, read_only=True)
    assert conn.execute(
        'SELECT status, actual_payout, profit FROM sim_bets WHERE bet_id=?',
        (bet_id,)).fetchone() == ('won', 200, 100)
    conn.close()

    parlay['matches'] = [dict(leg, key='B')]
    pending_id = v215_simulate.save_bet(parlay, 'pred_20261125.json', {})

    def fail_settlement(conn, _pending, _verified):
        conn.execute("UPDATE sim_bets SET status='lost' WHERE bet_id=?", (pending_id,))
        raise RuntimeError('settlement failed')

    monkeypatch.setattr(settlement, '_settle_pending', fail_settlement)
    with pytest.raises(RuntimeError, match='settlement failed'):
        settlement.settle_sim_bets([{'key': 'B', 'actual_had': '负', 'actual_score': '0-1'}])
    conn = sqlite_store.connect(path, read_only=True)
    assert conn.execute(
        'SELECT status FROM sim_bets WHERE bet_id=?', (pending_id,)).fetchone()[0] == 'pending'
    conn.close()


def test_settlement_matches_reused_key_by_date_or_unique_identity(tmp_path, monkeypatch):
    import v215_simulate as sim
    from verification import settlement

    path = tmp_path / 'regression.db'
    monkeypatch.setattr(sim, 'DB_PATH', str(path))
    monkeypatch.setattr(settlement, 'DB_PATH', str(path))
    monkeypatch.setattr(settlement, 'backup_db', lambda *_args: None)
    sim.init_sim_db()
    leg = {'key': '周六001', 'home': 'Home', 'away': 'Away', 'market': 'HAD',
           'bet_dir': '胜', 'option': 'HAD胜', 'odds': 2.0}
    parlay = {'bet_type': '单关', 'legs': 1, 'stake': 100, 'multiplier': 50,
              'total_odds': 2.0, 'potential_payout': 200, 'matches': [leg]}
    old_id = sim.save_bet(parlay, '', {})
    new_id = sim.save_bet(parlay, '', {})
    ambiguous_id = sim.save_bet(parlay, '', {})
    conn = sqlite_store.connect(path)
    conn.execute("UPDATE sim_bets SET bet_date='20261123' WHERE bet_id=?", (old_id,))
    conn.execute("UPDATE sim_bets SET bet_date='20261125' WHERE bet_id=?", (new_id,))
    conn.execute("UPDATE sim_bets SET bet_date='20261126' WHERE bet_id=?", (ambiguous_id,))
    conn.commit()
    conn.close()

    settlement.settle_sim_bets([
        {'key': '周六001', 'verify_date': '2026-11-23',
         'actual_had': '胜', 'actual_score': '1-0'},
        {'key': '周六001', 'verify_date': '2026-11-25',
         'actual_had': '负', 'actual_score': '0-1'},
    ])

    conn = sqlite_store.connect(path, read_only=True)
    rows = dict(conn.execute('SELECT bet_id, status FROM sim_bets').fetchall())
    conn.close()
    assert rows == {old_id: 'won', new_id: 'lost', ambiguous_id: 'pending'}


def test_settlement_matches_reused_key_by_pred_file(tmp_path, monkeypatch):
    import v215_simulate as sim
    from verification import settlement

    path = tmp_path / 'regression.db'
    monkeypatch.setattr(sim, 'DB_PATH', str(path))
    monkeypatch.setattr(settlement, 'DB_PATH', str(path))
    monkeypatch.setattr(settlement, 'backup_db', lambda *_args: None)
    sim.init_sim_db()
    leg = {'key': '周六001', 'home': 'Home', 'away': 'Away', 'market': 'HAD',
           'bet_dir': '胜', 'option': 'HAD胜', 'odds': 2.0}
    parlay = {'bet_type': '单关', 'legs': 1, 'stake': 100, 'multiplier': 50,
              'total_odds': 2.0, 'potential_payout': 200, 'matches': [leg]}
    old_id = sim.save_bet(parlay, 'pred_20261124_周二.json', {})
    new_id = sim.save_bet(parlay, 'pred_20261125_周三.json', {})

    settlement.settle_sim_bets([
        {'key': '周六001', 'verify_date': '2026-11-23',
         'pred_file': r'predictions\pred_20261124_周二.json',
         'actual_had': '胜', 'actual_score': '1-0'},
        {'key': '周六001', 'verify_date': '2026-11-25',
         'pred_file': 'pred_20261125_周三.json',
         'actual_had': '负', 'actual_score': '0-1'},
    ])

    conn = sqlite_store.connect(path, read_only=True)
    rows = dict(conn.execute('SELECT bet_id, status FROM sim_bets').fetchall())
    conn.close()
    assert rows == {old_id: 'won', new_id: 'lost'}


def test_special_parlay_settlement_prints_market_result(tmp_path, monkeypatch, capsys):
    import v215_simulate as sim
    from verification import settlement

    path = tmp_path / 'regression.db'
    monkeypatch.setattr(sim, 'DB_PATH', str(path))
    monkeypatch.setattr(settlement, 'DB_PATH', str(path))
    monkeypatch.setattr(settlement, 'backup_db', lambda *_args: None)
    sim.init_sim_db()
    matches = [{
        'key': key, 'home': 'Home', 'away': 'Away', 'market': '总进球',
        'bet_dir': '1球', 'option': '1球', 'odds': 1.2,
    } for key in ('A', 'B', 'C', 'D')]
    parlay = {'bet_type': '4串5', 'legs': 4, 'n_bets': 5, 'stake': 500,
              'multiplier': 50, 'total_odds': 2.0736, 'potential_payout': None,
              'matches': matches}
    bet_id = sim.save_bet(parlay, 'pred_20261125_周三.json', {})

    settlement.settle_sim_bets([{
        'key': key, 'pred_file': 'pred_20261125_周三.json', 'actual_had': '胜',
        'actual_score': '1-0', 'actual_tg': '1' if key != 'D' else '2',
    } for key in ('A', 'B', 'C', 'D')])

    conn = sqlite_store.connect(path, read_only=True)
    row = conn.execute(
        'SELECT status, actual_payout, profit FROM sim_bets WHERE bet_id=?',
        (bet_id,)).fetchone()
    conn.close()
    assert row == ('partial', 172.8, -327.2)
    out = capsys.readouterr().out
    assert '(实际1)' in out
    assert '(实际2)' in out


def test_simulation_roi_excludes_pending_stake(tmp_path, monkeypatch, capsys):
    import v215_simulate as sim
    from verification import settlement

    path = tmp_path / 'regression.db'
    monkeypatch.setattr(sim, 'DB_PATH', str(path))
    monkeypatch.setattr(settlement, 'DB_PATH', str(path))
    sim.init_sim_db()
    conn = sqlite_store.connect(path)
    conn.execute("INSERT INTO sim_bets(bet_id, status, stake, actual_payout, profit) "
                 "VALUES('settled', 'won', 100, 200, 100)")
    conn.execute("INSERT INTO sim_bets(bet_id, status, stake) "
                 "VALUES('pending', 'pending', 100)")
    conn.commit()
    conn.close()

    settlement.show_sim_stats()
    sim.show_history()
    out = capsys.readouterr().out
    assert '投入100元 回收200元 盈亏+100元 ROI=+100.0%' in out
    assert '待结算投入100元' in out
    assert 'ROI: +100.0%' in out


def test_simulation_stats_with_only_pending_show_no_settled_amounts(tmp_path, monkeypatch, capsys):
    import v215_simulate as sim
    from verification import settlement

    path = tmp_path / 'regression.db'
    monkeypatch.setattr(sim, 'DB_PATH', str(path))
    monkeypatch.setattr(settlement, 'DB_PATH', str(path))
    sim.init_sim_db()
    conn = sqlite_store.connect(path)
    conn.execute("INSERT INTO sim_bets(bet_id, status, stake) "
                 "VALUES('pending', 'pending', 100)")
    conn.commit()
    conn.close()

    settlement.show_sim_stats()
    sim.show_history()
    out = capsys.readouterr().out
    assert '暂无已结算注单' in out
    assert '已结算投入— 回收— 盈亏—' in out
    assert '待结算投入100元' in out
    assert 'ROI: N/A（暂无已结算注单）' in out
    assert '已结算投入0元' not in out
    assert '盈亏+0' not in out


def test_simulation_roi_requires_complete_settled_money(tmp_path, monkeypatch, capsys):
    import v215_simulate as sim
    from verification import settlement

    path = tmp_path / 'regression.db'
    monkeypatch.setattr(sim, 'DB_PATH', str(path))
    monkeypatch.setattr(settlement, 'DB_PATH', str(path))
    sim.init_sim_db()
    conn = sqlite_store.connect(path)
    conn.execute("INSERT INTO sim_bets(bet_id, status, stake, actual_payout, profit) "
                 "VALUES('complete', 'won', 100, 200, 100)")
    conn.execute("INSERT INTO sim_bets(bet_id, status, stake, actual_payout, profit) "
                 "VALUES('incomplete', 'lost', 100, NULL, NULL)")
    conn.commit()
    conn.close()

    settlement.show_sim_stats()
    sim.show_history()
    out = capsys.readouterr().out
    assert '投入— 回收— 盈亏—' in out
    assert 'ROI: N/A（资金未配置）' in out
    assert 'ROI=+100.0%' not in out
    assert 'ROI: 0.0%' not in out


def test_hhad_single_scores_normalize_probability_vector(tmp_path, monkeypatch):
    import v215_verify

    path = tmp_path / 'regression.db'
    monkeypatch.setattr(v215_verify, 'DB_PATH', str(path))
    v215_verify.init_db()
    rows = [{
        'key': 'A', 'pred_file': 'pred_test.json', 'actual_score': '1-0',
        'actual_had': '胜', 'actual_hhad': '让胜', 'had_hit': True,
        'pred_had_p': '50%/25%/25%', 'pred_hhad_p': '50%/25%/26%',
    }]
    conn = sqlite_store.connect(path)
    v215_verify._save_to_db(conn, rows, {'total': 1}, '2026-11-25', '')
    conn.commit()
    scores = conn.execute(
        'SELECT hhad_rps_score, hhad_log_loss FROM verify_history').fetchone()
    conn.close()
    assert scores == (0.1606, 0.7031)


def test_historical_domains_build_derived_rows_atomically(tmp_path):
    from scripts import build_historical_odds as historical

    path = tmp_path / 'historical_odds.db'
    conn = historical.open_db(path, derived=True)
    assert conn.execute(
        'SELECT domain, version FROM schema_migrations ORDER BY domain, version').fetchall() == [
            ('historical_base', 1), ('historical_base', 2),
            ('historical_derived', 1), ('historical_derived', 2),
            ('historical_derived', 3)]
    conn.execute('''INSERT INTO historical_matches
        (match_date, league, home_team, away_team, home_score, away_score,
         result, sporttery_match_id) VALUES(?,?,?,?,?,?,?,?)''',
        ('2026-11-25', 'Test', 'Home', 'Away', 2, 1, 'H', 1))
    with sqlite_store.transaction(conn, immediate=True):
        info = historical.build_derived(conn, now='2026-11-25 12:00:00')
    assert info['rows_team_rolling_stats'] == 2
    assert info['rows_team_elo_history'] == 2
    assert conn.execute('SELECT COUNT(*) FROM team_rolling_stats').fetchone()[0] == 2
    indexes = {row[1] for row in conn.execute('PRAGMA index_list(historical_matches)')}
    assert {'idx_hm_date_num', 'idx_hm_league_date', 'idx_hm_home_date',
            'idx_hm_away_date'} <= indexes
    conn.close()
    conn = historical.open_db(path, derived=True)
    assert conn.execute('PRAGMA user_version').fetchone()[0] == 3
    conn.close()


def test_sporttery_history_migrates_and_writes_odds(tmp_path, monkeypatch):
    import sporttery_history

    path = tmp_path / 'sporttery_history.db'
    monkeypatch.setattr(sporttery_history, 'DB_PATH', str(path))
    conn = sporttery_history.db()
    conn.execute('''INSERT INTO matches(matchId, matchDate, odds_fetched)
                    VALUES(1, '2026-11-25', 0)''')
    conn.commit()
    conn.close()
    rows = [(1, 'HAD', '{"h":2.0}', '{"h":1.8}')]
    monkeypatch.setattr(sporttery_history, 'fetch_one', lambda _mid: (1, rows))
    sporttery_history.odds(10)

    conn = sqlite_store.connect(path, read_only=True)
    assert conn.execute('SELECT odds_fetched FROM matches WHERE matchId=1').fetchone()[0] == 1
    assert conn.execute('SELECT pool FROM odds').fetchall() == [('HAD',)]
    assert conn.execute('PRAGMA user_version').fetchone()[0] == 3
    indexes = {row[1] for row in conn.execute('PRAGMA index_list(matches)')}
    assert {'idx_matches_date', 'idx_matches_odds_date'} <= indexes
    conn.close()


def test_hhad_connect_applies_indexes_and_uses_transaction(tmp_path, monkeypatch):
    path = tmp_path / 'hhad.db'
    conn = hhad_log.connect(str(path))
    indexes = {row[1] for row in conn.execute('PRAGMA index_list(hhad_snapshots)')}
    assert {'idx_hhad_date_teams', 'idx_hhad_origin_date'} <= indexes
    conn.close()
    data = _prediction('A', '2026-11-25')
    data['results']['A']['prob_state']['hhad'] = {
        'matrix_sources': {'shin': [0.4, 0.3, 0.3]},
        'final_probs': [0.45, 0.3, 0.25],
    }
    data['results']['A']['HHAD'] = {'handicap': -1.0}
    monkeypatch.setattr(hhad_log, 'db_path', lambda: str(path))
    assert hhad_log.log_pred_snapshots(data) == 1
    conn = sqlite_store.connect(path, read_only=True)
    assert conn.execute('SELECT origin, p_final FROM hhad_snapshots').fetchone() == (
        'pred', '[0.45, 0.3, 0.25]')
    conn.close()


def test_sporttery_history_legacy_db_adopts_ledger_without_data_loss(tmp_path):
    """存量 sporttery_history.db (无台账、非 WAL) 可幂等接管, 不丢行。"""
    import sporttery_history
    from storage.migrations import audit_ledger, migrate

    path = tmp_path / 'sporttery_history.db'
    legacy = sqlite3.connect(str(path))
    try:
        legacy.execute('''CREATE TABLE matches(
            matchId INTEGER PRIMARY KEY, matchDate TEXT, matchNumStr TEXT,
            league TEXT, home TEXT, away TEXT, homeId INTEGER, awayId INTEGER,
            score TEXT, halfScore TEXT, winFlag TEXT, goalLine TEXT,
            close_h REAL, close_d REAL, close_a REAL, poolStatus TEXT,
            odds_fetched INTEGER DEFAULT 0)''')
        legacy.execute('''CREATE TABLE odds(
            matchId INTEGER, pool TEXT, init_json TEXT, close_json TEXT,
            PRIMARY KEY(matchId, pool))''')
        legacy.execute('CREATE TABLE scan_meta('
                       'league TEXT, matchDate TEXT, PRIMARY KEY(league, matchDate))')
        legacy.execute("INSERT INTO matches(matchId, matchDate) VALUES(7, '2026-11-11')")
        legacy.execute("INSERT INTO odds VALUES(7, 'HAD', '{}', '{}')")
        legacy.commit()
        assert legacy.execute('PRAGMA journal_mode').fetchone()[0].lower() == 'delete'
    finally:
        legacy.close()

    conn = sqlite_store.connect(path)
    try:
        assert conn.execute('PRAGMA journal_mode').fetchone()[0].lower() == 'wal'
        assert migrate(conn, sporttery_history._HISTORY_MIGRATIONS,
                       domain='sporttery_history') == [1, 2, 3]
        audit = audit_ledger(conn, expected_versions={'sporttery_history': 3})
        assert audit['status'] == 'ok'
        assert audit['migration_count'] == 3
        assert conn.execute('PRAGMA user_version').fetchone()[0] == 3
        assert conn.execute('SELECT COUNT(*) FROM matches').fetchone()[0] == 1
        assert conn.execute('SELECT COUNT(*) FROM odds').fetchone()[0] == 1
        indexes = {row[1] for row in conn.execute('PRAGMA index_list(matches)')}
        assert {'idx_matches_date', 'idx_matches_odds_date'} <= indexes
    finally:
        conn.close()

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from scripts import storage_migrate
from storage.backup import list_backups
from storage.migrations import Migration, migrate
from storage.sqlite import connect


def _definitions(*, failing_verification=False):
    sim = (
        Migration(1, 'base', statements=(
            'CREATE TABLE sample_items(id INTEGER PRIMARY KEY, stake REAL)',
        )),
        Migration(2, 'base_index', statements=(
            'CREATE INDEX idx_sim_id ON sample_items(id)',
        )),
    )
    sim_tail = [
        'ALTER TABLE sample_items ADD COLUMN legacy INTEGER DEFAULT 0',
        'UPDATE sample_items SET legacy=1 WHERE stake IS NULL',
    ]
    verification = (
        Migration(1, 'verification_base', statements=(
            'CREATE TABLE verify_history(id INTEGER PRIMARY KEY)',
            'CREATE INDEX idx_verify_id ON verify_history(id)',
        )),
    )
    if failing_verification:
        verification += (
            Migration(2, 'verification_run', statements=(
                'ALTER TABLE verify_history ADD COLUMN run_id TEXT',
                'INSERT INTO missing_verification_table VALUES(1)',
            )),
        )
    return {
        'sample': sim + (Migration(3, 'money_cutover', statements=tuple(sim_tail)),),
        'verification': verification,
    }


def _make_workspace(tmp_path, *, definitions=None):
    definitions = definitions or _definitions()
    folder = tmp_path / 'predictions'
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / 'regression.db'
    conn = connect(path)
    try:
        with conn:
            migrate(conn, definitions['sample'], domain='sample', target=2)
            migrate(conn, definitions['verification'], domain='verification', target=1)
            conn.execute('INSERT INTO sample_items(id, stake) VALUES(1, NULL)')
            conn.execute('INSERT INTO sample_items(id, stake) VALUES(2, 100)')
    finally:
        conn.close()
    return path, definitions


def _sample_domains():
    return dict(storage_migrate.DATABASE_DOMAINS,
                **{'regression.db': ('sample', 'verification')})


def _plan(tmp_path, definitions):
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(storage_migrate, 'DATABASE_DOMAINS', _sample_domains())
        return storage_migrate.plan_workspace(
            tmp_path, databases=(('regression', 'regression.db', True),),
            definitions=definitions)


def _apply(tmp_path, definitions, *, keep=5):
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(storage_migrate, 'DATABASE_DOMAINS', _sample_domains())
        return storage_migrate.apply_workspace(
            tmp_path, backup_keep=keep,
            databases=(('regression', 'regression.db', True),), definitions=definitions)


def _versions(path):
    conn = connect(path, read_only=True)
    try:
        return dict(conn.execute(
            'SELECT domain, MAX(version) FROM schema_migrations GROUP BY domain'))
    finally:
        conn.close()


def test_plan_is_read_only_and_lists_pending_migration(tmp_path):
    path, definitions = _make_workspace(tmp_path)
    before = path.read_bytes()

    report = _plan(tmp_path, definitions)

    assert report['overall'] == 'pending'
    assert report['read_only'] is True
    assert report['production_changed'] is False
    assert report['pending_migration_count'] == 1
    domain = report['databases'][0]['domains'][0]
    assert domain['domain'] == 'sample'
    assert domain['current_version'] == 2
    assert domain['code_version'] == 3
    assert domain['pending_migrations'][0]['name'] == 'money_cutover'
    assert path.read_bytes() == before
    assert not (tmp_path / 'predictions' / 'backups').exists()


def test_apply_backs_up_and_migrates_in_one_transaction(tmp_path):
    path, definitions = _make_workspace(tmp_path)

    report = _apply(tmp_path, definitions)

    assert report['overall'] == 'ok'
    assert report['production_changed'] is True
    assert report['planned_migration_count'] == 1
    assert report['pending_migration_count'] == 0
    assert report['applied_database_count'] == 1
    item = report['databases'][0]
    assert item['status'] == 'applied'
    assert item['applied_versions'] == {'sample': [3]}
    assert item['domains'][0]['status'] == 'applied'
    assert item['domains'][0]['pending_migrations'] == []
    assert item['post_integrity_check'] == ['ok']
    backup = Path(item['backup'])
    assert backup.is_file()
    assert backup.parent == path.parent / 'backups'
    assert list_backups(backup.parent, prefix='pre_migrate_regression')
    assert _versions(path) == {'sample': 3, 'verification': 1}
    conn = connect(path, read_only=True)
    try:
        assert conn.execute(
            'SELECT id, stake, legacy FROM sample_items ORDER BY id').fetchall() == [
                (1, None, 1), (2, 100, 0)]
    finally:
        conn.close()


@pytest.mark.parametrize(('column', 'value'), [
    ('checksum', '0' * 64),
    ('name', 'changed_name'),
])
def test_fingerprint_mismatch_blocks_apply_without_writes(tmp_path, column, value):
    path, definitions = _make_workspace(tmp_path)
    conn = connect(path)
    try:
        conn.execute(
            f'UPDATE schema_migrations SET {column}=? WHERE domain=? AND version=1',
            (value, 'sample'))
        conn.commit()
    finally:
        conn.close()
    before = path.read_bytes()

    plan = _plan(tmp_path, definitions)
    report = _apply(tmp_path, definitions)

    assert plan['overall'] == 'blocked'
    assert any('名称或 checksum' in error for error in plan['databases'][0]['errors'])
    assert report['overall'] == 'fail'
    assert report['apply_executed'] is False
    assert report['production_changed'] is False
    assert report['backups'] == []
    assert path.read_bytes() == before


def test_unmanaged_database_is_not_adopted(tmp_path):
    definitions = _definitions()
    path = tmp_path / 'predictions' / 'regression.db'
    path.parent.mkdir()
    conn = sqlite3.connect(path)
    conn.execute('CREATE TABLE sample_items(id INTEGER PRIMARY KEY, stake REAL)')
    conn.commit()
    conn.close()
    before = path.read_bytes()

    plan = _plan(tmp_path, definitions)
    report = _apply(tmp_path, definitions)

    assert plan['overall'] == 'blocked'
    assert any('缺少迁移台账' in error for error in plan['databases'][0]['errors'])
    assert report['overall'] == 'fail'
    assert report['backups'] == []
    assert path.read_bytes() == before


def test_missing_database_blocks_plan_and_apply(tmp_path):
    definitions = _definitions()

    plan = _plan(tmp_path, definitions)
    report = _apply(tmp_path, definitions)

    assert plan['overall'] == 'blocked'
    assert plan['databases'][0]['exists'] is False
    assert report['overall'] == 'fail'
    assert report['production_changed'] is False
    assert not (tmp_path / 'predictions' / 'regression.db').exists()


@pytest.mark.parametrize(('flags', 'message'), [
    (['--apply'], '必须同时提供 --apply --yes'),
    (['--yes'], '--yes 只能与 --apply 同用'),
])
def test_cli_requires_double_confirmation(tmp_path, flags, message, capsys):
    path, _definitions = _make_workspace(tmp_path)
    before = path.read_bytes()

    code = storage_migrate.main(['--workspace', str(tmp_path), *flags])

    assert code == 2
    assert message in capsys.readouterr().err
    assert path.read_bytes() == before


def test_later_domain_failure_rolls_back_earlier_domain_and_keeps_backup(tmp_path):
    definitions = _definitions(failing_verification=True)
    path, _ = _make_workspace(tmp_path, definitions=definitions)

    report = _apply(tmp_path, definitions)

    assert report['overall'] == 'fail'
    assert report['production_changed'] is False
    assert report['backups']
    item = report['databases'][0]
    assert item['status'] == 'fail'
    assert any('已回滚' in error for error in item['errors'])
    assert _versions(path) == {'sample': 2, 'verification': 1}
    conn = connect(path, read_only=True)
    try:
        assert 'legacy' not in {row[1] for row in conn.execute('PRAGMA table_info(sample_items)')}
        assert 'run_id' not in {row[1] for row in conn.execute('PRAGMA table_info(verify_history)')}
    finally:
        conn.close()
    assert list_backups(path.parent / 'backups', prefix='pre_migrate_regression')


def test_backup_failure_prevents_migration(tmp_path, monkeypatch):
    path, definitions = _make_workspace(tmp_path)
    before = path.read_bytes()

    def fail_backup(*_args, **_kwargs):
        raise OSError('backup unavailable')

    monkeypatch.setattr(storage_migrate, 'backup_database', fail_backup)
    report = _apply(tmp_path, definitions)

    assert report['overall'] == 'fail'
    assert report['production_changed'] is False
    assert any('backup unavailable' in error for error in report['databases'][0]['errors'])
    assert path.read_bytes() == before


def test_cli_plan_json_stdout_contains_only_json(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(
        storage_migrate, 'DATABASES', (('regression', 'regression.db', True),))

    code = storage_migrate.main(['--workspace', str(tmp_path), '--json'])

    assert code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload['overall'] == 'blocked'
    assert payload['production_changed'] is False


def test_cli_apply_writes_json_report_and_clean_stdout(tmp_path, monkeypatch, capsys):
    _path, definitions = _make_workspace(tmp_path)
    monkeypatch.setattr(storage_migrate, '_load_definitions', lambda: definitions)
    monkeypatch.setattr(storage_migrate, 'DATABASE_DOMAINS', _sample_domains())
    monkeypatch.setattr(
        storage_migrate, 'DATABASES', (('regression', 'regression.db', True),))

    code = storage_migrate.main([
        '--workspace', str(tmp_path), '--apply', '--yes', '--write', '--json'])

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload['overall'] == 'ok'
    assert payload['production_changed'] is True
    assert payload['report_path'] == str(tmp_path / 'predictions' / 'storage_migration.json')
    saved = json.loads((tmp_path / 'predictions' / 'storage_migration.json').read_text('utf-8'))
    assert saved['schema'] == storage_migrate.REPORT_SCHEMA
    assert saved['applied_database_count'] == 1

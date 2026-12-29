"""sporttery_history.db 退役与 Parquet 冻结归档迁移契约。"""
from __future__ import annotations

import inspect
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_sporttery_history_sqlite_and_collector_retired():
    assert not (ROOT / 'sporttery_history.py').exists()
    assert not (ROOT / 'predictions' / 'sporttery_history.db').exists()


def test_storage_declarations_have_no_sporttery_history():
    from scripts import storage_migrate
    from storage import health, layout, migrations

    assert 'sporttery_history' not in migrations.SCHEMA_VERSION_CATALOG
    assert not any(name == 'sporttery_history.db' for _, name, _ in health.DATABASES)
    assert 'sporttery_history.db' not in health.DATABASE_DOMAINS
    assert 'sporttery_history.db' not in health._ORPHAN_CHECKS
    assert 'sporttery_history' not in layout.SECONDARY_DB_FILENAMES
    assert 'sporttery_history.db' not in layout.DATABASE_DOMAINS
    assert not hasattr(layout.Layout, 'sporttery_history_db')
    assert 'sporttery_history' not in storage_migrate._load_definitions()


def test_model_upgrades_reads_frozen_parquet_archive():
    import model_upgrades
    from storage.lake.full import FROZEN_NAMESPACES

    assert 'sporttery_history' in FROZEN_NAMESPACES
    assert not hasattr(model_upgrades, 'HISTORY_DB')
    assert 'HISTORY_DB' not in inspect.getsource(model_upgrades)
    assert 'sporttery_history__matches' in inspect.getsource(
        model_upgrades.fit_odds_calibrator)
    assert 'sporttery_history__matches' in inspect.getsource(
        model_upgrades.dc_ratio_fit)


def test_doctor_no_longer_checks_retired_db():
    source = (ROOT / 'run.py').read_text(encoding='utf-8')
    assert 'sporttery_history.db' not in source


def test_offline_scripts_read_parquet_views():
    names = (
        'backfill_hhad_snapshots.py', 'deep_analysis.py',
        'backtest_hhad_sources.py', 'history_analysis.py', 'data_health.py',
    )
    for name in names:
        source = (ROOT / 'scripts' / name).read_text(encoding='utf-8')
        assert 'sporttery_history.db' not in source, name
        assert 'sporttery_history__' in source, name

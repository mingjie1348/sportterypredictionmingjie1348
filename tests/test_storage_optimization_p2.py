"""P2: 自动分区、分级备份保留/月度恢复演练、湖仓可观测性回归测试。"""
from __future__ import annotations

import sqlite3

import pytest

pytest.importorskip('pyarrow', reason='pyarrow 是湖仓导出依赖')
pytest.importorskip('duckdb', reason='duckdb 是湖仓查询依赖')

from storage.backup import backup_database, monthly_restore_drill, tiered_retention  # noqa: E402
from storage.health import run_health  # noqa: E402
from storage.lake.full import (  # noqa: E402
    ROW_GROUP_SIZE, auto_partition, export_full_lake, full_lake_freshness,
)
from storage.lake.full_query import FullLakeReader  # noqa: E402
from storage.lake.observability import load_observability, record_event  # noqa: E402


def _seed(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(str(path))
    c.execute('CREATE TABLE t(id INTEGER PRIMARY KEY, match_date TEXT, season TEXT, v INTEGER)')
    c.executemany('INSERT INTO t VALUES (?,?,?,?)', rows)
    c.commit()
    c.close()


def test_p21_auto_partition_quarter_and_row_group(tmp_path):
    assert ROW_GROUP_SIZE == 256_000
    assert auto_partition('historical_odds', 'odds_change_history', 341439, 1000, 'match_date') == 'month'
    assert auto_partition('historical_odds', 'team_elo_history', 32000, 1000, 'match_date') == 'quarter'
    assert auto_partition('portal', 'batches', 50, 1000, 'match_date') is None
    assert auto_partition('portal', 'batches', 100, 1000, '') is None

    db = tmp_path / 'predictions' / 'historical_odds.db'
    _seed(db, [(i, '2025-%02d-01' % ((i - 1) % 12 + 1), None, i) for i in range(1, 26)])
    # 用 monkeypatch 降低阈值以在小型测试库触发季度分区
    import storage.lake.full as lf
    mp = pytest.MonkeyPatch()
    mp.setattr(lf, 'AUTO_PARTITION_ROWS', 50)
    try:
        out = tmp_path / 'lake' / 'databases'
        m = export_full_lake(root=tmp_path, out_dir=out)
        entry = m['databases']['historical_odds']['tables']['t']
        assert entry['partition'] == 'quarter'
        assert all('p_quarter=' in f['path'] for f in entry['files'])
        assert full_lake_freshness(out, tmp_path)['fresh'] is True
        with FullLakeReader(out, root=tmp_path) as lake:
            assert lake.count('historical_odds__t') == 25
            assert lake.query('SELECT season, COUNT(*) AS n FROM historical_odds__t '
                              'GROUP BY season') == [{'season': None, 'n': 25}]
    finally:
        mp.undo()


def test_p22_tiered_retention_and_monthly_drill(tmp_path):
    src = tmp_path / 'predictions' / 'regression.db'
    _seed(src, [(1, '2026-01-01', None, 10)])
    bdir = tmp_path / 'predictions' / 'backups'
    names = []
    for _ in range(4):
        names.append(backup_database(src, bdir, prefix='regression', keep=None).name)
    manual = bdir / 'manual_rollback.db'
    manual.write_bytes(b'x' * 1024)
    plan = tiered_retention(bdir, max_total_bytes=1024 * 1024, keep={'regression': 2})
    assert plan['delete_count'] == 2
    assert manual.name not in plan['delete']
    assert names[0] in plan['delete'] and names[1] in plan['delete']
    done = tiered_retention(bdir, max_total_bytes=1024 * 1024,
                            keep={'regression': 2}, apply=True)
    assert done['applied'] is True
    assert manual.is_file()
    drill = monthly_restore_drill(bdir, sources={'regression': src}, month='2026-12')
    assert drill['status'] == 'ok'
    assert drill['results']['regression']['backup'] == names[-1]
    assert (bdir / 'restore_drill.json').is_file()


def test_p23_observability_wired_into_health(tmp_path):
    record_event('export', elapsed_s=1.5, incremental=True, root=tmp_path)
    record_event('reconcile', elapsed_s=2.0, ok=False,
                 errors=['t: 不一致'], root=tmp_path)
    record_event('freshness', elapsed_s=0.01, stale=True, ok=False, root=tmp_path)
    obs = load_observability(tmp_path)
    assert obs['counters']['export_count'] == 1
    assert obs['counters']['export_incremental_count'] == 1
    assert obs['counters']['reconcile_fail_count'] == 1
    assert obs['counters']['stale_count'] == 1
    assert obs['counters']['validation_fail_count'] == 2
    assert obs['timings']['export_last_s'] == 1.5

    rep = run_health(tmp_path)
    lake = rep['lake_observability']
    assert lake['counters']['stale_count'] == 1
    assert lake['warnings']
    assert rep['overall'] in ('warn', 'fail')

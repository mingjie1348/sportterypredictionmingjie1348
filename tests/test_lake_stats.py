"""阶段② 复盘统计消费端回归: mcnemar_vs_market 双后端结果一致。"""
from __future__ import annotations

import sqlite3

import pytest

from scripts.lake_stats import _load_market_hist_sqlite
from storage.lake.datasets import compare_values, load_market_hist
from storage.lake.full import export_full_lake
from storage.lake.full_query import FullLakeReader
from storage.lake.query import LakeStale
from tests.test_lake import DDL as BASE_DDL, ROWS as BASE_ROWS
from verification.stats import mcnemar_vs_market

DDL = dict(BASE_DDL)
DDL['historical_matches'] = '''
    CREATE TABLE historical_matches(
      id INTEGER PRIMARY KEY, match_date TEXT, league TEXT,
      home_team TEXT, away_team TEXT, home_score INTEGER, away_score INTEGER,
      result TEXT, sp_had_h REAL, sp_had_d REAL, sp_had_a REAL)'''
ROWS = dict(BASE_ROWS)
# 14 场: 主胜/平/负交替; 市场多数看主胜, 模型在头两场看平, 覆盖 b/c 与配对 RPS
ROWS['historical_matches'] = [
    (i + 1, f'2026-01-{i + 1:02d}', '英超', f'主队{i + 1}', f'客队{i + 1}',
     2 if i % 3 == 0 else (1 if i % 3 == 1 else 0),
     0 if i % 3 == 0 else (1 if i % 3 == 1 else 2),
     'H' if i % 3 == 0 else ('D' if i % 3 == 1 else 'A'),
     1.7, 3.6, 5.2)
    for i in range(14)
]

VERIFIED = [
    {
        'match_date': r[1], 'home': r[3], 'away': r[4],
        'actual_had': {'H': '胜', 'D': '平', 'A': '负'}[r[7]],
        'had_hit': 1,
        'pred_had_p': '25%/55%/20%' if i < 2 else '55%/25%/20%',
    }
    for i, r in enumerate(ROWS['historical_matches'])
]


@pytest.fixture
def tiny_lake(tmp_path):
    db = tmp_path / 'predictions' / 'historical_odds.db'
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db)
    for name, ddl in DDL.items():
        conn.execute(ddl)
        conn.executemany('INSERT INTO %s VALUES (%s)'
                         % (name, ','.join('?' * len(ROWS[name][0]))), ROWS[name])
    conn.commit()
    conn.close()
    out = tmp_path / 'databases'
    export_full_lake(root=tmp_path, out_dir=out)
    return out, db


def test_market_hist_rows_identical(tiny_lake):
    out, db = tiny_lake
    assert load_market_hist(out_dir=out) == _load_market_hist_sqlite(db)


def test_mcnemar_identical_both_backends(tiny_lake):
    out, db = tiny_lake
    sq = mcnemar_vs_market(VERIFIED, str(db))
    with FullLakeReader(out) as lake:
        dq = mcnemar_vs_market(VERIFIED, str(db), lake=lake)
    assert sq.get('available') and dq.get('available')
    assert dq['n_matched'] == len(VERIFIED)
    delta, diffs = compare_values(sq, dq)
    assert delta == 0.0 and not diffs
    assert sq['b_model_only'] == dq['b_model_only'] == 1
    assert sq['c_market_only'] == dq['c_market_only'] == 1


def test_mcnemar_accepts_lake_reader_instance(tiny_lake):
    out, db = tiny_lake
    with FullLakeReader(out, verify=False) as lake:
        res = mcnemar_vs_market(VERIFIED, str(db), lake=lake)
    assert res['available'] and res['n_matched'] == len(VERIFIED)


def test_mcnemar_env_switch_uses_lake(tiny_lake, monkeypatch):
    """设置 SPORTTERY_LAKE=1 后, 不传 lake 参数也会走湖仓路径。"""
    out, db = tiny_lake
    monkeypatch.setenv('SPORTTERY_LAKE', '1')
    monkeypatch.setattr('storage.lake.datasets.DEFAULT_LAKE_DIR', out)
    missing = db.parent / 'missing.db'
    res = mcnemar_vs_market(VERIFIED, str(missing))
    assert res['available'] and res['n_matched'] == len(VERIFIED)


def test_mcnemar_lake_stale_raises(tiny_lake):
    """源库更新后湖仓未重导出时, 必须显式报错而非静默返回无赔率数据。"""
    out, db = tiny_lake
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO historical_matches VALUES "
                 "(99, '2026-02-01', '英超', '新主队', '新客队', 1, 0, 'H', 1.8, 3.5, 4.9)")
    conn.commit()
    conn.close()
    with pytest.raises(LakeStale):
        with FullLakeReader(out) as lake:
            mcnemar_vs_market(VERIFIED, str(db), lake=lake)

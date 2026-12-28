"""阶段② 消费端切换回归: DC 重训双后端 (SQLite / Parquet) 结果一致。"""
from __future__ import annotations

import sqlite3

import pytest

import model_upgrades as mu
from scripts.lake_dc import _compare
from storage.lake.datasets import load_dc_games, load_league_goal_summary
from storage.lake.full import export_full_lake
from tests.test_lake import DDL as BASE_DDL, ROWS as BASE_ROWS

# 在阶段① 的最小 fixture 上补 away_score, 以覆盖 DC 所需完整字段
DDL = dict(BASE_DDL)
DDL['historical_matches'] = '''
    CREATE TABLE historical_matches(
      match_date TEXT, league TEXT, home_team TEXT, away_team TEXT,
      home_score INTEGER, away_score INTEGER, sp_had_h REAL)'''
ROWS = dict(BASE_ROWS)
ROWS['historical_matches'] = [r[:5] + (1 if r[4] == 2 else 0,) + r[5:]
                              for r in BASE_ROWS['historical_matches']]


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


def test_dc_games_match_sqlite(tiny_lake):
    out, db = tiny_lake
    assert load_dc_games(out_dir=out) == mu._load_historical_games(db)


def test_dc_fit_identical_from_lake_and_sqlite(tiny_lake):
    out, db = tiny_lake
    g_sq = mu._load_historical_games(db)
    g_lake = load_dc_games(out_dir=out)
    kwargs = dict(min_samples=2, iters=3, xi_grid=(0.0045,))
    m_sq = mu.dc_mle_fit(games=g_sq, **kwargs)
    m_lake = mu.dc_mle_fit(games=g_lake, **kwargs)
    assert m_sq is not None and m_lake is not None
    max_delta, diffs = _compare(m_sq, m_lake)
    assert max_delta == 0.0 and not diffs


def test_league_summary_matches_sqlite(tiny_lake):
    out, db = tiny_lake
    rows = load_league_goal_summary(out_dir=out, min_date='2026-01-01')
    assert len(rows) == 1
    assert rows[0]['league'] == '英超' and rows[0]['n'] == 2
    assert rows[0]['avg_home'] == 1.5


def test_compare_detects_numeric_drift():
    a = {'teams': {'曼城': {'att': 1.2, 'def': 0.9}}, 'xi': 0.0045}
    b = {'teams': {'曼城': {'att': 1.25, 'def': 0.9}}, 'xi': 0.0045}
    delta, diffs = _compare(a, b)
    assert delta == pytest.approx(0.05)
    assert any('att' in d for d in diffs)

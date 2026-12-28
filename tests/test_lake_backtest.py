"""阶段② 回测装载器双后端回归测试 (SQLite vs Parquet 湖仓)。"""
from __future__ import annotations

import sqlite3

import pytest

import scripts.backtest_ttg as bt
from storage.lake.datasets import compare_values
from storage.lake.full import export_full_lake
from storage.lake.full_query import FullLakeReader

# 覆盖 backtest_ttg 五个装载器所需的最小字段集
DDL = {
    'historical_matches': '''
        CREATE TABLE historical_matches(
          id INTEGER, match_date TEXT, league TEXT, home_team TEXT, away_team TEXT,
          home_score INTEGER, away_score INTEGER,
          sp_had_h REAL, sp_had_d REAL, sp_had_a REAL)''',
    'odds_change_history': '''
        CREATE TABLE odds_change_history(
          match_db_id INTEGER, match_date TEXT, league TEXT, home_team TEXT, away_team TEXT,
          odds_type TEXT, seq INTEGER, update_time TEXT,
          sporttery_match_id, ttg_data TEXT)''',
    'team_xg': '''
        CREATE TABLE team_xg(
          match_date TEXT, league TEXT, home_team TEXT, away_team TEXT,
          home_xg REAL, away_xg REAL, home_goals INTEGER, away_goals INTEGER,
          home_ppda REAL, away_ppda REAL, is_result INTEGER)''',
    'team_rolling_stats': '''
        CREATE TABLE team_rolling_stats(
          team_name TEXT, match_date TEXT, sporttery_match_id INTEGER,
          avg_gf_overall_post REAL, avg_ga_overall_post REAL,
          games_total_post INTEGER, form_wr_post REAL, form_string_post TEXT)''',
    'team_elo_history': '''
        CREATE TABLE team_elo_history(team_name TEXT, match_date TEXT, elo_post REAL)''',
}
ROWS = {
    'historical_matches': [
        (1, '2026-01-05', '英超', '曼城', '利物浦', 2, 1, 1.8, 3.2, 4.5),
        (2, '2026-02-03', '英超', '阿森纳', '切尔西', 1, 1, 2.4, 3.1, 3.2),
    ],
    'odds_change_history': [
        (1, '2026-01-05', '英超', '曼城', '利物浦', 'ttg', 1, '10:00', 26001,
         '{"s0":9.0,"s1":5.0,"s2":3.0,"s3":2.5,"s4":3.0,"s5":5.0,"s6":9.0}'),
        (2, '2026-02-03', '英超', '阿森纳', '切尔西', 'had', 1, '10:00', '周日001', None),
    ],
    'team_xg': [
        ('2026-01-05', '英超', '曼城', '利物浦', 1.7, 1.1, 2, 1, None, None, 1),
        ('2026-02-03', '英超', '阿森纳', '切尔西', 1.3, 0.9, 1, 1, None, None, 1),
    ],
    'team_rolling_stats': [
        ('曼城', '2026-01-05', 26001, 1.8, 0.9, 5, 0.7, 'WWWDW'),
    ],
    'team_elo_history': [
        ('曼城', '2026-01-05', 1900.0),
    ],
}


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


def test_backtest_loaders_identical_from_lake(tiny_lake, monkeypatch):
    out, db = tiny_lake
    monkeypatch.setattr(bt, 'DB_PATH', str(db))
    loaders = [
        ('load_matches', lambda: bt.load_matches()),
        ('load_ttg_odds', bt.load_ttg_odds),
        ('load_team_xg', bt.load_team_xg),
        ('load_rolling', bt.load_rolling),
        ('load_league_maps', bt.load_league_maps),
    ]
    monkeypatch.setattr(bt, '_LAKE', None)
    expected = {name: fn() for name, fn in loaders}
    with FullLakeReader(out, verify=False) as lake:
        monkeypatch.setattr(bt, '_LAKE', lake)
        actual = {name: fn() for name, fn in loaders}
    for name in expected:
        a, b = expected[name], actual[name]
        if hasattr(a, 'default_factory'):
            a, b = dict(a), dict(b)
        delta, diffs = compare_values(a, b)
        assert delta == 0.0 and not diffs, (name, diffs)


def test_compare_values_on_nested_structures():
    assert compare_values({'a': [1, 2.0]}, {'a': (1, 2.0)})[1]
    assert not compare_values({'a': 1}, {'a': 1.0000000000001})[1]
    assert compare_values({'a': 1}, {'a': 1.01})[1]

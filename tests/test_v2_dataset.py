import sqlite3

from prediction_v2.dataset import (
    FEATURE_NAMES, _before, _xg_mean, build_dataset, had_target,
    hhad_target, parse_goal_line,
)


def _create_db(path):
    conn = sqlite3.connect(path)
    conn.executescript('''
        CREATE TABLE historical_matches (
            id INTEGER PRIMARY KEY, sporttery_match_id TEXT, match_date TEXT,
            league TEXT, home_team TEXT, away_team TEXT, home_score INTEGER,
            away_score INTEGER, sp_match_num TEXT
        );
        CREATE TABLE odds_change_history (
            id INTEGER PRIMARY KEY, match_db_id INTEGER, odds_type TEXT,
            h REAL, d REAL, a REAL, goal_line TEXT, seq INTEGER, update_time TEXT
        );
        CREATE TABLE team_rolling_stats (
            id INTEGER PRIMARY KEY, team_name TEXT, match_date TEXT,
            avg_gf_overall_post REAL, avg_ga_overall_post REAL,
            avg_gf_overall_10_post REAL, avg_ga_overall_10_post REAL,
            form_wr_post REAL, games_total_post INTEGER
        );
        CREATE TABLE team_elo_history (
            id INTEGER PRIMARY KEY, team_name TEXT, match_date TEXT, elo_pre_k30 REAL
        );
        CREATE TABLE team_xg (
            match_date TEXT, league TEXT, home_team TEXT, away_team TEXT,
            home_goals INTEGER, away_goals INTEGER, home_xg REAL, away_xg REAL,
            home_xg_shot REAL, away_xg_shot REAL, source TEXT,
            home_shots INTEGER, away_shots INTEGER, home_sot INTEGER, away_sot INTEGER
        );
    ''')
    conn.executemany(
        'INSERT INTO historical_matches VALUES (?,?,?,?,?,?,?,?,?)',
        [(1, 's1', '2024-01-01', 'L', 'A', 'B', 2, 1, 'M1'),
         (2, 's2', '2024-01-02', 'L', 'C', 'D', 1, 1, 'M2'),
         (3, 's3', '2024-01-03', 'L', 'E', 'F', None, None, 'M3')],
    )
    conn.executemany(
        'INSERT INTO odds_change_history VALUES (?,?,?,?,?,?,?,?,?)',
        [(1, 1, 'had', 2.0, 3.0, 4.0, None, 1, '2024-01-01 10:00:00'),
         (2, 1, 'had', 2.1, 3.1, 4.1, None, 2, '2024-01-01 11:00:00'),
         (3, 1, 'hhad', 2.0, 3.0, 4.0, '-1', 1, '2024-01-01 10:00:00'),
         (4, 2, 'hhad', 2.0, 3.0, 4.0, '0', 1, '2024-01-02 10:00:00'),
         (5, 3, 'had', 2.0, 3.0, 4.0, None, 1, '2024-01-03 10:00:00')],
    )
    rolling = [
        (1, 'A', '2023-12-31', 1.5, 1.0, 1.4, 1.1, 0.6, 8),
        (2, 'B', '2023-12-31', 1.0, 1.5, 1.1, 1.4, 0.4, 8),
        (3, 'A', '2024-01-01', 99.0, 99.0, 99.0, 99.0, 1.0, 9),
        (4, 'B', '2024-01-01', 99.0, 99.0, 99.0, 99.0, 1.0, 9),
    ]
    conn.executemany('INSERT INTO team_rolling_stats VALUES (?,?,?,?,?,?,?,?,?)', rolling)
    conn.executemany('INSERT INTO team_elo_history VALUES (?,?,?,?)', [
        (1, 'A', '2023-12-31', 1500.0), (2, 'B', '2023-12-31', 1400.0),
        (3, 'A', '2024-01-01', 9999.0), (4, 'B', '2024-01-01', 9999.0),
    ])
    conn.execute('''
        INSERT INTO team_xg(match_date, league, home_team, away_team, home_xg, away_xg)
        VALUES (?,?,?,?,?,?)
    ''', ('2023-12-31', 'L', 'A', 'B', 1.8, 0.9))
    conn.execute('''
        INSERT INTO team_xg(match_date, league, home_team, away_team, home_xg, away_xg)
        VALUES (?,?,?,?,?,?)
    ''', ('2024-01-01', 'L', 'A', 'B', 88.0, 88.0))
    conn.commit()
    conn.close()


def test_target_and_goal_line_semantics():
    assert had_target(2, 1) == 0
    assert had_target(1, 1) == 1
    assert had_target(0, 1) == 2
    assert had_target(None, 1) is None
    assert parse_goal_line('+1.5') == 1.5
    assert parse_goal_line('-2') == -2.0
    assert parse_goal_line('0') is None
    assert parse_goal_line('bad') is None
    assert hhad_target(2, 1, -1) == 1
    assert hhad_target(3, 1, -1) == 0
    assert hhad_target(1, 1, -1) == 2


def test_asof_excludes_same_day_and_later_rows():
    idx = {'A': (['2023-12-31', '2024-01-01', '2024-01-02'],
                 [{'v': 1}, {'v': 99}, {'v': 100}])}
    assert _before(idx, 'A', '2024-01-01') == {'v': 1}
    assert _before(idx, 'A', '2024-01-03') == {'v': 100}
    assert _before(idx, 'A', '2023-12-31') is None
    xidx = {'A': (['2023-12-31', '2024-01-01'],
                  [{'xf': 1.0, 'xa': 2.0, 'match_date': '2023-12-31'},
                   {'xf': 99.0, 'xa': 99.0, 'match_date': '2024-01-01'}])}
    assert _xg_mean(xidx, 'A', '2024-01-01') == (1.0, 2.0, '2023-12-31')


def test_build_dataset_contract_closing_snapshot_and_missing(tmp_path):
    db = tmp_path / 'odds.db'
    _create_db(db)
    dataset = build_dataset(str(db))
    assert dataset.metadata['n_samples'] == 2
    assert dataset.metadata['n_matches'] == 1
    assert dataset.metadata['markets'] == {'HAD': 1, 'HHAD': 1}
    assert dataset.metadata['skipped'] == {'bad_target': 1}
    assert dataset.metadata['snapshot_pre_kickoff_verified'] is False
    assert dataset.metadata['snapshot_pre_kickoff_status'] == 'unverifiable_full_history'
    assert dataset.metadata['snapshot_schema_evidence'] == {
        'historical_matches_kickoff_columns': [],
        'odds_change_history_kickoff_columns': [],
        'update_time_semantics': 'odds_update_time_not_kickoff',
    }
    assert dataset.metadata['xg_feature_mode'] == 'stored_proxy_unverified_asof'
    had, hhad = dataset.samples
    assert had.market == 'HAD' and had.target == 0
    assert had.odds == (2.1, 3.1, 4.1)
    assert had.snapshot_seq == 2
    assert hhad.market == 'HHAD' and hhad.goal_line == -1.0 and hhad.target == 1
    assert len(had.features) == len(FEATURE_NAMES)
    assert had.features[:7][-1] > 0
    assert had.features[7:10] == (1500.0, 1400.0, 100.0)
    assert had.features[10:14] == (1.5, 1.0, 1.0, 1.5)
    assert had.feature_asof == '2023-12-31'
    assert all(v not in (99.0, 9999.0, 88.0) for v in had.features[7:])


def test_kickoff_candidate_column_does_not_verify_closing_snapshot(tmp_path):
    db = tmp_path / 'odds.db'
    _create_db(db)
    conn = sqlite3.connect(db)
    conn.execute('ALTER TABLE historical_matches ADD COLUMN kickoff_time TEXT')
    conn.commit()
    conn.close()

    dataset = build_dataset(str(db))
    assert dataset.metadata['snapshot_pre_kickoff_verified'] is False
    assert dataset.metadata['snapshot_pre_kickoff_status'] == 'unverifiable_full_history'
    assert dataset.metadata['snapshot_schema_evidence'][
        'historical_matches_kickoff_columns'] == ['kickoff_time']


def _add_strict_xg_fixture(path, *, expanded):
    conn = sqlite3.connect(path)
    conn.execute('INSERT INTO historical_matches VALUES (?,?,?,?,?,?,?,?,?)',
                 (4, 's4', '2024-01-03', 'L', 'A', 'B', 1, 0, 'M4'))
    conn.execute('INSERT INTO odds_change_history VALUES (?,?,?,?,?,?,?,?,?)',
                 (6, 4, 'had', 2.0, 3.0, 4.0, None, 1, '2024-01-03 10:00:00'))
    rows = [
        ('2023-12-28', 'A', 'B', 1, 0, 10, 8, 4, 3, 0.8, 0.6),
        ('2023-12-29', 'C', 'D', 2, 1, 12, 9, 5, 4, 1.1, 0.7),
        ('2023-12-30', 'E', 'B', 0, 0, 7, 6, 2, 2, 0.4, 0.4),
        ('2023-12-31', 'A', 'C', 1, 1, 9, 8, 3, 3, 0.6, 0.6),
        ('2024-01-03', 'A', 'B', 1, 0, 11, 7, 4, 2, 0.9, 0.5),
    ]
    if expanded:
        rows.extend([
            ('2024-01-03', 'C', 'D', 20, 19, 90, 80, 80, 70, 18.0, 17.0),
            ('2024-01-04', 'A', 'C', 30, 29, 99, 98, 97, 96, 29.0, 28.0),
        ])
    conn.executemany('''
        INSERT INTO team_xg(match_date, league, home_team, away_team, home_goals,
                            away_goals, home_xg, away_xg, home_xg_shot,
                            away_xg_shot, source, home_shots, away_shots,
                            home_sot, away_sot)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
    ''', [(date, 'L', home, away, hg, ag, hx, ax, hx, ax, 'fd_shot', hs, aws,
          hst, ast) for date, home, away, hg, ag, hs, aws, hst, ast, hx, ax in rows])
    conn.commit()
    conn.close()


def test_strict_xg_asof_excludes_same_day_and_future_fit_data(tmp_path):
    base_db = tmp_path / 'base.db'
    expanded_db = tmp_path / 'expanded.db'
    _create_db(base_db)
    _create_db(expanded_db)
    _add_strict_xg_fixture(base_db, expanded=False)
    _add_strict_xg_fixture(expanded_db, expanded=True)

    kwargs = dict(strict_xg_asof=True, min_xg_fit_matches=2, min_xg_scale_matches=1)
    base = build_dataset(str(base_db), **kwargs)
    expanded = build_dataset(str(expanded_db), **kwargs)
    base_target = next(sample for sample in base.samples if sample.match_id == 4)
    expanded_target = next(sample for sample in expanded.samples if sample.match_id == 4)
    assert base_target.features[22:24] == expanded_target.features[22:24]
    assert all(value is not None for value in base_target.features[22:24])
    assert base.metadata['xg_feature_mode'] == 'strict_asof_proxy'
    assert base.metadata['xg_asof']['same_day_excluded'] is True
    assert base.metadata['xg_asof']['future_excluded'] is True
    assert base.metadata['xg_asof']['is_real_xg'] is False


def test_dataset_build_is_deterministic(tmp_path):
    db = tmp_path / 'odds.db'
    _create_db(db)
    first = build_dataset(str(db))
    second = build_dataset(str(db))
    assert first.samples == second.samples
    assert first.metadata == second.metadata

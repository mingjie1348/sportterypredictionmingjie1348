"""xG 取数、零值语义、来源标注与 PDF 展示回归测试。"""
from __future__ import annotations

import datetime
import hashlib
import sqlite3
from types import SimpleNamespace

import pytest

from engine.lambda_model import opponent_adjusted_lambdas
from engine.xg import classify_xg_source, xg_source_label
from scripts import build_historical_odds, build_team_xg
from scripts.build_team_xg import build_name_map, fit_shot_model, parse_csv, shot_xg
from scripts.build_xg_nowscore import calibration_scale, parse_counts


def _table(col, shots, sot):
    return (
        f'<table class="piTable"><tr><td {col}="0">球员</td>'
        f'<td {col}="3">{shots}</td><td {col}="4">{sot}</td></tr></table>'
    )


def _fd_csv(rows):
    header = 'Date,HomeTeam,AwayTeam,FTHG,FTAG,HS,AS,HST,AST\n'
    return header + ''.join(','.join(map(str, row)) + '\n' for row in rows)


def _mapping_row(date, home, away):
    return {'date': datetime.date.fromisoformat(date), 'h': home, 'a': away, 'hs': 1, 'as_': 0}


def _team_xg_db(path):
    conn = sqlite3.connect(path)
    conn.execute('''CREATE TABLE historical_matches(
        league TEXT, match_date TEXT, home_team TEXT, away_team TEXT,
        home_score INTEGER, away_score INTEGER)''')
    conn.executemany('INSERT INTO historical_matches VALUES(?,?,?,?,?,?)', [
        ('英超', f'2024-08-{day:02d}', 'Home', 'Away', 1, 0) for day in range(1, 4)
    ])
    conn.commit()
    conn.close()


def _team_xg_csv(include_missing):
    rows = [(f'{day:02d}/08/24', 'Home', 'Away', 1, 0, 5, 2, 3, 1)
            for day in range(1, 4)]
    if include_missing:
        rows.append(('04/08/24', 'Home', 'Missing', 1, 0, 5, 2, 3, 1))
    return _fd_csv(rows)


def test_nowscore_parser_reads_home_tcol_and_away_tcol2():
    html = _table('tcol', 11, 2) + _table('tcol2', 11, 6)
    assert parse_counts(html) == (11, 2, 11, 6)


def test_nowscore_parser_still_accepts_legacy_tcol_away_table():
    html = _table('tcol', 8, 3) + _table('tcol', 5, 1)
    assert parse_counts(html) == (8, 3, 5, 1)


def test_nowscore_parser_ignores_stray_tcol2_cells_in_home_table():
    html = _table('tcol', 8, 3) + '<td tcol2="30"></td>' + _table('tcol2', 5, 1)
    assert parse_counts(html) == (8, 3, 5, 1)


def test_nowscore_parser_rejects_missing_away_player_rows():
    html = _table('tcol', 11, 2) + '<table class="piTable"></table>'
    assert parse_counts(html) is None


def test_nowscore_parser_accepts_real_zero_shot_side_with_rows():
    html = _table('tcol', 11, 2) + _table('tcol2', 0, 0)
    assert parse_counts(html) == (11, 2, 0, 0)


@pytest.mark.parametrize('html', [
    _table('tcol', 0, 0) + _table('tcol2', 0, 0),
    _table('tcol', 2, 3) + _table('tcol2', 5, 1),
    _table('tcol', 5, 1) + _table('tcol2', 2, 3),
])
def test_nowscore_parser_rejects_invalid_counts(html):
    assert parse_counts(html) is None


@pytest.mark.parametrize(('code', 'row'), [
    ('E1', ('10/11/24', 'Burnley', 'Swansea', 1, 0, 2, 9, 7, 4)),
    ('I1', ('30/10/26', 'Fiorentina', 'Atalanta', 2, 2, 14, 2, 4, 5)),
])
def test_fd_parser_rejects_sot_greater_than_shots(code, row):
    assert parse_csv(_fd_csv([row]), code, '2425') == []


def test_fd_parser_keeps_real_zero_shot_side():
    rows = parse_csv(_fd_csv([
        ('24/08/24', 'Porto', 'Rio Ave', 2, 0, 23, 0, 12, 0),
        ('02/03/25', 'Barcelona', 'Real Sociedad', 4, 0, 33, 0, 10, 0),
    ]), 'P1', '2425')
    assert len(rows) == 2
    assert [(row['ash'], row['ast']) for row in rows] == [(0, 0), (0, 0)]
    assert shot_xg(rows[0], 0.2, 0.05)[1] == 0.0


def test_fd_invalid_counts_do_not_enter_shot_model():
    valid = ('10/11/24', 'Burnley', 'Swansea', 1, 0, 15, 9, 7, 4)
    invalid = ('10/11/24', 'Burnley', 'Swansea', 1, 0, 2, 9, 7, 4)
    baseline = parse_csv(_fd_csv([valid]), 'E1', '2425')
    combined = parse_csv(_fd_csv([valid, invalid]), 'E1', '2425')
    assert fit_shot_model(combined, {'2425'}) == fit_shot_model(baseline, {'2425'})


def test_shot_xg_clips_negative_regression_outputs():
    row = {'hst': 1, 'hsh': 1, 'ast': 1, 'ash': 2}
    assert shot_xg(row, -1.0, -0.1) == (0.0, 0.0)


def test_calibration_uses_only_rows_before_cutoff():
    payload = [
        ('2024-01-01', 'A', 'B', 1, 1, 1.0, 1.0, 10, 5, 8, 4, 1),
        ('2026-01-01', 'A', 'B', 10, 10, 10.0, 10.0, 30, 20, 25, 15, 2),
    ]
    assert calibration_scale(payload, '2025-07-01') == pytest.approx(1.0)


def test_calibration_refuses_to_fit_without_pre_cutoff_rows():
    payload = [('2026-01-01', 'A', 'B', 1, 1, 1.0, 1.0, 10, 5, 8, 4, 1)]
    assert calibration_scale(payload, '2025-07-01') is None


def test_lambda_treats_zero_xg_as_valid_and_none_as_missing():
    home = {'n_games': 40, 'avg_xg_for': 0.0, 'avg_xg_against': 0.0}
    away = {'n_games': 40, 'avg_xg_for': 1.3, 'avg_xg_against': 1.3}
    lam_h, lam_a, detail = opponent_adjusted_lambdas(home, away, 1.3)
    assert detail['attack_h'] == pytest.approx(8 / 48, abs=1e-4)
    assert detail['defense_h'] == pytest.approx(8 / 48, abs=1e-4)
    assert lam_h == pytest.approx(1.3 * 8 / 48)
    assert lam_a == pytest.approx(1.3 * 8 / 48)

    missing = {'n_games': 40, 'avg_xg_for': None, 'avg_xg_against': None}
    lam_h, lam_a, detail = opponent_adjusted_lambdas(missing, away, 1.3)
    assert detail['attack_h'] == detail['defense_h'] == 1.0
    assert lam_h == pytest.approx(1.3)
    assert lam_a == pytest.approx(1.3)


def test_mixed_xg_source_classification_is_order_independent():
    real = {'xg_kind': 'real', 'source': 'understat', 'has_xg': True, 'is_proxy': False}
    shots = {'xg_kind': 'shots_proxy', 'source': 'fd_shot',
             'has_xg': False, 'is_proxy': True}
    goals = {'xg_kind': 'proxy', 'has_xg': False, 'is_proxy': True}
    assert classify_xg_source(real, shots) == classify_xg_source(shots, real) == 'shots_proxy'
    assert classify_xg_source(real, goals) == classify_xg_source(goals, real) == 'proxy'
    assert classify_xg_source() is None
    assert classify_xg_source({'xg_kind': 'unknown'}) == 'proxy'
    assert classify_xg_source(real, force_proxy=True) == 'proxy'
    assert 'proxy占位符' in xg_source_label('shots_proxy')
    assert 'proxy占位符' in xg_source_label('proxy')
    assert '非真实Understat' in xg_source_label('shots_proxy')
    assert '非真实Understat' in xg_source_label('proxy')


def test_xg_source_and_has_xg_flags_cannot_be_mislabeled_as_real():
    assert classify_xg_source({
        'xg_kind': 'real', 'source': 'fd_shot', 'has_xg': True, 'is_proxy': False,
    }) == 'shots_proxy'
    assert classify_xg_source({
        'xg_kind': 'real', 'source': 'ns_shot', 'has_xg': True, 'is_proxy': False,
    }) == 'shots_proxy'
    assert classify_xg_source({'xg_kind': 'real', 'has_xg': False}) == 'proxy'
    assert classify_xg_source({'xg_kind': 'real', 'source': 'unknown'}) == 'proxy'
    assert classify_xg_source({
        'xg_kind': 'real', 'source': 'understat', 'has_xg': True, 'is_proxy': False,
    }) == 'real'


def test_rolling_xg_rejects_invalid_rows_and_unknown_sources(monkeypatch):
    import v215_e2e as e2e

    conn = sqlite3.connect(':memory:')
    conn.execute('''
        CREATE TABLE team_xg(
            home_team TEXT, away_team TEXT, match_date TEXT, league TEXT,
            home_xg REAL, away_xg REAL, home_goals INTEGER, away_goals INTEGER,
            home_ppda REAL, away_ppda REAL, is_result INTEGER, source TEXT
        )
    ''')
    conn.executemany(
        'INSERT INTO team_xg VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
        [('A', f'B{i}', f'2025-01-0{i + 1}', '测试', 1.0, 1.0,
          1, 1, 0.0, 0.0, 1, 'unknown_source') for i in range(3)]
        + [('A', 'B4', '2025-01-04', '测试', -0.1, 1.0,
            0, 1, 0.0, 0.0, 1, 'unknown_source')]
        + [('A', 'B5', '2027-01-01', '测试', 99.0, 99.0,
            9, 9, 0.0, 0.0, 1, 'unknown_source')],
    )
    monkeypatch.setattr(e2e, '_get_adv_db', lambda: conn)
    monkeypatch.setattr(e2e, 'team_name_variants', lambda _name: [])
    monkeypatch.setattr(e2e, 'resolve_hist_team_name', lambda *_args: None)
    try:
        stats = e2e.fetch_xg_rolling_stats('A', '2026-01-01', '测试')
    finally:
        conn.close()

    assert stats['n_games'] == 3
    assert stats['avg_xg_for'] == stats['avg_xg_against'] == 1.0
    assert stats['avg_ppda'] == 0.0
    assert stats['xg_kind'] == 'proxy'
    assert stats['has_xg'] is False
    assert stats['is_proxy'] is True
    assert stats['cv_quality'] <= 0.30

    from presentation.consistency import _match_metrics

    metrics = _match_metrics('A', {
        'goals': {'xg_source': 'real', 'using_xg': True},
        'xg_data': {
            'home': {'xg_kind': 'real', 'is_proxy': False},
            'away': {'xg_kind': 'shots_proxy', 'is_proxy': True},
        },
    })
    assert metrics['xg_source'] == 'shots_proxy'
    assert metrics['using_xg'] is False


@pytest.mark.parametrize('source', ['fd_shot', 'ns_shot'])
def test_rolling_shot_xg_is_explicit_non_understat_proxy(monkeypatch, source):
    import v215_e2e as e2e

    conn = sqlite3.connect(':memory:')
    conn.execute('''
        CREATE TABLE team_xg(
            home_team TEXT, away_team TEXT, match_date TEXT, league TEXT,
            home_xg REAL, away_xg REAL, home_goals INTEGER, away_goals INTEGER,
            home_ppda REAL, away_ppda REAL, is_result INTEGER, source TEXT
        )
    ''')
    conn.executemany(
        'INSERT INTO team_xg VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
        [('A', f'B{i}', f'2025-01-0{i + 1}', '测试', 1.2, 0.8,
          1, 1, None, None, 1, source) for i in range(3)]
    )
    monkeypatch.setattr(e2e, '_get_adv_db', lambda: conn)
    monkeypatch.setattr(e2e, 'team_name_variants', lambda _name: [])
    monkeypatch.setattr(e2e, 'resolve_hist_team_name', lambda *_args: None)
    try:
        stats = e2e.fetch_xg_rolling_stats('A', '2026-01-01', '测试')
    finally:
        conn.close()

    assert stats['xg_kind'] == 'shots_proxy'
    assert stats['has_xg'] is False
    assert stats['is_proxy'] is True
    assert stats['shot_share'] == 1.0
    assert stats['cv_quality'] <= 0.30
    label = xg_source_label(stats['xg_kind'])
    assert 'proxy占位符' in label
    assert '非真实Understat' in label


def test_rolling_actual_goals_are_explicit_non_understat_proxy(monkeypatch):
    import v215_e2e as e2e

    conn = sqlite3.connect(':memory:')
    conn.execute('''
        CREATE TABLE team_xg(
            home_team TEXT, away_team TEXT, match_date TEXT, league TEXT,
            home_xg REAL, away_xg REAL, home_goals INTEGER, away_goals INTEGER,
            home_ppda REAL, away_ppda REAL, is_result INTEGER, source TEXT
        )
    ''')
    conn.execute('''
        CREATE TABLE historical_matches(
            league TEXT, match_date TEXT, home_team TEXT, away_team TEXT,
            home_score INTEGER, away_score INTEGER, is_result INTEGER
        )
    ''')
    conn.executemany(
        'INSERT INTO historical_matches VALUES(?,?,?,?,?,?,?)',
        [('测试', f'2025-01-0{i + 1}', 'A', f'B{i}', 2, 1, 1) for i in range(3)]
    )
    monkeypatch.setattr(e2e, '_get_adv_db', lambda: conn)
    monkeypatch.setattr(e2e, 'team_name_variants', lambda _name: [])
    monkeypatch.setattr(e2e, 'resolve_hist_team_name', lambda *_args: None)
    try:
        stats = e2e.fetch_xg_rolling_stats('A', '2026-01-01', '测试')
    finally:
        conn.close()

    assert stats['xg_kind'] == 'proxy'
    assert stats['has_xg'] is False
    assert stats['is_proxy'] is True
    assert stats['avg_xg_for'] == 2.0
    assert stats['avg_xg_against'] == 1.0
    assert stats['cv_quality'] <= 0.30
    label = xg_source_label(stats['xg_kind'])
    assert 'proxy占位符' in label
    assert '非真实Understat' in label


def test_prediction_pdf_separates_final_lambda_from_rolling_proxy(monkeypatch):
    import gen_pred_pdf as pdf

    match = pdf.extract_match({
        'meta': {'A': {'home': 'Home', 'away': 'Away'}},
        'results': {'A': {
            'goals': {
                'home_expected': 1.8, 'away_expected': 1.1, 'total_expected': 2.9,
                'home_xg': '1.6/1.0', 'away_xg': '1.2/1.4',
                'xg_source': 'shots_proxy',
            },
        }},
    }, 'A')
    captured = []
    paragraph = pdf.Paragraph

    def capture(text, style):
        captured.append(text)
        return paragraph(text, style)

    monkeypatch.setattr(pdf, 'Paragraph', capture)
    pdf.build_match_page(match, 1, 1)
    text = '\n'.join(captured)
    assert 'λ预期(校正后): 主 1.8 / 客 1.1 / 总 2.9 球' in text
    assert 'proxy占位符(射门代理，非真实Understat): 主 1.6/1.0 / 客 1.2/1.4' in text


def test_overview_pdf_summarizes_proxy_sources():
    import gen_pred_pdf as pdf

    labels = [
        xg_source_label('proxy'),
        xg_source_label('shots_proxy'),
        xg_source_label('shots_proxy'),
        xg_source_label(None),
    ]
    matches = [{
        'id': f'A{i}', 'time': '01:00', 'league': '英超',
        'home': 'Home', 'away': 'Away', 'sporttery_pools': {}, 'xg_label': label,
    } for i, label in enumerate(labels, 1)]
    story = pdf.build_overview_pages(matches, '2026-11-27')
    text = '\n'.join(item.getPlainText() for item in story if isinstance(item, pdf.Paragraph))

    assert 'proxy占位符(进球代理，非真实Understat) 1场' in text
    assert 'proxy占位符(射门代理，非真实Understat) 2场' in text
    assert 'xG缺失 1场' in text
    assert 'using_xg=True 0/4' in text


def test_name_map_reports_each_unmapped_reason():
    rows = [_mapping_row('2023-01-01', 'NoHome', 'NoAway')]
    db_rows = []
    for i in range(2):
        date = f'2024-01-{2 + i:02d}'
        rows.append(_mapping_row(date, 'Low', 'X'))
        db_rows.append((date, '中文X', f'低客{i}', 1, 0))
    for i in range(6):
        date = f'2024-01-{4 + i:02d}'
        rows.append(_mapping_row(date, 'Amb', 'Y'))
        db_rows.append((date, '中文Y' if i < 3 else '中文Y2', f'歧义客{i}', 1, 0))
    for i in range(3):
        date = f'2024-01-{10 + i:02d}'
        rows.extend([_mapping_row(date, 'Primary', 'Opp'),
                     _mapping_row(date, 'Alias', 'Opp')])
        db_rows.append((date, '中文主队', f'冲突客{i}', 1, 0))

    mapping, stats, _fix = build_name_map(rows, db_rows)

    reasons = {issue['team']: issue['reason'] for issue in stats['unmapped']}
    assert reasons['NoHome'] == reasons['NoAway'] == 'no_paired_history'
    assert reasons['Low'] == reasons['X'] == 'insufficient_votes'
    assert reasons['Amb'] == 'ambiguous'
    assert reasons['Alias'] == 'conflict'
    assert mapping['Primary'] == '中文主队'


@pytest.mark.parametrize('include_missing', [False, True])
def test_team_xg_dry_run_is_read_only(tmp_path, monkeypatch, include_missing):
    db = tmp_path / 'history.db'
    _team_xg_db(db)
    before = hashlib.sha256(db.read_bytes()).hexdigest()
    monkeypatch.setattr(build_team_xg, 'fetch_csv',
                        lambda *_args, **_kwargs: _team_xg_csv(include_missing))

    rc = build_team_xg.main([
        '--db', str(db), '--cache', str(tmp_path / 'cache'),
        '--seasons', '2425', '--codes', 'E0', '--dry-run',
    ])

    assert rc == (2 if include_missing else 0)
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before
    conn = sqlite3.connect(db)
    assert conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='team_xg'").fetchone() is None
    conn.close()
    assert not (tmp_path / 'history.db.bak').exists()


def test_team_xg_mapping_gate_blocks_all_writes(tmp_path, monkeypatch):
    db = tmp_path / 'history.db'
    _team_xg_db(db)
    before = hashlib.sha256(db.read_bytes()).hexdigest()
    monkeypatch.setattr(build_team_xg, 'fetch_csv',
                        lambda *_args, **_kwargs: _team_xg_csv(True))

    rc = build_team_xg.main([
        '--db', str(db), '--cache', str(tmp_path / 'cache'),
        '--seasons', '2425', '--codes', 'E0',
    ])

    assert rc == 2
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before
    conn = sqlite3.connect(db)
    assert conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='team_xg'").fetchone() is None
    conn.close()
    assert not (tmp_path / 'history.db.bak').exists()


def test_team_xg_explicit_mapping_override_writes_only_mapped_rows(tmp_path, monkeypatch):
    db = tmp_path / 'history.db'
    _team_xg_db(db)
    monkeypatch.setattr(build_team_xg, 'fetch_csv',
                        lambda *_args, **_kwargs: _team_xg_csv(True))

    rc = build_team_xg.main([
        '--db', str(db), '--cache', str(tmp_path / 'cache'),
        '--seasons', '2425', '--codes', 'E0', '--no-backup',
        '--allow-incomplete-mapping',
    ])

    assert rc == 0
    conn = sqlite3.connect(db)
    assert conn.execute('SELECT COUNT(*) FROM team_xg').fetchone()[0] == 3
    assert conn.execute(
        "SELECT COUNT(*) FROM team_xg WHERE home_team='Missing' OR away_team='Missing'"
    ).fetchone()[0] == 0
    conn.close()


@pytest.mark.parametrize('xg_returncode', [0, 2])
def test_historical_build_runs_team_xg_before_atomic_replace(
        tmp_path, monkeypatch, xg_returncode):
    out = tmp_path / 'history.tmp.db'
    final = tmp_path / 'history.db'
    events = []
    args = SimpleNamespace(
        start='2024-08-01', end='2024-08-04', slice_days=90, league_id=0,
        max_matches=0, out=str(out), final=str(final), extend=False,
        league_abbr='英超', workers=1, interval=0.0, batch=10, max_waf=10,
        with_team_xg=True,
    )
    verification = {
        'rows_historical_matches': 1, 'rows_odds_change_history': 0,
        'date_span': None, 'result_dist': {}, 'seq_continuity_bad': 0,
        'terminal_odds_check': {'checked': 0, 'agree': 0},
        'result_vs_score_conflict': 0,
    }
    monkeypatch.setattr(build_historical_odds, 'scan_detail', lambda *_args: ({}, 0))
    monkeypatch.setattr(build_historical_odds, 'verify', lambda _conn: verification)
    monkeypatch.setattr(build_historical_odds, 'build_team_xg_stage',
                        lambda _args, db: events.append(('xg', db)) or xg_returncode)
    monkeypatch.setattr(build_historical_odds, 'atomic_replace',
                        lambda src, dst: events.append(('replace', src, dst)))

    rc = build_historical_odds.run_collect(args, str(tmp_path / 'cache'), None,
                                          build_historical_odds.Stats())

    expected = [('xg', str(out))]
    if xg_returncode == 0:
        expected.append(('replace', str(out), str(final)))
    assert events == expected
    assert rc == (0 if xg_returncode == 0 else 2)


def test_team_xg_stage_uses_argv_without_shell(tmp_path, monkeypatch):
    args = SimpleNamespace(
        team_xg_cache=str(tmp_path / 'cache'), team_xg_seasons=['2425'],
        team_xg_codes=['E0'], team_xg_allow_incomplete=True,
    )
    captured = {}

    def fake_run(cmd, **kwargs):
        captured['cmd'] = cmd
        captured['kwargs'] = kwargs
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(build_historical_odds.subprocess, 'run', fake_run)

    assert build_historical_odds.build_team_xg_stage(args, str(tmp_path / 'history.db')) == 0
    cmd = captured['cmd']
    assert cmd[:2] == [
        build_historical_odds.sys.executable,
        build_historical_odds.os.path.join(
            build_historical_odds.ROOT, 'scripts', 'build_team_xg.py'),
    ]
    assert cmd[cmd.index('--db') + 1] == str(tmp_path / 'history.db')
    assert '--no-backup' in cmd
    assert '--allow-incomplete-mapping' in cmd
    assert captured['kwargs'] == {'cwd': build_historical_odds.ROOT, 'check': False}

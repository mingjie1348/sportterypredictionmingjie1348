"""严格 as-of 代理特征与影子 A/B 的离线回归测试。"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from argparse import Namespace
from collections import defaultdict

import pytest

from scripts import backtest_xg, xg_asof
from scripts.xg_asof import XgRow


def _row(date, home='A', away='B', *, source='fd_shot', league='英超',
         hg=1, ag=0, hs=10, away_shots=8, hst=4, away_sot=3):
    home_shot = 0.2 * hst + 0.05 * (hs - hst)
    away_shot = 0.2 * away_sot + 0.05 * (away_shots - away_sot)
    return XgRow(
        date, league, home, away, hg, ag,
        0.5 * home_shot + 0.5 * hg, 0.5 * away_shot + 0.5 * ag,
        home_shot, away_shot, source, hs, away_shots, hst, away_sot,
    )


def _prior_rows():
    return [
        _row('2024-01-01', 'A', 'B', hg=1, ag=1, hs=10, hst=4, away_shots=8, away_sot=3),
        _row('2024-01-02', 'C', 'D', hg=2, ag=0, hs=12, hst=2, away_shots=6, away_sot=1),
    ]


def _rebuilt_by_key(rows):
    rebuilt, diagnostics = xg_asof.reconstruct_asof(
        rows, min_fit_matches=2, min_scale_matches=1)
    return {row.key: row for row in rebuilt}, diagnostics


def _create_team_xg_db(path):
    conn = sqlite3.connect(path)
    conn.execute('''
        CREATE TABLE team_xg(
            match_date TEXT, league TEXT, home_team TEXT, away_team TEXT,
            home_goals INTEGER, away_goals INTEGER, home_xg REAL, away_xg REAL,
            home_xg_shot REAL, away_xg_shot REAL, source TEXT,
            home_shots INTEGER, away_shots INTEGER, home_sot INTEGER, away_sot INTEGER
        )
    ''')
    return conn


def test_positive_overperf_callback_matches_production_rounding_and_boundaries():
    assert backtest_xg.apply_overperf(1.0, 0.304) == 1.0
    assert backtest_xg.apply_overperf(1.0, 0.306) == pytest.approx(0.9845)
    assert backtest_xg.apply_overperf(1.0, 0.50) == pytest.approx(0.975)
    assert backtest_xg.apply_overperf(1.0, 0.506) == pytest.approx(0.9245)


def _overperf_rows():
    history = [
        _row('2024-01-01', 'A', 'C', hg=3, ag=0, hs=0, hst=0, away_shots=0, away_sot=0),
        _row('2024-01-02', 'B', 'D', hg=0, ag=1, hs=0, hst=0, away_shots=0, away_sot=0),
        _row('2024-01-03', 'E', 'F', hg=0, ag=0, hs=0, hst=0, away_shots=0, away_sot=0),
    ]
    targets = [
        _row('2024-02-01', 'A', 'B', hg=2, ag=1),
        _row('2024-02-02', 'A', 'B', hg=1, ag=1),
        _row('2024-03-01', 'A', 'B', hg=3, ag=0),
        _row('2024-03-02', 'E', 'F', hg=0, ag=0),
    ]
    return history + targets


def test_overperf_switch_changes_only_triggered_lambda_and_reports_stability():
    rows = _overperf_rows()
    timeline = backtest_xg.build_timeline(rows)
    kwargs = dict(league_base={'英超': 1.3}, home_adv_map={'英超': 1.15},
                  valid_from='2024-02-01', valid_to='2024-04-01', window=40,
                  min_pairs=2, min_effect=0.005, bootstrap=50)
    baseline = list(backtest_xg.iter_predictions(
        rows, timeline, kwargs['league_base'], kwargs['valid_from'], kwargs['valid_to'],
        kwargs['window'], 0, {}, positive_overperf=True, home_adv=kwargs['home_adv_map']))
    candidate = list(backtest_xg.iter_predictions(
        rows, timeline, kwargs['league_base'], kwargs['valid_from'], kwargs['valid_to'],
        kwargs['window'], 0, {}, positive_overperf=False, home_adv=kwargs['home_adv_map']))

    assert len(baseline) == len(candidate) == 4
    assert all(item[4]['triggered'] and item[4]['strong_triggered'] for item in baseline[:3])
    assert baseline[3][4]['triggered'] is False
    assert baseline[3][2] == candidate[3][2]
    assert baseline[0][2][0] < candidate[0][2][0]
    report = backtest_xg.overperf_ab(rows, timeline, **kwargs)
    assert report['n'] == 4 and report['affected_n'] == 3
    assert report['baseline'] == 'positive_overperformance_callback_on'
    assert report['candidate'] == 'positive_overperformance_callback_off'
    assert report['verdict_scope'] == 'affected_pairs'
    assert report['production_action'] == 'none_shadow_only'
    assert set(report['by_month']) == {'2024-02', '2024-03'}
    assert report['by_trigger']['strong']['n'] == 3
    assert report['by_trigger']['none']['delta_nll'] == 0.0
    assert report['metrics_all_pairs']['nll']['delta_ci95'][0] is not None


def test_paired_metric_handles_empty_and_zero_variance():
    empty = backtest_xg.paired_metric([], [], bootstrap=10, seed=42)
    assert empty['nll']['baseline'] is None
    assert empty['nll']['delta_ci95'] is None

    report = backtest_xg.paired_metric(
        [(1.0, 0.2, 0.3)] * 3, [(0.9, 0.2, 0.3)] * 3, bootstrap=10, seed=42)
    assert report['nll']['delta_candidate_minus_baseline'] == -0.1
    assert report['nll']['delta_ci95'] == [None, None]
    assert report['rps']['delta_candidate_minus_baseline'] == 0.0


def test_asof_features_exclude_same_day_and_future_outcomes():
    target = _row('2024-01-03', 'A', 'C', hg=7, ag=6, hs=30, hst=20, away_shots=25, away_sot=15)
    rows = _prior_rows() + [target]
    baseline, _ = _rebuilt_by_key(rows)

    same_day = _row('2024-01-03', 'D', 'E', hg=20, ag=19, hs=90, hst=80, away_shots=80, away_sot=70)
    future = _row('2024-01-04', 'A', 'E', hg=30, ag=29, hs=99, hst=98, away_shots=97, away_sot=96)
    expanded, _ = _rebuilt_by_key(rows + [same_day, future])

    assert expanded[target.key].home_xg_shot == baseline[target.key].home_xg_shot
    assert expanded[target.key].away_xg_shot == baseline[target.key].away_xg_shot
    changed_outcome = target._replace(home_goals=0, away_goals=0)
    changed, _ = _rebuilt_by_key(_prior_rows() + [changed_outcome])
    assert changed[target.key].home_xg_shot == baseline[target.key].home_xg_shot
    assert changed[target.key].away_xg_shot == baseline[target.key].away_xg_shot


def test_asof_features_are_deterministic_and_source_aware():
    ns_prior = _row('2024-01-02', 'E', 'F', source='ns_shot', league='欧冠',
                    hg=1, ag=1, hs=9, hst=4, away_shots=7, away_sot=2)
    ns_target = _row('2024-01-03', 'E', 'G', source='ns_shot', league='欧冠',
                     hg=2, ag=1, hs=11, hst=5, away_shots=6, away_sot=2)
    unknown = _row('2024-01-03', 'H', 'I', source='unknown')
    rows = _prior_rows() + [ns_prior, ns_target, unknown]

    first, diagnostics = _rebuilt_by_key(rows)
    second, _ = _rebuilt_by_key(iter(rows))
    assert first == second
    assert ns_target.key in first
    assert unknown.key not in first
    assert diagnostics['skipped_unknown_source'] == 1
    assert diagnostics['output_by_source'] == {'ns_shot': 1}


def test_asof_features_reject_invalid_raw_but_keep_zero_shot_side():
    assert xg_asof.valid_raw_row(_row('2024-01-01', hs=0, hst=0))
    invalid = _row('2024-01-01', hs=2, hst=3)
    assert not xg_asof.valid_raw_row(invalid)
    rows = _prior_rows() + [invalid, _row('2024-01-03', 'A', 'C', hs=0, hst=0)]
    rebuilt, diagnostics = _rebuilt_by_key(rows)
    assert diagnostics['skipped_invalid_raw'] == 1
    assert any(row.home_shots == 0 for row in rebuilt.values())


def test_parameter_selection_never_scores_confirmation_period(monkeypatch):
    row = _row('2024-01-01')
    calls = []

    class DummyConn:
        def close(self):
            pass

    def fake_evaluate(_rows, _timeline, _base, d0, d1, *_args):
        calls.append((d0, d1))
        return [1, 1.0, 0.2, 0.2], defaultdict(lambda: [1, 1.0, 0.2, 0.2])

    monkeypatch.setattr(backtest_xg, 'connect_ro', lambda _path: DummyConn())
    monkeypatch.setattr(backtest_xg, 'load_rows', lambda _conn: [row])
    monkeypatch.setattr(backtest_xg, 'evaluate', fake_evaluate)
    args = Namespace(
        db='unused', window=40, valid_from='2025-01-01', split='2025-02-01', valid_to='9999',
        strict_asof=False, min_fit_matches=200, min_scale_matches=30,
        min_pairs=200, min_effect=0.005, bootstrap=100,
    )
    report = backtest_xg.run_analysis(args)

    assert report['period']['selection_scope'] == 'train_only'
    assert calls
    assert all((d0, d1) in {
        ('2025-01-01', '2025-02-01'),
        ('2025-02-01', '9999'),
    } for d0, d1 in calls)


def test_strict_shadow_cli_is_read_only_and_json_only(tmp_path, capsys):
    db_path = tmp_path / 'historical_odds.db'
    conn = _create_team_xg_db(db_path)
    fixtures = [
        (('A', 'B'), ('C', 'D')),
        (('A', 'C'), ('B', 'D')),
        (('A', 'D'), ('B', 'C')),
        (('B', 'A'), ('D', 'C')),
        (('C', 'A'), ('D', 'B')),
        (('D', 'A'), ('C', 'B')),
    ]
    for index, matches in enumerate(fixtures):
        date = f'2024-01-{index + 1:02d}'
        for home, away in matches:
            goals = (index % 3, (index + 1) % 3)
            shots = (8 + index, 7 + index)
            sot = (3 + index % 3, 2 + index % 3)
            home_shot = 0.15 * sot[0] + 0.04 * (shots[0] - sot[0])
            away_shot = 0.15 * sot[1] + 0.04 * (shots[1] - sot[1])
            conn.execute(
                'INSERT INTO team_xg VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (date, '英超', home, away, goals[0], goals[1],
                 0.5 * home_shot + 0.5 * goals[0], 0.5 * away_shot + 0.5 * goals[1],
                 home_shot, away_shot, 'fd_shot', shots[0], shots[1], sot[0], sot[1]),
            )
    conn.commit()
    conn.close()
    before = hashlib.sha256(db_path.read_bytes()).hexdigest()

    rc = backtest_xg.main([
        '--db', str(db_path), '--strict-asof', '--json',
        '--valid-from', '2024-01-03', '--split', '2024-01-04', '--valid-to', '2024-01-07',
        '--min-fit-matches', '2', '--min-scale-matches', '1',
        '--min-pairs', '2', '--bootstrap', '20',
    ])
    captured = capsys.readouterr()
    report = json.loads(captured.out)

    assert rc == 0
    assert captured.err == ''
    assert report['read_only'] is True
    assert report['production_changed'] is False
    assert report['market_anchor_included'] is False
    assert report['feature_mode'] == 'strict_asof'
    assert report['asof_diagnostics']['same_day_excluded'] is True
    assert report['paired_ab']['n'] >= 2
    assert report['paired_ab']['production_action'] == 'none_shadow_only'
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == before

    rc = backtest_xg.main([
        '--db', str(db_path), '--strict-asof', '--overperf-ab', '--json',
        '--valid-from', '2024-01-03', '--split', '2024-01-04', '--valid-to', '2024-01-07',
        '--min-fit-matches', '2', '--min-scale-matches', '1',
        '--min-pairs', '2', '--bootstrap', '20',
    ])
    report = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert report['period']['selection_scope'] == 'fixed_no_tuning'
    assert report['overperf_ab']['n'] >= 2
    assert report['overperf_ab']['production_action'] == 'none_shadow_only'
    assert 'step2_halflife' not in report
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == before


def test_overperf_ab_requires_strict_asof():
    with pytest.raises(SystemExit) as exc:
        backtest_xg.main(['--overperf-ab'])
    assert exc.value.code == 2


def test_empty_shadow_report_prints_without_crashing(tmp_path, capsys):
    db_path = tmp_path / 'empty.db'
    conn = _create_team_xg_db(db_path)
    conn.close()

    assert backtest_xg.main(['--db', str(db_path), '--strict-asof']) == 0
    captured = capsys.readouterr()
    assert captured.err == ''
    assert '无共同有效配对' in captured.out
    assert '样本不足 n=0' in captured.out

    assert backtest_xg.main(['--db', str(db_path), '--strict-asof', '--overperf-ab']) == 0
    captured = capsys.readouterr()
    assert captured.err == ''
    assert '受影响样本不足 n=0' in captured.out
    assert '无可用配对' in captured.out

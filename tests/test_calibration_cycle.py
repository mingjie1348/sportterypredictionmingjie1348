"""校准参数契约与周期门控评估测试"""
from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta

from scripts import calibration_cycle as cc


def _write_json(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')


def _valid_payloads(now):
    """6 份生产校准文件的最小合法结构 (含 120 天前的静态历史标定)。"""
    old = (now - timedelta(days=120)).isoformat(timespec='seconds')
    recent = (now - timedelta(days=10)).isoformat(timespec='seconds')
    return {
        'model_calibration.json': {
            'generated_at': recent, 'version': 'Ultra 10.3',
            'overall': {}, 'probability_correction': {},
        },
        'model_upgrades_params.json': {
            'trained_at': old, 'dc_model': {},
        },
        'advanced_calibration.json': {
            'generated_at': old, 'total_matches': 4000, 'ht_ft_transition': {},
        },
        'odds_movement_calibration.json': {
            'generated_at': old, 'total_matches_analyzed': 3274,
            'overall': {}, 'calibration': {},
        },
        'odds_change_analysis_calibration.json': {
            'generated_at': old, 'total_had_sample': 3274, 'draw_change': {},
        },
        'sporttery_pools_calibration.json': {
            'generated_at': old, 'ttg': {}, 'hafu': {}, 'crs': {},
        },
    }


def _seed(tmp_path, now, cycle_status='insufficient_data', cycle_days=2):
    pred = tmp_path / 'predictions'
    for name, payload in _valid_payloads(now).items():
        _write_json(pred / name, payload)
    _write_json(pred / 'calibration_cycle.json', {
        'last_evaluated_at': (now - timedelta(days=cycle_days)).isoformat(timespec='seconds'),
        'last_status': cycle_status, 'last_exit_code': 0,
    })


def test_static_calibration_not_stale_by_calendar(tmp_path):
    now = datetime(2026, 12, 29, 18, 0, 0)
    _seed(tmp_path, now)

    report = cc.check_freshness(tmp_path, now=now)
    by_file = {item['file']: item for item in report['checks']}
    assert report['status'] == 'ok'
    assert report['problems'] == []
    assert by_file['advanced_calibration.json']['status'] == 'ok'
    assert by_file['advanced_calibration.json']['category'] == 'static'
    assert by_file['advanced_calibration.json']['days'] == 120
    assert by_file['model_calibration.json']['status'] == 'ok'
    assert by_file['model_calibration.json']['category'] == 'gated'
    assert by_file['model_upgrades_params.json']['days'] == 120
    assert report['cycle']['status'] == 'ok'
    assert 'insufficient_data' in report['cycle']['detail']


def test_check_freshness_reports_missing_and_corrupt(tmp_path):
    now = datetime(2026, 12, 29, 18, 0, 0)
    _seed(tmp_path, now)
    pred = tmp_path / 'predictions'
    (pred / 'sporttery_pools_calibration.json').unlink()
    (pred / 'odds_movement_calibration.json').write_text('{bad json', encoding='utf-8')
    _write_json(pred / 'advanced_calibration.json', {'generated_at': '2026-01-01'})

    report = cc.check_freshness(tmp_path, now=now)
    by_file = {item['file']: item for item in report['checks']}
    assert report['status'] == 'degraded'
    assert set(report['problems']) == {
        'sporttery_pools_calibration.json',
        'odds_movement_calibration.json',
        'advanced_calibration.json',
    }
    assert by_file['sporttery_pools_calibration.json']['status'] == 'missing'
    assert by_file['odds_movement_calibration.json']['status'] == 'corrupt'
    assert '关键键' in by_file['advanced_calibration.json']['detail']


def test_check_cycle_health_detects_stall_and_error(tmp_path):
    now = datetime(2026, 12, 29, 18, 0, 0)
    _seed(tmp_path, now, cycle_days=20)
    assert cc.check_cycle_health(tmp_path, now=now)['status'] == 'warn'

    _seed(tmp_path, now, cycle_status='error', cycle_days=1)
    assert cc.check_cycle_health(tmp_path, now=now)['status'] == 'warn'

    empty = tmp_path / 'empty'
    empty.mkdir()
    assert cc.check_cycle_health(empty, now=now)['status'] == 'warn'


def test_due_for_evaluation_uses_cycle_state_first(tmp_path):
    now = datetime(2026, 12, 29, 18, 0, 0)
    assert cc.due_for_evaluation(tmp_path, now=now) == (True, None)

    _write_json(tmp_path / 'predictions' / 'model_calibration.validation.json',
                {'generated_at': (now - timedelta(days=20)).isoformat(timespec='seconds')})
    assert cc.due_for_evaluation(tmp_path, now=now, interval_days=7) == (True, 20)

    _write_json(tmp_path / 'predictions' / 'calibration_cycle.json',
                {'last_evaluated_at': (now - timedelta(days=3)).isoformat(timespec='seconds')})
    assert cc.due_for_evaluation(tmp_path, now=now, interval_days=7) == (False, 3)


def test_run_cycle_skips_without_invoking_recalibrate(tmp_path, monkeypatch):
    now = datetime(2026, 12, 29, 18, 0, 0)
    _write_json(tmp_path / 'predictions' / 'calibration_cycle.json',
                {'last_evaluated_at': (now - timedelta(days=2)).isoformat(timespec='seconds')})

    def boom(*_args, **_kwargs):
        raise AssertionError('非到期日不应执行重标定')

    monkeypatch.setattr(subprocess, 'run', boom)
    result = cc.run_cycle(tmp_path, now=now, interval_days=7)
    assert result['status'] == 'skipped'
    assert result['production_changed'] is False


def test_run_cycle_due_executes_gated_recalibration(tmp_path, monkeypatch):
    now = datetime(2026, 12, 29, 18, 0, 0)
    (tmp_path / 'recalibrate_model.py').write_text('pass\n', encoding='utf-8')
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        _write_json(tmp_path / 'predictions' / 'model_calibration.validation.json',
                    {'generated_at': now.isoformat(timespec='seconds'),
                     'status': 'insufficient_data', 'production_changed': False})
        return subprocess.CompletedProcess(cmd, 0, '[重标定] 样本不足, 保留生产参数\n', '')

    monkeypatch.setattr(subprocess, 'run', fake_run)
    result = cc.run_cycle(tmp_path, now=now, interval_days=7)
    assert result['status'] == 'insufficient_data'
    assert result['production_changed'] is False
    assert calls and calls[0][0][1].endswith('recalibrate_model.py')
    state = json.loads((tmp_path / 'predictions' / 'calibration_cycle.json').read_text(encoding='utf-8'))
    assert state['last_status'] == 'insufficient_data'
    assert state['last_evaluated_at'] is not None
    assert len(state['history']) == 1


def test_run_cycle_failure_does_not_advance_evaluation_clock(tmp_path, monkeypatch):
    now = datetime(2026, 12, 29, 18, 0, 0)
    (tmp_path / 'recalibrate_model.py').write_text('pass\n', encoding='utf-8')

    def fail_run(cmd, **_kwargs):
        return subprocess.CompletedProcess(cmd, 1, '', 'boom')

    monkeypatch.setattr(subprocess, 'run', fail_run)
    result = cc.run_cycle(tmp_path, now=now, interval_days=7)
    assert result['status'] == 'error'
    assert result['exit_code'] == 1
    state = json.loads((tmp_path / 'predictions' / 'calibration_cycle.json').read_text(encoding='utf-8'))
    assert state['last_evaluated_at'] is None
    assert state['last_attempt_at'] is not None


def test_main_check_json_is_read_only(tmp_path, capsys):
    assert cc.main(['--workspace', str(tmp_path), '--check', '--json']) == 0
    report = json.loads(capsys.readouterr().out)
    assert report['schema'] == cc.SCHEMA
    assert not (tmp_path / 'predictions' / 'calibration_cycle.json').exists()


def test_commands_expose_calibration_cycle_action():
    from scripts import commands as actions

    cmd, title = actions.build_command('calibration_cycle', {})
    assert cmd[1:] == [str(actions.ROOT / 'scripts' / 'calibration_cycle.py'), '--run']
    assert '门控' in title

"""预测 CLI 的失败退出码与批次状态契约。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import v215_e2e as e2e
from conftest import make_runtime, make_sp
from engine.predict import predict_match as engine_predict_match

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _reset_cli_state(monkeypatch):
    monkeypatch.setattr(sys, 'argv', ['v215_e2e.py'])
    monkeypatch.setattr(e2e, 'PRED_MODE', 'predict')
    monkeypatch.setattr(e2e, 'TARGET_DATE', None)
    monkeypatch.setattr(e2e, 'TARGET_WEEKDAY', None)
    monkeypatch.setattr(e2e, 'TARGET_NUM_DATE', None)
    monkeypatch.setattr(e2e, 'MATCH_NUMBERS', ['001'])


@pytest.mark.parametrize('args', [
    ['not-a-match'],
    ['260132'],
    ['260801周六003-001'],
    ['260801周六,'],
])
def test_invalid_match_input_does_not_fall_back(args, monkeypatch):
    monkeypatch.setattr(sys, 'argv', ['v215_e2e.py', *args])
    assert e2e.apply_cli_match_input() is False
    assert e2e.MATCH_NUMBERS == ['001']


@pytest.mark.parametrize('args', [
    ['260801'],
    ['260801周六001-003'],
    ['260801 001,002'],
    ['260801001,260801002'],
])
def test_valid_match_input_is_accepted(args, monkeypatch):
    monkeypatch.setattr(sys, 'argv', ['v215_e2e.py', *args])
    assert e2e.apply_cli_match_input() is True
    assert e2e.TARGET_NUM_DATE == '260801'


@pytest.mark.parametrize('args', [
    ['--mode'],
    ['--mode', 'invalid'],
    ['--mode=invalid'],
])
def test_invalid_mode_is_rejected(args, monkeypatch):
    monkeypatch.setattr(sys, 'argv', ['v215_e2e.py', *args])
    assert e2e.apply_cli_mode() is False


def test_empty_update_returns_failure_without_creating_batch(tmp_path, monkeypatch):
    monkeypatch.setenv('SPORTTERY_WORKSPACE', str(tmp_path))
    monkeypatch.setattr(sys, 'argv', ['v215_e2e.py', '260801', '--mode', 'update'])
    monkeypatch.setattr(e2e, 'inject_memory_context', lambda: None)
    monkeypatch.setattr(e2e, 'fetch_sporttery_matches', lambda *args: {})

    assert e2e.main() == 1
    assert not (tmp_path / 'predictions').exists()


def test_memory_abort_returns_failure_before_fetch(monkeypatch):
    monkeypatch.setattr(e2e, 'inject_memory_context', lambda: 'ABORT')
    monkeypatch.setattr(
        e2e, 'fetch_sporttery_matches',
        lambda *args: pytest.fail('memory abort must stop before network fetch'))

    assert e2e.main() == 1


def _matches(count=2):
    matches = {}
    for index in range(1, count + 1):
        data = make_sp()
        data['home'] = f'主队{index}'
        data['away'] = f'客队{index}'
        data['match_num'] = f'{index:03d}'
        matches[f'周六{index:03d}'] = data
    return matches


def _offline_predict(key, data):
    return engine_predict_match(key, data, runtime=make_runtime())


def _patch_pipeline(monkeypatch, tmp_path, matches, predict, mode='predict'):
    from data import hhad_log, pred_log, snapshot_archive
    import gen_bet_guide_html
    import gen_pred_pdf
    import version_archive

    monkeypatch.setenv('SPORTTERY_WORKSPACE', str(tmp_path))
    monkeypatch.setenv('SKIP_QIUMIWU', '1')
    monkeypatch.delenv('FOOTBALL_DATA_TOKEN', raising=False)
    monkeypatch.delenv('FOOTBALL_DATA_API_KEY', raising=False)
    monkeypatch.setattr(sys, 'argv', ['v215_e2e.py', '260801 001,002', '--mode', mode])
    monkeypatch.setattr(e2e, 'PRED_MODE', mode)
    monkeypatch.setattr(e2e, 'inject_memory_context', lambda: None)
    monkeypatch.setattr(e2e, 'fetch_sporttery_matches', lambda *args: matches)
    monkeypatch.setattr(e2e, 'enrich_sporttery_extra', lambda matches: None)
    nowscore = {key: dict(data, data_source='nowscore') for key, data in matches.items()}
    monkeypatch.setattr(e2e, 'fetch_nowscore_for_matches', lambda matches: (nowscore, []))
    monkeypatch.setattr(e2e, 'fetch_500_stats', lambda: {
        'requests': 0, 'throttled_429': 0, 'retries': 0,
    })
    monkeypatch.setattr(e2e, '_check_data_source_policy', lambda data: [])
    monkeypatch.setattr(e2e, 'clear_leg_cache', lambda: None)
    monkeypatch.setattr(e2e, 'predict_match', predict)
    monkeypatch.setattr(e2e, 'AUTO_SWOT', False)
    monkeypatch.setattr(hhad_log, 'log_pred_snapshots', lambda *args, **kwargs: 0)
    monkeypatch.setattr(pred_log, 'log_pred_snapshots', lambda *args, **kwargs: 0)
    monkeypatch.setattr(snapshot_archive, 'archive_pred_data', lambda *args, **kwargs: {
        'reused': True, 'run_id': 'test-run',
    })
    monkeypatch.setattr(version_archive, 'archive_before_save', lambda *args, **kwargs: None)
    monkeypatch.setattr(gen_pred_pdf, 'generate_pdf', lambda *args, **kwargs: None)
    monkeypatch.setattr(gen_bet_guide_html, 'generate', lambda *args, **kwargs: None)


def _prediction_path(tmp_path):
    return tmp_path / 'predictions' / 'pred_20261121_周六.json'


def test_partial_prediction_failure_saves_status_and_returns_failure(tmp_path, monkeypatch):
    def predict(key, data):
        if key == '周六002':
            raise RuntimeError('synthetic prediction failure')
        return _offline_predict(key, data)

    _patch_pipeline(monkeypatch, tmp_path, _matches(), predict)

    assert e2e.main() == 1
    payload = json.loads(_prediction_path(tmp_path).read_text(encoding='utf-8'))
    assert set(payload['results']) == {'周六001'}
    status = payload['batch_status']
    assert status['fetched'] == 2
    assert status['predicted'] == 1
    assert status['prediction_failed'] == ['周六002']
    assert status['prediction_errors'] == {'周六002': 'synthetic prediction failure'}
    assert status['complete'] is False


def test_missing_prediction_result_is_recorded_as_failure(tmp_path, monkeypatch):
    def predict(key, data):
        if key == '周六002':
            return None
        return _offline_predict(key, data)

    _patch_pipeline(monkeypatch, tmp_path, _matches(), predict)

    assert e2e.main() == 1
    payload = json.loads(_prediction_path(tmp_path).read_text(encoding='utf-8'))
    assert set(payload['results']) == {'周六001'}
    status = payload['batch_status']
    assert status['predicted'] == 1
    assert status['prediction_failed'] == ['周六002']
    assert status['prediction_errors'] == {'周六002': '预测函数未返回结果'}
    assert status['complete'] is False


def test_update_failure_keeps_previous_result_but_returns_failure(tmp_path, monkeypatch):
    matches = _matches()
    previous = _offline_predict('周六002', matches['周六002'])
    path = _prediction_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({
        'saved_at': '2026-11-20 00:00:00',
        'mode': 'predict',
        'update_count': 0,
        'meta': {'周六002': {'home': '主队2', 'away': '客队2'}},
        'results': {'周六002': previous},
        'cache': {},
        'history': [],
    }, ensure_ascii=False), encoding='utf-8')

    def predict(key, data):
        if key == '周六002':
            raise RuntimeError('synthetic update failure')
        return _offline_predict(key, data)

    _patch_pipeline(monkeypatch, tmp_path, matches, predict, mode='update')

    assert e2e.main() == 1
    payload = json.loads(path.read_text(encoding='utf-8'))
    assert set(payload['results']) == {'周六001', '周六002'}
    assert payload['results']['周六002'] == previous
    assert payload['batch_status']['prediction_failed'] == ['周六002']
    assert payload['batch_status']['complete'] is False


def test_missing_requested_match_marks_batch_incomplete(tmp_path, monkeypatch):
    _patch_pipeline(monkeypatch, tmp_path, _matches(1), _offline_predict)

    assert e2e.main() == 1
    payload = json.loads(_prediction_path(tmp_path).read_text(encoding='utf-8'))
    assert set(payload['results']) == {'周六001'}
    assert payload['batch_status']['missing'] == ['002']
    assert payload['batch_status']['complete'] is False


def test_all_prediction_failures_preserve_existing_file(tmp_path, monkeypatch):
    path = _prediction_path(tmp_path)
    path.parent.mkdir(parents=True)
    original = '{"results": {"existing": true}}\n'
    path.write_text(original, encoding='utf-8')

    def fail(key, data):
        raise RuntimeError(f'cannot predict {key}')

    _patch_pipeline(monkeypatch, tmp_path, _matches(), fail)

    assert e2e.main() == 1
    assert path.read_text(encoding='utf-8') == original


def test_complete_batch_returns_success(tmp_path, monkeypatch):
    _patch_pipeline(monkeypatch, tmp_path, _matches(), _offline_predict)

    assert e2e.main() == 0
    payload = json.loads(_prediction_path(tmp_path).read_text(encoding='utf-8'))
    assert len(payload['results']) == 2
    assert payload['batch_status']['complete'] is True


@pytest.mark.parametrize('args', [
    ['not-a-match'],
    ['--mode', 'invalid'],
])
def test_predict_wrapper_propagates_failure_exit_code(args):
    env = os.environ.copy()
    env['PYTHONIOENCODING'] = 'utf-8'
    result = subprocess.run(
        [sys.executable, str(ROOT / 'predict.py'), *args],
        cwd=ROOT, env=env, capture_output=True, text=True,
        encoding='utf-8', timeout=30)
    assert result.returncode == 1

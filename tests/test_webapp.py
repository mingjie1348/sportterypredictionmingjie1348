"""Web 控制台测试: 参数校验 / 路径边界 / 后台任务 / HTTP 冒烟"""
from __future__ import annotations

import contextlib
import http.client
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from webapp import actions, jobs as jobs_mod, server, store

ROOT = Path(__file__).resolve().parents[1]


# ---------------- 参数白名单 ----------------

def test_predict_command_is_argv_list():
    cmd, title = actions.build_command('predict', {'input': '261121周六001-020'})
    assert cmd[1:] == [str(ROOT / 'predict.py'), '261121周六001-020']
    assert '261121周六001-020' in title


@pytest.mark.parametrize('payload', [
    '260101; rm -rf /',
    '$(whoami)',
    '260101 | cat',
    '`id`',
])
def test_input_rejects_shell_metacharacters(payload):
    with pytest.raises(actions.ValidationError):
        actions.build_command('predict', {'input': payload})


def test_mode_is_whitelisted():
    with pytest.raises(actions.ValidationError):
        actions.build_command('predict', {'input': '260101', 'mode': '--evil'})
    cmd, _ = actions.build_command('predict', {'input': '260101', 'mode': 'update'})
    assert cmd[-2:] == ['--mode', 'update']


def test_simulate_action_defaults_to_100_per_bet():
    cmd, title = actions.build_command('simulate', {})
    assert cmd[1:] == [str(ROOT / 'v215_simulate.py'), '--stake', '100']
    assert '每注100元' in title
    custom, _ = actions.build_command('simulate', {'input': '周六', 'stake': '50'})
    assert custom[-3:] == ['周六', '--stake', '50']
    with pytest.raises(actions.ValidationError, match='2 元整数倍'):
        actions.build_command('simulate', {'stake': '3'})


def test_guide_rejects_path_traversal():
    with pytest.raises(actions.ValidationError):
        actions.build_command('guide', {'file': '../../config/settings.py'})
    with pytest.raises(actions.ValidationError):
        actions.build_command('guide', {'file': 'pred_missing_fixture.json'})


def test_teamnames_validation():
    with pytest.raises(actions.ValidationError):
        actions.build_command('teamnames', {'canon': '曼城', 'alias': '-删库'})
    with pytest.raises(actions.ValidationError):
        actions.build_command('teamnames', {'canon': '曼城', 'alias': '曼城', 'source': 'x y'})
    cmd, _ = actions.build_command(
        'teamnames', {'canon': '曼城', 'alias': 'Manchester City', 'source': 'leisu'})
    assert cmd[1:] == [str(ROOT / 'team_names.py'), 'add', '曼城', 'Manchester City', 'leisu']


def test_destructive_actions_require_confirm():
    with pytest.raises(actions.ValidationError):
        actions.build_command('recalibrate', {})
    with pytest.raises(actions.ValidationError):
        actions.build_command('retrain', {'confirm': False})
    cmd, _ = actions.build_command('recalibrate', {'confirm': True})
    assert cmd[1] == str(ROOT / 'recalibrate_model.py')


def test_public_actions_hide_builders():
    for item in actions.public_actions():
        assert 'builder' not in item
        assert item['id'] in actions.ACTIONS


def test_recheck_action_builds_script_command():
    cmd, title = actions.build_command('recheck', {})
    assert cmd[1] == str(ROOT / 'scripts' / 'recheck.py')
    assert '定期复查' in title


def test_storage_doctor_action_builds_read_only_check():
    cmd, title = actions.build_command('storage_doctor', {})
    assert cmd[1:] == [str(ROOT / 'scripts' / 'storage_doctor.py'), '--write']
    assert '只读数据库' in title


def test_storage_migrate_plan_action_is_read_only():
    cmd, title = actions.build_command('storage_migrate_plan', {})
    assert cmd[1:] == [
        str(ROOT / 'scripts' / 'storage_migrate.py'),
        '--workspace', str(actions.WORKSPACE), '--write',
    ]
    assert '只读数据库' in title
    assert '--apply' not in cmd


def test_storage_migrate_apply_requires_confirmation_and_backup_command():
    with pytest.raises(actions.ValidationError, match='数据库结构'):
        actions.build_command('storage_migrate_apply', {})
    cmd, title = actions.build_command('storage_migrate_apply', {'confirm': True})
    assert cmd[1:] == [
        str(ROOT / 'scripts' / 'storage_migrate.py'),
        '--workspace', str(actions.WORKSPACE), '--apply', '--yes', '--write',
    ]
    assert '自动备份' in title
    spec = next(item for item in actions.public_actions()
                if item['id'] == 'storage_migrate_apply')
    assert '自动备份' in spec['confirm_message']


def test_v2_backtest_action_builds_script_command():
    cmd, title = actions.build_command('v2_backtest', {})
    assert cmd[1:] == [str(ROOT / 'scripts' / 'v2_backtest.py'), '--write']
    assert 'V2' in title


def test_v2_train_artifacts_action_builds_script_command():
    cmd, title = actions.build_command('v2_train_artifacts', {})
    assert cmd[1:] == [str(ROOT / 'scripts' / 'v2_train_artifacts.py')]
    assert '不切生产' in title


def test_v2_output_kind_lists_html_report(tmp_path, monkeypatch):
    folder = tmp_path / 'v2'
    folder.mkdir()
    (folder / 'backtest_report.html').write_text('ok', encoding='utf-8')
    monkeypatch.setattr(store, 'ROOT', tmp_path)
    monkeypatch.setattr(store, 'OUT_DIR', tmp_path)
    items = store.list_outputs('v2')
    assert items[0]['name'] == 'backtest_report.html'
    assert items[0]['viewable'] is True


# ---------------- 文件边界 ----------------

@pytest.mark.parametrize('rel', [
    '../config/settings.py',
    'predictions/../config/settings.py',
    'outputs/../../etc/passwd',
])
def test_resolve_artifact_blocks_traversal(rel):
    with pytest.raises(PermissionError):
        store.resolve_artifact(rel)


def test_resolve_artifact_blocks_db_and_unknown_ext():
    with pytest.raises(PermissionError):
        store.resolve_artifact('predictions/regression.db')
    with pytest.raises(PermissionError):
        store.resolve_artifact('predictions/nope.bin')


def test_prediction_text_rejects_bad_name():
    with pytest.raises(PermissionError):
        store.prediction_text('../pred_x.json')
    with pytest.raises(PermissionError):
        store.prediction_text('x.json')


# ---------------- 后台任务 ----------------

def _wait_until(fn, timeout=20, interval=0.05):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = fn()
        if value:
            return value
        time.sleep(interval)
    raise AssertionError('等待超时')


def _patch_simple_script(monkeypatch, code):
    monkeypatch.setattr(
        actions, 'build_command',
        lambda action, params: ([sys.executable, '-c', code], f'测试任务 {action}'))


def test_job_runs_and_log_reads_utf8(tmp_path, monkeypatch):
    _patch_simple_script(monkeypatch, "print('完成 中文输出')")
    mgr = jobs_mod.JobManager(tmp_path)
    job = mgr.start('demo', {})
    done = _wait_until(lambda: mgr.get(job['id'])['status'] != 'running' and mgr.get(job['id']))
    assert done['status'] == 'done'
    assert done['exit_code'] == 0

    log = mgr.log(job['id'], 0)
    assert '完成 中文输出' in log['text']
    assert log['eof'] is True
    tail = mgr.log(job['id'], log['offset'])
    assert tail['text'] == ''
    assert not list((tmp_path / 'outputs' / 'web_jobs').glob('*.guard'))


def test_job_limit_and_stop(tmp_path, monkeypatch):
    _patch_simple_script(monkeypatch, 'import time; time.sleep(30)')
    monkeypatch.setattr(jobs_mod, 'MAX_RUNNING', 1)
    mgr = jobs_mod.JobManager(tmp_path)
    first = mgr.start('slow', {})
    try:
        with pytest.raises(jobs_mod.JobLimitError):
            mgr.start('second', {})
        mgr.stop(first['id'])
        stopped = _wait_until(
            lambda: mgr.get(first['id'])['status'] == 'stopped' and mgr.get(first['id']))
        assert stopped['status'] == 'stopped'
        assert stopped['stop_requested'] is True
    finally:
        current = mgr.get(first['id'])
        if current['status'] == 'running':
            with contextlib.suppress(Exception):
                mgr.stop(first['id'])
        mgr.close()


def test_second_web_instance_cannot_interrupt_running_job(tmp_path, monkeypatch):
    ready = tmp_path / 'job_ready'
    release = tmp_path / 'job_release'
    survived = tmp_path / 'job_survived'
    child_code = (
        "import time; from pathlib import Path; "
        f"Path({str(ready)!r}).write_text('ready'); "
        f"deadline=time.time()+15\n"
        f"while not Path({str(release)!r}).exists() and time.time()<deadline: time.sleep(0.05)\n"
        f"Path({str(survived)!r}).write_text('done')"
    )
    _patch_simple_script(monkeypatch, child_code)
    mgr = jobs_mod.JobManager(tmp_path)
    job = mgr.start('demo', {})
    try:
        _wait_until(ready.exists)
        guard = tmp_path / 'outputs' / 'web_jobs' / f"{job['id']}.guard"
        assert guard.exists()
        code = (
            "from webapp.jobs import JobManager; "
            f"JobManager({str(tmp_path)!r})"
        )
        env = os.environ.copy()
        env['PYTHONIOENCODING'] = 'utf-8'
        result = subprocess.run(
            [sys.executable, '-c', code], cwd=ROOT, env=env,
            capture_output=True, text=True, encoding='utf-8', timeout=15)
        assert result.returncode != 0
        assert '已有 Web 控制台实例运行' in result.stderr
        assert guard.exists()
        release.write_text('go', encoding='utf-8')
        done = _wait_until(
            lambda: mgr.get(job['id'])['status'] != 'running' and mgr.get(job['id']))
        assert done['status'] == 'done'
        assert survived.read_text(encoding='utf-8') == 'done'
    finally:
        release.touch()
        if mgr.get(job['id'])['status'] == 'running':
            with contextlib.suppress(Exception):
                mgr.stop(job['id'])
        mgr.close()


def test_manager_lock_is_released_after_close(tmp_path):
    first = jobs_mod.JobManager(tmp_path)
    first.close()
    second = jobs_mod.JobManager(tmp_path)
    second.close()


def test_job_watchdog_kills_task_when_web_process_crashes(tmp_path):
    ready = tmp_path / 'crash_ready'
    survived = tmp_path / 'crash_survived'
    child_code = (
        "import time; from pathlib import Path; "
        f"Path({str(ready)!r}).write_text('ready'); time.sleep(3); "
        f"Path({str(survived)!r}).write_text('alive')"
    )
    parent_code = (
        "import os; from webapp import actions; from webapp.jobs import JobManager; "
        f"actions.build_command=lambda *args: ([__import__('sys').executable, '-c', {child_code!r}], 'crash'); "
        f"mgr=JobManager({str(tmp_path)!r}); job=mgr.start('demo', {{}}); "
        "print(job['id'], flush=True); os._exit(0)"
    )
    result = subprocess.run(
        [sys.executable, '-c', parent_code], cwd=ROOT,
        capture_output=True, text=True, encoding='utf-8', timeout=15, check=True)
    job_id = result.stdout.strip().splitlines()[-1]
    _wait_until(ready.exists)
    time.sleep(3.5)
    assert not survived.exists()

    mgr = jobs_mod.JobManager(tmp_path)
    assert mgr.get(job_id)['status'] == 'interrupted'
    assert not list((tmp_path / 'outputs' / 'web_jobs').glob('*.guard'))


def test_job_stop_kills_descendant_processes(tmp_path, monkeypatch):
    ready = tmp_path / 'child_ready'
    survived = tmp_path / 'child_survived'
    child_code = (
        "import time; from pathlib import Path; "
        f"Path({str(ready)!r}).write_text('ready'); time.sleep(1); "
        f"Path({str(survived)!r}).write_text('alive')"
    )
    parent_code = (
        "import subprocess, sys, time; "
        f"subprocess.Popen([sys.executable, '-c', {child_code!r}]); time.sleep(30)"
    )
    _patch_simple_script(monkeypatch, parent_code)
    mgr = jobs_mod.JobManager(tmp_path)
    job = mgr.start('tree', {})
    try:
        _wait_until(ready.exists)
        mgr.stop(job['id'])
        _wait_until(lambda: mgr.get(job['id'])['status'] == 'stopped')
        time.sleep(1.2)
        assert not survived.exists()
    finally:
        if mgr.get(job['id'])['status'] == 'running':
            with contextlib.suppress(Exception):
                mgr.stop(job['id'])


def test_web_workspace_follows_environment(tmp_path):
    env = os.environ.copy()
    env['SPORTTERY_WORKSPACE'] = str(tmp_path)
    env['PYTHONIOENCODING'] = 'utf-8'
    code = (
        "from webapp import actions, store; "
        "print(store.ROOT); print(actions.PRED_DIR); print(store.STATIC_DIR); "
        "print(store.engine_version()); print(store._engine_stamp()[0] > 0)"
    )
    result = subprocess.run(
        [sys.executable, '-c', code], cwd=ROOT, env=env,
        capture_output=True, text=True, encoding='utf-8', check=True)
    lines = result.stdout.splitlines()
    assert lines[0] == str(tmp_path.resolve())
    assert lines[1] == str((tmp_path / 'predictions').resolve())
    assert lines[2] == str((ROOT / 'webapp' / 'static').resolve())
    assert lines[3]
    assert lines[4] == 'True'


def test_v2_scripts_follow_workspace_environment(tmp_path):
    env = os.environ.copy()
    env['SPORTTERY_WORKSPACE'] = str(tmp_path)
    env['PYTHONIOENCODING'] = 'utf-8'
    code = (
        "from scripts import v2_backtest as b, v2_train_artifacts as t, "
        "v2_realtime_shadow as r; "
        "print(b.DB_PATH); print(b.OUT_PATH); print(b.HTML_PATH); "
        "print(t.DB_PATH); print(t.BACKTEST_PATH); print(t.OUT_DIR); "
        "print(r.ARTIFACT_PATH); print(r.DB_PATH); print(r.OUT_PATH)"
    )
    result = subprocess.run(
        [sys.executable, '-c', code], cwd=ROOT, env=env,
        capture_output=True, text=True, encoding='utf-8', check=True)
    expected = [
        tmp_path / 'predictions' / 'historical_odds.db',
        tmp_path / 'predictions' / 'v2_backtest.json',
        tmp_path / 'outputs' / 'v2' / 'backtest_report.html',
        tmp_path / 'predictions' / 'historical_odds.db',
        tmp_path / 'predictions' / 'v2_backtest.json',
        tmp_path / 'predictions' / 'v2',
        tmp_path / 'predictions' / 'v2' / 'runtime.json',
        tmp_path / 'predictions' / 'historical_odds.db',
        tmp_path / 'predictions' / 'v2' / 'realtime_shadow.json',
    ]
    assert [Path(value) for value in result.stdout.splitlines()] == expected


def test_job_reload_marks_interrupted(tmp_path):
    job_dir = tmp_path / 'outputs' / 'web_jobs'
    job_dir.mkdir(parents=True)
    meta = {
        'id': 'stale_job', 'action': 'x', 'title': '旧任务', 'argv': [],
        'status': 'running', 'created_at': '2026-01-01 00:00:00',
        'started_at': '2026-01-01 00:00:00', 'finished_at': None,
        'exit_code': None, 'pid': 999999, 'stop_requested': False,
    }
    (job_dir / 'stale_job.json').write_text(json.dumps(meta), encoding='utf-8')
    (job_dir / 'stale_job.log').write_text('partial', encoding='utf-8')
    (job_dir / 'stale_job.guard').write_bytes(b'\0')
    (job_dir / 'orphan.guard').write_bytes(b'\0')

    mgr = jobs_mod.JobManager(tmp_path)
    job = mgr.get('stale_job')
    assert job['status'] == 'interrupted'
    assert '未正常结束' in job['note']
    assert not list(job_dir.glob('*.guard'))


def test_tail_log_does_not_split_utf8(tmp_path):
    job_dir = tmp_path / 'outputs' / 'web_jobs'
    job_dir.mkdir(parents=True)
    meta = {
        'id': 'tail_job', 'action': 'x', 'title': '尾巴', 'argv': [],
        'status': 'done', 'created_at': '2026-01-01 00:00:00',
        'started_at': '2026-01-01 00:00:00', 'finished_at': '2026-01-01 00:00:01',
        'exit_code': 0, 'pid': None, 'stop_requested': False,
    }
    (job_dir / 'tail_job.json').write_text(json.dumps(meta), encoding='utf-8')
    (job_dir / 'tail_job.log').write_bytes('中'.encode('utf-8') * 100_000)

    mgr = jobs_mod.JobManager(tmp_path)
    result = mgr.log('tail_job', 0)
    assert '\ufffd' not in result['text']
    assert result['text'].startswith('中')
    assert result['eof'] is True


# ---------------- HTTP 冒烟 ----------------

@contextlib.contextmanager
def running_server(root, token='', allowed_hosts=None, allow_any_host=False):
    app = server.App(root, token, allowed_hosts, allow_any_host)
    httpd = ThreadingHTTPServer(('127.0.0.1', 0), server._handler_factory(app))
    httpd.daemon_threads = True
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f'http://127.0.0.1:{httpd.server_address[1]}'
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(5)


def _request(url, method='GET', body=None, headers=None):
    data = None
    req_headers = dict(headers or {})
    if body is not None:
        data = json.dumps(body).encode('utf-8')
        req_headers.setdefault('Content-Type', 'application/json')
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as response:
            return response.status, response.read(), dict(response.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), dict(exc.headers)


def test_server_serves_page_and_api(tmp_path):
    with running_server(tmp_path) as base:
        status, body, headers = _request(base + '/')
        assert status == 200
        assert '竞彩预测系统' in body.decode('utf-8')
        assert headers.get('X-Frame-Options') == 'DENY'

        status, body, _ = _request(base + '/api/health')
        assert status == 200
        assert json.loads(body)['ok'] is True
        assert json.loads(body)['status'] == 'live'

        status, body, _ = _request(base + '/static/app.js')
        assert status == 200
        assert b'loadOverview' in body

        status, body, _ = _request(base + '/api/actions')
        ids = {item['id'] for item in json.loads(body)['actions']}
        assert {'predict', 'verify', 'doctor'} <= ids


def test_server_rejects_untrusted_or_malformed_host(tmp_path):
    with running_server(tmp_path) as base:
        for host in ('evil.example', 'bad host', '127.0.0.1:abc'):
            status, body, _ = _request(base + '/api/health', headers={'Host': host})
            assert status == 403
            assert json.loads(body)['code'] == 'host_rejected'


def test_server_accepts_configured_host_and_checks_origin(tmp_path):
    with running_server(tmp_path, allowed_hosts={'console.example'}) as base:
        port = urllib.parse.urlsplit(base).port
        host = f'console.example:{port}'
        status, _, _ = _request(base + '/api/health', headers={'Host': host})
        assert status == 200

        headers = {
            'Host': host,
            'Origin': f'https://{host}',
            'X-Requested-With': 'XMLHttpRequest',
        }
        status, body, _ = _request(
            base + '/api/jobs', method='POST',
            body={'action': 'no_such_action', 'params': {}}, headers=headers)
        assert status == 403
        assert json.loads(body)['code'] == 'origin_rejected'

        headers['Origin'] = f'http://{host}'
        status, body, _ = _request(
            base + '/api/jobs', method='POST',
            body={'action': 'no_such_action', 'params': {}}, headers=headers)
        assert status == 400
        assert json.loads(body)['code'] == 'bad_request'


def test_nonlocal_listen_requires_token(capsys):
    with pytest.raises(SystemExit) as exc:
        server.main(['--host', '0.0.0.0', '--port', '0'])
    assert exc.value.code == 2
    assert '必须设置 --token' in capsys.readouterr().err


def test_any_host_requires_token(tmp_path):
    with pytest.raises(ValueError, match='必须设置访问口令'):
        server.App(tmp_path, allow_any_host=True)


def test_server_errors_include_request_id_and_stable_code(tmp_path):
    with running_server(tmp_path) as base:
        status, body, headers = _request(base + '/api/outputs?kind=unknown')
        payload = json.loads(body)
        assert status == 400
        assert payload['code'] == 'bad_request'
        assert payload['error']
        assert payload['request_id'] == headers['X-Request-ID']
        assert re.fullmatch(r'[0-9a-f]{32}', payload['request_id'])

        status, body, headers = _request(base + '/api/health',
                                         headers={'X-Request-ID': 'client-request_1'})
        assert status == 200
        assert headers['X-Request-ID'] == 'client-request_1'

        status, _, headers = _request(base + '/api/health',
                                      headers={'X-Request-ID': '../../private'})
        assert status == 200
        assert headers['X-Request-ID'] != '../../private'
        assert re.fullmatch(r'[0-9a-f]{32}', headers['X-Request-ID'])


def test_request_logs_use_route_templates_without_sensitive_values(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger=server.LOGGER.name)
    token = 'sekret'
    with running_server(tmp_path, token=token) as base:
        status, _, _ = _request_noredirect(
            base + '/api/health?token=sekret&label=query-secret',
            headers={'X-Request-ID': token,
                     'Cookie': 'session=cookie-secret'})
        assert status == 302
        status, _, _ = _request(
            base + '/api/jobs/private-job?token=sekret',
            headers={'X-Web-Token': token})
        assert status == 404
        status, _, _ = _request(
            base + '/api/jobs', method='POST',
            body={'action': 'body-secret', 'params': {'password': 'body-secret'}},
            headers={'X-Web-Token': token, 'X-Requested-With': 'XMLHttpRequest',
                     'X-Request-ID': 'post-request'})
        assert status == 400

    records = [record for record in caplog.records
               if record.name == server.LOGGER.name and record.getMessage() == 'request_completed']
    assert len(records) == 3
    assert [record.route for record in records] == [
        '/api/health', '/api/jobs/{id}', '/api/jobs',
    ]
    assert [record.status for record in records] == [302, 404, 400]
    assert [record.error_code for record in records] == [None, 'not_found', 'bad_request']
    assert all(record.duration_ms >= 0 for record in records)
    assert all(record.request_id != token for record in records)
    log_text = caplog.text
    for secret in (token, 'query-secret', 'cookie-secret', 'body-secret', 'private-job'):
        assert secret not in log_text


def test_unhandled_error_hides_details_and_logs_traceback(tmp_path, monkeypatch, caplog):
    def fail_overview(*_args, **_kwargs):
        raise RuntimeError('private internal detail')

    monkeypatch.setattr(store, 'overview', fail_overview)
    caplog.set_level(logging.INFO, logger=server.LOGGER.name)
    with running_server(tmp_path) as base:
        status, body, headers = _request(base + '/api/overview')
    payload = json.loads(body)
    assert status == 500
    assert payload['code'] == 'internal_error'
    assert payload['error'] == '服务器内部错误'
    assert payload['request_id'] == headers['X-Request-ID']
    assert 'private internal detail' not in body.decode('utf-8')
    failed = [record for record in caplog.records
              if record.name == server.LOGGER.name and record.getMessage() == 'request_failed']
    assert len(failed) == 1
    assert failed[0].exc_info is not None
    assert 'private internal detail' in caplog.text


def test_json_log_formatter_emits_structured_fields():
    record = logging.LogRecord(
        server.LOGGER.name, logging.INFO, __file__, 1, 'request_completed', (), None)
    fields = {'request_id': 'req-1', 'method': 'GET', 'route': '/api/health',
              'status': 200, 'duration_ms': 1.25, 'error_code': None}
    for key, value in fields.items():
        setattr(record, key, value)
    payload = json.loads(server.JsonLogFormatter().format(record))
    assert payload['level'] == 'INFO'
    assert payload['request_id'] == 'req-1'
    assert payload['route'] == '/api/health'
    assert payload['status'] == 200
    assert payload['duration_ms'] == 1.25
    assert payload['timestamp'].endswith('+00:00')


def test_server_readiness_reports_missing_storage(tmp_path):
    with running_server(tmp_path) as base:
        status, body, _ = _request(base + '/api/readiness')
        report = json.loads(body)
        assert status == 503
        assert report['ready'] is False
        assert report['overall'] == 'fail'
        assert report['summary']['fail'] == 5
        assert report['backup']['status'] == 'warn'


def test_readiness_is_cached_and_warnings_remain_ready(tmp_path, monkeypatch):
    calls = []

    def fake_health(_root):
        calls.append(_root)
        return {'overall': 'warn', 'summary': {'fail': 0, 'warn': 1}}

    monkeypatch.setattr(server, 'run_health', fake_health)
    monkeypatch.setattr(server, 'READINESS_CACHE_SECONDS', 60)
    app = server.App(tmp_path)
    first = app.readiness()
    second = app.readiness()
    assert first is second
    assert first['ready'] is True
    assert len(calls) == 1


def test_server_blocks_traversal_and_bad_posts(tmp_path):
    with running_server(tmp_path) as base:
        target = urllib.parse.quote('../config/settings.py', safe='')
        status, _, _ = _request(base + '/view?path=' + target)
        assert status == 403
        status, _, _ = _request(base + '/static/' + urllib.parse.quote('../server.py', safe=''))
        assert status == 404
        status, _, _ = _request(base + '/api/outputs?kind=unknown')
        assert status == 400

        status, body, _ = _request(base + '/api/jobs', method='POST',
                                   body={'action': 'doctor', 'params': {}})
        assert status == 403  # 缺少 X-Requested-With
        assert json.loads(body)['code'] == 'ajax_header_required'

        headers = {'X-Requested-With': 'XMLHttpRequest'}
        status, _, _ = _request(base + '/api/jobs', method='POST',
                                body={'action': 'no_such_action', 'params': {}},
                                headers=headers)
        assert status == 400

        status, body, _ = _request(base + '/api/db/backup', method='POST',
                                   headers={'X-Requested-With': 'XMLHttpRequest',
                                            'Origin': 'http://evil.example'})
        assert status == 403
        assert json.loads(body)['code'] == 'origin_rejected'


def _request_noredirect(url, headers=None):
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    opener = urllib.request.build_opener(NoRedirect)
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with opener.open(req, timeout=15) as response:
            return response.status, response.read(), dict(response.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), dict(exc.headers)


def test_server_job_log_endpoint(tmp_path):
    job_dir = tmp_path / 'outputs' / 'web_jobs'
    job_dir.mkdir(parents=True)
    meta = {
        'id': 'joblog', 'action': 'x', 'title': '日志任务', 'argv': [],
        'status': 'done', 'created_at': '2026-01-01 00:00:00',
        'started_at': '2026-01-01 00:00:00', 'finished_at': '2026-01-01 00:00:01',
        'exit_code': 0, 'pid': None, 'stop_requested': False,
    }
    (job_dir / 'joblog.json').write_text(json.dumps(meta), encoding='utf-8')
    (job_dir / 'joblog.log').write_text('日志 中文', encoding='utf-8')
    with running_server(tmp_path) as base:
        status, body, _ = _request(base + '/api/jobs/joblog/log?offset=0')
        assert status == 200
        payload = json.loads(body)
        assert payload['job']['title'] == '日志任务'
        assert payload['log']['text'] == '日志 中文'
        status, body, _ = _request(base + '/api/jobs/joblog')
        assert status == 200
        assert json.loads(body)['job']['status'] == 'done'


def test_server_token_required(tmp_path):
    with running_server(tmp_path, token='sekret') as base:
        status, _, _ = _request(base + '/api/health')
        assert status == 401
        status, _, _ = _request(base + '/api/health?token=wrong')
        assert status == 401
        status, _, _ = _request(base + '/api/health', headers={'X-Web-Token': 'sekret'})
        assert status == 200
        status, body, headers = _request_noredirect(base + '/?token=sekret')
        assert status == 302
        assert headers.get('Location') == '/'
        assert 'st_web_token=sekret' in headers.get('Set-Cookie', '')


@pytest.mark.parametrize('endpoint', ['/view', '/download'])
def test_server_token_direct_link_bootstraps_cookie(tmp_path, monkeypatch, endpoint):
    artifact = tmp_path / 'outputs' / 'v2' / 'report.html'
    artifact.parent.mkdir(parents=True)
    artifact.write_text('<h1>直链报告</h1>', encoding='utf-8')
    rel = 'outputs/v2/report.html'
    query = urllib.parse.urlencode({'path': rel, 'token': 'sekret', 'label': 'a b'})
    monkeypatch.setattr(store, 'ROOT', tmp_path.resolve())
    monkeypatch.setattr(store, 'PRED_DIR', tmp_path / 'predictions')
    monkeypatch.setattr(store, 'OUT_DIR', tmp_path / 'outputs')
    monkeypatch.setattr(store, 'ALLOWED_ROOTS', (store.OUT_DIR, store.PRED_DIR, tmp_path / 'baseline'))

    with running_server(tmp_path, token='sekret') as base:
        status, _, headers = _request_noredirect(base + endpoint + '?' + query)
        assert status == 302
        location = headers['Location']
        target = urllib.parse.urlsplit(location)
        assert target.path == endpoint
        assert urllib.parse.parse_qs(target.query) == {'path': [rel], 'label': ['a b']}
        assert 'token=' not in location
        cookie = headers['Set-Cookie'].split(';', 1)[0]
        assert 'HttpOnly' in headers['Set-Cookie']
        assert 'SameSite=Lax' in headers['Set-Cookie']

        status, body, _ = _request(base + location, headers={'Cookie': cookie})
        assert status == 200
        assert '直链报告' in body.decode('utf-8')


def test_server_token_login_rejects_open_redirect(tmp_path):
    with running_server(tmp_path, token='sekret') as base:
        parsed = urllib.parse.urlsplit(base)
        for request_target in ('//evil.example/?token=sekret', '/%5c%5cevil.example/?token=sekret'):
            conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=15)
            try:
                conn.request('GET', request_target)
                response = conn.getresponse()
                assert response.status == 302
                location = response.getheader('Location')
                target = urllib.parse.urlsplit(location)
                assert not target.scheme and not target.netloc
                assert not target.path.startswith('//')
                if request_target.startswith('/%5c'):
                    assert location == '/'
                response.read()
            finally:
                conn.close()

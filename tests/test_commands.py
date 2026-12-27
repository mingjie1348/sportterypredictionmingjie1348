"""自动流水线命令白名单测试: 参数校验与命令构建"""
from __future__ import annotations

from pathlib import Path

import pytest

from scripts import commands as actions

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


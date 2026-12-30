"""P1-3 回归：运行时状态/模型产物路径注册与最小契约护栏。"""
from __future__ import annotations

import json
from pathlib import Path

from config import SETTINGS
from scripts.calibration_cycle import CALIBRATION_FILES
from storage.layout import LAYOUT, STATE_FILENAMES

ROOT = Path(__file__).resolve().parent.parent


def test_calibration_state_paths_derive_from_single_contract():
    """6 份契约化标定参数由唯一清单派生，逻辑键 = 文件名 stem。"""
    expected = {Path(fname).stem: fname for fname, *_ in CALIBRATION_FILES}
    assert len(expected) == 6
    assert {k: STATE_FILENAMES[k] for k in expected} == expected


def test_legacy_state_keys_unchanged():
    """既有消费方依赖的键名与解析结果保持不变。"""
    assert LAYOUT.state_file('model_upgrades_params') == (
        LAYOUT.predictions / 'model_upgrades_params.json'
    )
    assert LAYOUT.state_file('model_calibration') == (
        LAYOUT.predictions / 'model_calibration.json'
    )
    assert SETTINGS.model_params == LAYOUT.state_file('model_upgrades_params')


def test_model_artifacts_registered_without_duplicate_paths():
    """模型/校准周期产物全部登记且路径唯一、均位于 predictions 下。"""
    required = {
        'calibration_cycle': 'calibration_cycle.json',
        'model_calibration_candidate': 'model_calibration.candidate.json',
        'model_calibration_validation': 'model_calibration.validation.json',
        'calibration_ablation': 'calibration_ablation.json',
        'league_calibration_snapshot': 'league_calibration_snapshot.json',
        'v2_runtime': 'v2/runtime.json',
    }
    for key, rel in required.items():
        assert STATE_FILENAMES[key] == rel
        assert LAYOUT.state_file(key) == LAYOUT.predictions / rel

    paths = list(LAYOUT.state_files().values())
    assert len(paths) == len(set(paths))
    assert all(LAYOUT.is_within(p) for p in paths)


def test_shadow_runtime_and_league_snapshot_minimal_contract():
    """V2 影子模型不得切生产；联赛标定快照结构完整。"""
    runtime = json.loads((LAYOUT.state_file('v2_runtime')).read_text(encoding='utf-8'))
    assert runtime['schema'] == 'prediction_v2.runtime.v1'
    assert runtime['status'] == 'shadow_only'
    assert runtime['production_changed'] is False

    league = json.loads(
        (LAYOUT.state_file('league_calibration_snapshot')).read_text(encoding='utf-8')
    )
    for key in ('leagues', 'odds_calibration', 'draw_by_odds_range',
                'global_odds_calibration', 'odds_change_signal'):
        assert isinstance(league.get(key), dict) and league[key]

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P2-6: 漂移状态自动刷新、方向一致性护栏与缓存失效回归测试。"""
import inspect
import json
import os
from pathlib import Path

import gen_drift_state as drift
import v215_e2e
from scripts import commands as actions
from scripts import pipeline, publish_site

ROOT = Path(__file__).resolve().parent.parent


def _stub_drift(tmp_path, monkeypatch, *, direction, point, pre, post, detected=True):
    """隔离数据库与 CUSUM 判定, 只测状态机与原子写。"""
    state_file = tmp_path / 'drift_state.json'
    monkeypatch.setattr(drift, 'DRIFT_STATE_FILE', str(state_file))
    monkeypatch.setattr(drift, 'load_stats', lambda: [
        {'verify_date': '2026-11-01', 'has_pred': 20, 'had_hits': 10, 'had_rate': 50.0},
        {'verify_date': '2026-11-04', 'has_pred': 20, 'had_hits': 10, 'had_rate': 50.0},
    ])
    monkeypatch.setattr(drift, 'cusum_drift_detection', lambda *a, **kw: {
        'drift_detected': detected, 'drift_direction': direction,
        'drift_point': point, 'cusum_pos': 0.8, 'cusum_neg': -0.2,
        'control_limit': 0.5, 'target_rate': 0.55,
        'interpretation': 'stub',
    })
    monkeypatch.setattr(drift, 'match_rates', lambda p: (
        (55, round(pre * 55), pre), (276, round(post * 276), post)))
    monkeypatch.setattr(drift, 'direction_weakness', lambda p: {'胜': 0.54})
    monkeypatch.setattr(drift, 'star_distribution_monitor', lambda: {
        'caliber': 'post_swot', 'high_star_cliff': False,
        'high_star_drop_pp': 0.0, 'by_month': {}, 'total': 0, 'note': 'stub'})
    return state_file


def _read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def test_direction_conflict_releases_response(tmp_path, monkeypatch):
    """CUSUM 报上升但实测命中率下降 >=2pp: 不得降权 Power/Elo。"""
    path = _stub_drift(tmp_path, monkeypatch,
                       direction='上升(准确率显著提高)', point='2026-11-04',
                       pre=0.582, post=0.536)
    drift.main()
    state = _read(path)
    assert state['drift_detected'] is False
    assert state['direction_conflict'] is True
    assert state['cusum_flagged'] is True
    assert state['cusum_drift_point'] == '2026-11-04'
    assert state['weight_multipliers'] == {k: 1.0 for k in drift.BASE_MULT}
    assert state['refreshed_at'] and state['as_of_date'] == '2026-11-04'
    assert state['source_batches'] == 2
    assert not list(tmp_path.glob('drift_state.json.tmp-*'))


def test_genuine_degradation_activates_multipliers(tmp_path, monkeypatch):
    """CUSUM 报下降且实测退化 >=2pp: 按幅度缩放激活乘数。"""
    path = _stub_drift(tmp_path, monkeypatch,
                       direction='下降(准确率显著降低)', point='2026-11-04',
                       pre=0.60, post=0.50)
    drift.main()
    state = _read(path)
    assert state['drift_detected'] is True
    assert state['drift_magnitude_pp'] == 10.0
    assert state['weight_multipliers']['market'] > 1.0
    assert state['weight_multipliers']['power'] < 1.0
    assert state['weight_multipliers']['elo'] < 1.0
    assert state['multiplier_basis']['scale'] == 1.5


def test_noise_below_min_drift_releases(tmp_path, monkeypatch):
    path = _stub_drift(tmp_path, monkeypatch,
                       direction='下降(准确率显著降低)', point='2026-11-04',
                       pre=0.50, post=0.49)
    drift.main()
    state = _read(path)
    assert state['drift_detected'] is False
    assert state['measured_drift_pp'] == 1.0
    assert state['weight_multipliers'] == {k: 1.0 for k in drift.BASE_MULT}


def test_drift_multipliers_reload_after_atomic_refresh(tmp_path, monkeypatch):
    """同一进程内 drift_state.json 原子替换后, 乘数立即生效无需重启。"""
    state_file = tmp_path / 'drift_state.json'
    monkeypatch.setattr(v215_e2e, '_DRIFT_STATE_FILE', str(state_file))
    monkeypatch.setattr(v215_e2e, '_DRIFT_MULT_CACHE', {'key': None, 'data': None})
    assert v215_e2e._get_drift_multipliers() is None

    payload = {'drift_detected': False, 'weight_multipliers': {'market': 1.0}}
    tmp = state_file.with_suffix('.json.tmp-1')
    tmp.write_text(json.dumps(payload), encoding='utf-8')
    os.replace(tmp, state_file)
    assert v215_e2e._get_drift_multipliers() is None

    payload['drift_detected'] = True
    payload['weight_multipliers'] = {'market': 1.12, 'elo': 0.70}
    tmp.write_text(json.dumps(payload), encoding='utf-8')
    os.replace(tmp, state_file)
    assert v215_e2e._get_drift_multipliers() == {'market': 1.12, 'elo': 0.70}


def test_auto_pipeline_wires_drift_refresh():
    """全阶段、命令白名单、每日桥接与发布路径均已接入漂移刷新。"""
    for stage, steps in pipeline.STAGES.items():
        assert 'drift' in steps, stage
    assert 'drift' in pipeline.STEP_LABELS
    assert 'drift' in pipeline.STEP_TIMEOUT
    assert 'drift' in pipeline.CLOUD_TIMEOUT
    assert pipeline._command_for('drift', {}, False)[1:] == [
        str(ROOT / 'gen_drift_state.py')]
    assert actions.build_command('drift', {})[0][1:] == [
        str(ROOT / 'gen_drift_state.py')]
    assert 'predictions/drift_state.json' in publish_site.PUBLISH_PATHS

    from scripts import daily_fetch_bridge as bridge
    src = inspect.getsource(bridge._execute)
    i_drift = src.index('gen_drift_state.py')
    i_cycle = src.index('calibration_cycle.py')
    i_publish = src.index('publish_site.py')
    assert i_drift < i_cycle < i_publish

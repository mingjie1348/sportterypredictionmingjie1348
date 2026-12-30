"""P1 契约收敛回归：常量单点化 / 样本基类 / 校准 schema / 验证表角色。"""
from __future__ import annotations

import sqlite3
from dataclasses import fields

import model_upgrades as upgrades
import recalibrate_model as recal
from config import SETTINGS
from domain import rules
from engine.advanced_calibration import (
    apply_model_calibration, calib_gate, calib_schema_version, calib_total_samples,
)
from prediction_v2 import model as v2_model
from prediction_v2 import tuning as v2_tuning
from prediction_v2.dataset import MarketSample
from prediction_v2.realtime import RealtimeSample
from prediction_v2.sample import BaseMarketSample
from scripts.calibration_cycle import CALIBRATION_SCHEMAS, check_freshness
from storage.layout import LAYOUT
from storage.schema import VERIFICATION_TABLE_ROLES


def test_p14_constants_have_single_source():
    assert upgrades.MIN_SAMPLES is rules.MIN_SAMPLES
    assert SETTINGS.min_samples == rules.MIN_SAMPLES
    assert SETTINGS.source_priority == rules.DATA_SOURCE_ORDER == (
        'sporttery', 'nowscore', '500.com', 'leisu'
    )
    assert recal.MIN_BRIER_GAIN == rules.MIN_IMPROVEMENT_BRIER_GAIN
    assert recal.MIN_RPS_GAIN == rules.MIN_IMPROVEMENT_RPS_GAIN
    assert v2_model.MIN_HISTORICAL_LOGOSS_GAIN == rules.MIN_IMPROVEMENT_LOGLOSS_GAIN
    assert v2_model.MIN_HISTORICAL_RPS_GAIN == rules.MIN_IMPROVEMENT_RPS_GAIN
    assert v2_tuning.MIN_HOLDOUT_LOGOSS_GAIN == rules.MIN_IMPROVEMENT_LOGLOSS_GAIN
    assert v2_tuning.MIN_HOLDOUT_RPS_GAIN == rules.MIN_IMPROVEMENT_RPS_GAIN


def test_p15_market_and_realtime_samples_share_base():
    assert issubclass(MarketSample, BaseMarketSample)
    assert issubclass(RealtimeSample, BaseMarketSample)
    base_names = {f.name for f in fields(BaseMarketSample)}
    assert {f.name for f in fields(RealtimeSample)} == base_names
    assert {f.name for f in fields(MarketSample)} == base_names | {'match_id', 'target'}
    assert 'snapshot_time' not in {f.name for f in fields(MarketSample)}
    assert 'snapshot_at' in base_names

    sample = MarketSample(
        match_id=1, match_key='周一001', date='2026-12-30', league='L',
        home='H', away='A', market='HAD', odds=(2.0, 3.0, 4.0),
        market_probs=(0.5, 0.33, 0.17), target=0, goal_line=None,
        features=(0.1,) * 26, feature_asof=None, snapshot_seq=3,
        snapshot_at='2026-12-30T10:00:00',
    )
    assert sample.snapshot_time == sample.snapshot_at == '2026-12-30T10:00:00'


def test_p16_calibration_schema_versions_are_explicit():
    prod = LAYOUT.state_file('model_calibration')
    cand = LAYOUT.state_file('model_calibration_candidate')
    if not (prod.is_file() and cand.is_file()):
        return
    import json

    p = json.loads(prod.read_text(encoding='utf-8'))
    c = json.loads(cand.read_text(encoding='utf-8'))
    assert calib_schema_version(p) == 'legacy.v1'
    assert calib_schema_version(c) == 'gated.v2'
    assert calib_total_samples(p) is None
    assert calib_total_samples(c) == c['gates']['total_samples']

    ok, reason = calib_gate(
        next(iter(p['probability_correction'].values())), None,
        schema_version='legacy.v1',
    )
    assert not ok and 'legacy.v1' in reason
    probs, notes = apply_model_calibration([0.5, 0.3, 0.2], 0, p)
    assert probs == [0.5, 0.3, 0.2] and notes and '停用' in notes[0]

    fresh = check_freshness()
    entry = next(x for x in fresh['checks'] if x['file'] == 'model_calibration.json')
    assert entry['config_schema'] in CALIBRATION_SCHEMAS['model_calibration.json']


def test_p17_verification_table_roles_declared():
    assert VERIFICATION_TABLE_ROLES == {
        'regression.db.verify_history': 'authoritative',
        'regression.db.verify_stats': 'authoritative',
        'portal.db.verify_detail': 'derived_readonly',
        'portal.db.verify_stats': 'derived_readonly',
    }


def test_p17_derived_portal_verify_matches_authoritative():
    reg_path, portal_path = LAYOUT.regression_db, LAYOUT.primary_db
    if not (reg_path.is_file() and portal_path.is_file()):
        return
    rc = sqlite3.connect(f'file:{reg_path}?mode=ro', uri=True)
    pc = sqlite3.connect(f'file:{portal_path}?mode=ro', uri=True)
    try:
        reg = {(r[0], r[1]): (r[2], r[3]) for r in rc.execute(
            'SELECT pred_file, match_key, had_hit, rps_score FROM verify_history '
            "WHERE pred_file IS NOT NULL AND pred_file != '无'")}
        portal = {(r[0], r[1]): (r[2], r[3]) for r in pc.execute(
            'SELECT pred_file, match_key, had_hit, rps FROM verify_detail')}
        assert set(portal) <= set(reg)
        for key, (hit, rps) in portal.items():
            reg_hit, reg_rps = reg[key]
            assert hit == reg_hit
            assert abs((rps or 0) - (reg_rps or 0)) <= 1e-4
    finally:
        rc.close()
        pc.close()

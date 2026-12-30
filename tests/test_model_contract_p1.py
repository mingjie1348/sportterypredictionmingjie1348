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
from storage import schema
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


def test_b10_production_and_candidate_calibration_schema_aligned():
    """B10: 生产与候选统一 gated.v2，生产仍受控冻结且概率零变化。"""
    prod = LAYOUT.state_file('model_calibration')
    cand = LAYOUT.state_file('model_calibration_candidate')
    if not (prod.is_file() and cand.is_file()):
        return
    import json

    p = json.loads(prod.read_text(encoding='utf-8'))
    c = json.loads(cand.read_text(encoding='utf-8'))
    assert calib_schema_version(p) == 'gated.v2'
    assert calib_schema_version(c) == 'gated.v2'
    assert calib_total_samples(p) == p['gates']['total_samples'] == 331
    assert calib_total_samples(c) == c['gates']['total_samples']
    assert p['gates']['total_ok'] is False
    assert p['overall']['samples'] == p['gates']['total_samples']

    # 历史静态桶兼容分支仍在，不因对齐而误启用
    ok, reason = calib_gate({}, None, schema_version='legacy.v1')
    assert not ok and 'legacy.v1' in reason
    probs, notes = apply_model_calibration([0.5, 0.3, 0.2], 0, p)
    assert probs == [0.5, 0.3, 0.2] and notes
    assert ('未应用' in notes[0] or '停用' in notes[0]) and '331' in notes[0]

    fresh = check_freshness()
    entry = next(x for x in fresh['checks'] if x['file'] == 'model_calibration.json')
    assert entry['config_schema'] == 'gated.v2'
    assert CALIBRATION_SCHEMAS['model_calibration.json'] == ('gated.v2',)


def test_a5_verification_single_authoritative_source():
    """A5: portal.db 物理删除验证副本表, 权威唯一在 regression.db。"""
    assert VERIFICATION_TABLE_ROLES == {
        'regression.db.verify_history': 'authoritative',
        'regression.db.verify_stats': 'authoritative',
        'portal.db.verification_tables': 'removed',
    }
    assert 'verify_detail' not in schema.PORTAL_TABLES
    assert 'verify_stats' not in schema.PORTAL_TABLES
    assert not any('verify_detail' in ' '.join(m.statements)
                   or 'verify_stats' in ' '.join(m.statements)
                   for m in schema.PORTAL_MIGRATIONS[:5])
    drop_stmts = '\n'.join(' '.join(m.statements)
                           for m in schema.PORTAL_MIGRATIONS[5:])
    assert 'DROP TABLE IF EXISTS verify_detail' in drop_stmts
    assert 'DROP TABLE IF EXISTS verify_stats' in drop_stmts

    reg_path, portal_path = LAYOUT.regression_db, LAYOUT.primary_db
    if not (reg_path.is_file() and portal_path.is_file()):
        return
    pc = sqlite3.connect(f'file:{portal_path}?mode=ro', uri=True)
    try:
        tabs = {r[0] for r in pc.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        assert 'verify_detail' not in tabs
        assert 'verify_stats' not in tabs
    finally:
        pc.close()
    import json
    snap = json.loads((LAYOUT.predictions / 'verify_details_snapshot.json').read_text(
        encoding='utf-8'))
    rc = sqlite3.connect(f'file:{reg_path}?mode=ro', uri=True)
    try:
        reg = {(r[0], r[1]): (r[2], r[3]) for r in rc.execute(
            'SELECT pred_file, match_key, had_hit, rps_score FROM verify_history '
            "WHERE pred_file IS NOT NULL AND pred_file != '无'")}
        for row in snap['rows']:
            key = (row.get('pf'), row.get('mk'))
            if key not in reg:
                continue
            reg_hit, reg_rps = reg[key]
            assert row.get('hadHit') == reg_hit
            assert abs((row.get('rps') or 0) - (reg_rps or 0)) <= 1e-4
    finally:
        rc.close()

import json
import sqlite3
from types import SimpleNamespace

import numpy as np
import pytest

from engine.math import shin_method
from prediction_v2 import artifacts as artifacts_mod
from prediction_v2.artifacts import load_models, load_runtime, train_artifacts
from prediction_v2.dataset import FEATURE_NAMES, Dataset, MarketSample
from prediction_v2.live_data import LiveFeatureStore
from prediction_v2.model import ModelConfig, matrix, predict_model
from prediction_v2.realtime import (
    MarketRuntime, RealtimeInput, build_samples, infer_realtime,
    v1_probability_reference,
)


def _payload():
    return {
        'schema': 'prediction_v2.realtime.v1',
        'match_key': 'M1', 'date': '2026-11-25',
        'kickoff_at': '2026-11-25T12:00:00+08:00', 'league': 'L',
        'home': 'A', 'away': 'B',
        'teams': {
            'home': {
                'feature_asof': '2026-11-23', 'elo_pre_k30': 1500,
                'roll6_gf': 1.5, 'roll6_ga': 1.0, 'roll10_gf': 1.4,
                'roll10_ga': 1.1, 'form_wr_post': 0.6, 'rest_days': 7,
                'xg6_for': 1.8, 'xg6_against': 0.9, 'games_total_post': 20,
            },
            'away': {
                'feature_asof': '2026-11-24', 'elo_pre_k30': 1400,
                'roll6_gf': 1.0, 'roll6_ga': 1.5, 'roll10_gf': 1.1,
                'roll10_ga': 1.4, 'form_wr_post': 0.4, 'rest_days': 6,
                'xg6_for': 0.9, 'xg6_against': 1.8, 'games_total_post': 19,
            },
        },
        'HAD': {
            'odds': [2.0, 3.0, 4.0], 'is_open': True,
            'snapshot_seq': 3, 'snapshot_at': '2026-11-25T10:00:00+08:00',
        },
        'HHAD': {
            'odds': [1.9, 3.4, 4.5], 'goal_line': -1, 'is_open': True,
            'snapshot_seq': 4, 'snapshot_at': '2026-11-25T10:30:00+08:00',
        },
    }


def test_realtime_feature_order_matches_historical_contract():
    match = RealtimeInput.from_mapping(_payload())
    samples = build_samples(match)
    assert [s.market for s in samples] == ['HAD', 'HHAD']
    had = samples[0]
    norm = [0.5, 1 / 3, 0.25]
    overround = sum(norm)
    expected_market = tuple(shin_method((2.0, 3.0, 4.0))) + tuple(v / overround for v in norm) + (overround - 1,)
    assert had.features[:7] == expected_market
    assert had.features[7:] == (
        1500.0, 1400.0, 100.0, 1.5, 1.0, 1.0, 1.5, 1.4, 1.1, 1.1, 1.4,
        0.6, 0.4, 7.0, 6.0, 0.9, -0.9, 20.0, 19.0,
    )
    assert len(had.features) == len(FEATURE_NAMES) == 26
    assert had.feature_asof == '2026-11-24'


def test_realtime_rejects_same_day_or_future_feature_asof():
    for asof in ('2026-11-25', '2026-11-26'):
        raw = _payload()
        raw['teams']['home']['feature_asof'] = asof
        match = RealtimeInput.from_mapping(raw)
        try:
            build_samples(match)
        except ValueError as exc:
            assert 'feature_asof' in str(exc)
        else:
            raise AssertionError('same-day/future features must be rejected')


def test_realtime_missing_features_stay_none_and_ignore_production_proxies():
    raw = _payload()
    raw['teams'] = {
        'home': {'elo_post': 9999, 'xg_data': {'cv_quality_avg': 0.99}},
        'away': {},
    }
    samples = build_samples(RealtimeInput.from_mapping(raw))
    assert all(v is None for sample in samples for v in sample.features[7:])
    values = matrix(samples)
    assert np.isnan(values[:, 7:]).all()
    assert samples[0].feature_asof is None


def test_realtime_requires_pre_kickoff_snapshot_and_explicit_open_state():
    raw = _payload()
    raw['HAD']['snapshot_at'] = raw['kickoff_at']
    try:
        RealtimeInput.from_mapping(raw)
    except ValueError as exc:
        assert '快照时间' in str(exc)
    else:
        raise AssertionError('kickoff snapshot must be rejected')
    raw = _payload()
    del raw['HAD']['is_open']
    try:
        RealtimeInput.from_mapping(raw)
    except ValueError:
        pass
    else:
        raise AssertionError('open state must be explicit')


def test_closed_market_is_skipped_without_fake_snapshot():
    raw = _payload()
    raw['HHAD'] = {'is_open': False}
    match = RealtimeInput.from_mapping(raw)
    assert [s.market for s in build_samples(match)] == ['HAD']


def test_realtime_inference_is_deterministic_and_keeps_simplex():
    match = RealtimeInput.from_mapping(_payload())
    models = {'HAD': object(), 'HHAD': object()}
    runtimes = {
        'HAD': MarketRuntime(True, 0.5, 1.2),
        'HHAD': MarketRuntime(False, 0.0, 1.0),
    }

    def predict_fn(_model, samples):
        return np.asarray([[0.6, 0.3, 0.1] for _ in samples])

    first = infer_realtime(match, models, runtimes, predict_fn=predict_fn)
    second = infer_realtime(match, models, runtimes, predict_fn=predict_fn)
    assert first == second
    for item in first['markets']:
        for key in ('market_probs', 'model_probs', 'blend_probs', 'candidate_probs'):
            assert np.allclose(sum(item[key]), 1.0)
            assert all(0 < value < 1 for value in item[key])
    had, hhad = first['markets']
    assert had['runtime']['active'] is True
    assert hhad['candidate_probs'] == hhad['market_probs']
    assert hhad['model_probs'] is not None


def test_inactive_runtime_can_use_exact_market_baseline_without_model():
    match = RealtimeInput.from_mapping(_payload())
    runtimes = {name: MarketRuntime(False, 0.0, 1.0) for name in ('HAD', 'HHAD')}
    result = infer_realtime(match, {}, runtimes, predict_fn=predict_model)
    assert all(item['candidate_probs'] == item['market_probs'] for item in result['markets'])


def test_v1_reference_reads_only_numeric_prob_state():
    result = {
        'HAD': {'p': '99%/0%/0%'},
        'HHAD': {'p': '0%/0%/99%'},
        'prob_state': {
            'had': {'final': [0.4, 0.3, 0.3]},
            'hhad': {'final_probs': [0.2, 0.5, 0.3]},
        },
    }
    assert v1_probability_reference(result) == {
        'HAD': [0.4, 0.3, 0.3], 'HHAD': [0.2, 0.5, 0.3],
        'source': 'prob_state numeric fields; display strings are not parsed',
    }


def test_live_store_uses_pre_match_roll_elo_and_xg6(tmp_path):
    db = tmp_path / 'live.db'
    conn = sqlite3.connect(db)
    conn.executescript('''
        CREATE TABLE historical_matches (
            id INTEGER PRIMARY KEY, home_team TEXT, away_team TEXT, match_date TEXT
        );
        CREATE TABLE team_rolling_stats (
            id INTEGER PRIMARY KEY, team_name TEXT, match_date TEXT,
            avg_gf_overall_post REAL, avg_ga_overall_post REAL,
            avg_gf_overall_10_post REAL, avg_ga_overall_10_post REAL,
            form_wr_post REAL, games_total_post INTEGER
        );
        CREATE TABLE team_elo_history (
            id INTEGER PRIMARY KEY, team_name TEXT, match_date TEXT, elo_pre_k30 REAL
        );
        CREATE TABLE team_xg (
            match_date TEXT, home_team TEXT, away_team TEXT, home_xg REAL, away_xg REAL
        );
    ''')
    conn.executemany('INSERT INTO historical_matches VALUES (?,?,?,?)', [
        (1, 'A', 'B', '2026-11-20'), (2, 'A', 'B', '2026-11-25'),
    ])
    conn.executemany('INSERT INTO team_rolling_stats VALUES (?,?,?,?,?,?,?,?,?)', [
        (1, 'A', '2026-11-20', 1.5, 1.0, 1.4, 1.1, 0.6, 20),
        (2, 'A', '2026-11-25', 99, 99, 99, 99, 1, 21),
        (3, 'B', '2026-11-24', 1.0, 1.5, 1.1, 1.4, 0.4, 19),
    ])
    conn.executemany('INSERT INTO team_elo_history VALUES (?,?,?,?)', [
        (1, 'A', '2026-11-20', 1500), (2, 'A', '2026-11-25', 9999),
        (3, 'B', '2026-11-24', 1400),
    ])
    conn.executemany('INSERT INTO team_xg VALUES (?,?,?,?,?)', [
        ('2026-11-20', 'A', 'B', 1.8, 0.9), ('2026-11-25', 'A', 'B', 88, 88),
    ])
    conn.commit()
    conn.close()
    payload = {
        'match_key': 'M1', 'date': '2026-11-25',
        'kickoff_at': '2026-11-25T12:00:00+08:00', 'league': 'L',
        'home': 'A', 'away': 'B',
        'HAD': {'h': 2.0, 'd': 3.0, 'a': 4.0, 'seq': 3,
                'snapshot_at': '2026-11-25T10:00:00+08:00'},
        'HHAD': {'h': 1.9, 'd': 3.4, 'a': 4.5, 'goalLine': '-1', 'seq': 4,
                 'snapshot_at': '2026-11-25T10:30:00+08:00'},
    }
    with LiveFeatureStore(str(db)) as store:
        match = store.prepare_payload(payload)
        sample = build_samples(match)[0]
    assert sample.features[7:10] == (1500.0, 1400.0, 100.0)
    assert sample.features[10:14] == (1.5, 1.0, 1.0, 1.5)
    assert sample.features[20:24] == (5.0, 5.0, 0.9, -0.9)
    assert all(v not in (99.0, 9999.0, 88.0) for v in sample.features[7:])


def _artifact_dataset():
    samples = []
    for market in ('HAD', 'HHAD'):
        for i in range(120):
            target = i % 3
            probs = [0.2, 0.2, 0.2]
            probs[target] = 0.6
            features = tuple(probs) + tuple(float(j + i % 3) for j in range(23))
            samples.append(MarketSample(
                match_id=i, match_key=f'{market}-{i}', date=f'2026-11-{1 + i // 6:02d}',
                league='L', home='A', away='B', market=market,
                odds=(2.0, 3.0, 4.0), market_probs=tuple(probs), target=target,
                goal_line=-1.0 if market == 'HHAD' else None, features=features,
                feature_asof='2026-10-31', snapshot_seq=1, snapshot_time=None,
            ))
    return Dataset(tuple(samples), {
        'snapshot_mode': 'closing', 'source': 'test.db',
    })


def test_artifact_roundtrip_preserves_gate_and_shadow_status(tmp_path):
    dataset = _artifact_dataset()
    report = {
        'config': ModelConfig(n_estimators=4, max_depth=2, min_child_weight=1).__dict__,
        'results': [
            {'market': 'HAD', 'historical_gate_passed': True, 'verdict': 'passed',
             'historical_gate': {'passed': True, 'cluster_ci_ok': True,
                                 'consistency_ok': True, 'effect_ok': True},
             'folds': [{'weight': 0.5, 'temperature': 1.1}]},
            {'market': 'HHAD', 'historical_gate_passed': False, 'verdict': 'baseline', 'folds': []},
        ],
    }
    train_artifacts(dataset, report, str(tmp_path), training_before='2026-11-25')
    manifest = load_runtime(str(tmp_path / 'runtime.json'))
    models, runtimes = load_models(str(tmp_path / 'runtime.json'), manifest)
    assert all(item['model_path'].startswith('generations/')
               for item in manifest['markets'].values())
    assert len(list((tmp_path / 'generations').iterdir())) == 1
    assert manifest['production_changed'] is False
    assert runtimes['HAD'].active is True
    assert runtimes['HHAD'].active is False
    match = RealtimeInput.from_mapping(_payload())
    first = infer_realtime(match, models, runtimes, predict_fn=predict_model)
    second = infer_realtime(match, models, runtimes, predict_fn=predict_model)
    assert first == second
    assert first['markets'][1]['candidate_probs'] == first['markets'][1]['market_probs']
    assert json.loads((tmp_path / 'runtime.json').read_text(encoding='utf-8'))['status'] == 'shadow_only'


def test_artifact_legacy_boolean_gate_cannot_activate_model(tmp_path):
    report = {
        'config': ModelConfig(n_estimators=4, max_depth=2, min_child_weight=1).__dict__,
        'results': [
            {'market': 'HAD', 'historical_gate_passed': True, 'verdict': 'legacy passed',
             'folds': [{'weight': 0.5, 'temperature': 1.1}]},
            {'market': 'HHAD', 'historical_gate_passed': False, 'verdict': 'baseline',
             'folds': []},
        ],
    }
    manifest = train_artifacts(_artifact_dataset(), report, str(tmp_path),
                               training_before='2026-11-25')
    had = manifest['markets']['HAD']
    assert had['active'] is False
    assert had['weight'] == 0.0 and had['temperature'] == 1.0
    assert had['historical_gate_passed'] is False
    assert '缺少新版门控证据' in had['verdict']


def test_artifact_training_failure_keeps_previous_runtime_and_models(tmp_path, monkeypatch):
    models_dir = tmp_path / 'models'
    models_dir.mkdir()
    for market in ('HAD', 'HHAD'):
        (models_dir / f'{market}.json').write_bytes(f'old-{market}'.encode())
    runtime_path = tmp_path / 'runtime.json'
    runtime_path.write_text(json.dumps({
        'schema': 'prediction_v2.runtime.v1', 'status': 'shadow_only',
        'production_changed': False, 'markets': {
            'HAD': {'model_path': 'models/HAD.json'},
            'HHAD': {'model_path': 'models/HHAD.json'},
        },
    }), encoding='utf-8')
    previous_runtime = runtime_path.read_bytes()
    calls = 0

    class FakeBooster:
        def save_model(self, path):
            with open(path, 'wb') as handle:
                handle.write(b'new-model')

    def fake_fit(_samples, _config):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError('HHAD training failed')
        return SimpleNamespace(booster=FakeBooster())

    monkeypatch.setattr(artifacts_mod, 'fit_model', fake_fit)
    with pytest.raises(RuntimeError, match='HHAD training failed'):
        artifacts_mod.train_artifacts(
            _artifact_dataset(), {'config': ModelConfig().__dict__, 'results': []},
            str(tmp_path), training_before='2026-11-25')

    assert runtime_path.read_bytes() == previous_runtime
    assert (models_dir / 'HAD.json').read_bytes() == b'old-HAD'
    assert (models_dir / 'HHAD.json').read_bytes() == b'old-HHAD'
    assert not (tmp_path / 'generations').exists()
    assert not list(tmp_path.glob('.v2-artifacts-*'))


@pytest.mark.parametrize('model_path', [
    '../models/HAD.json',
    'models/HHAD.json',
    'generations/../models/HAD.json',
    'generations/bad/models/HHAD.json',
    None,
])
def test_load_models_rejects_paths_outside_market_model(model_path):
    manifest = {'markets': {'HAD': {
        'model_path': model_path, 'active': False, 'weight': 0.0, 'temperature': 1.0,
    }}}
    with pytest.raises(ValueError, match='模型路径'):
        load_models('runtime.json', manifest)

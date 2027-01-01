"""2026-12-31 校准整改回归测试 (P0-1 ~ P2)。

覆盖:
  P0-1 odds_calibrator 全量数据源/边界钳制/元数据
  P0-2 train_all 失败不刷新 trained_at, 记录 training_status
  P0-3 TTG 尾部门控 dual_pick/top3 与 main 一致, 结果落盘审计字段
  P1-1 静态校准 TTL 门禁与到期重算计划
  P1-2 draw_window 重训阈值可达 (非死分支)
  P1-3 model_calibration gates 配置单源 / total_ok 拦截
  P2   注释口径 / 平局通道诊断 gap / Isotonic 相同 x 去重
"""
from __future__ import annotations

import json
import math
from datetime import datetime, timedelta
from pathlib import Path

import pytest

import model_upgrades as mu
from domain import rules
from engine import accuracy_improvements as ai
from engine import markets as mk
from engine.advanced_calibration import calib_gate, calib_gates

ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# P0-1 odds_calibrator
# ---------------------------------------------------------------------------

def _real_params():
    return json.loads((ROOT / 'predictions' / 'model_upgrades_params.json')
                      .read_text(encoding='utf-8'))


def test_p01_odds_calibrator_uses_full_history_with_metadata():
    oc = _real_params()['odds_calibrator']
    assert oc['n'] >= 10000
    assert oc['source'] == 'historical_odds.full_terminal'
    assert oc.get('fitted_at')
    # 曲线节点数应覆盖全量; 旧冻结归档仅 32/18/25 个节点
    assert len(oc['h']['xs']) > 40 and len(oc['a']['xs']) > 40


def test_p01_boundary_outputs_never_collapse_to_zero_or_one():
    calib = _real_params()['odds_calibrator']
    for probs in ([0.85, 0.10, 0.05], [0.02, 0.08, 0.90],
                  [0.80, 0.12, 0.08], [0.999, 0.0005, 0.0005],
                  [0.0001, 0.0001, 0.9998], [0.34, 0.33, 0.33]):
        out = mu.apply_odds_calibrator(probs, calib)
        assert all(p > 0 for p in out), (probs, out)
        assert all(p < 1 for p in out), (probs, out)
        assert sum(out) == pytest.approx(1.0, abs=1e-9)
        # 保序: 输入更大则输出严格更大
        for i in range(3):
            for j in range(3):
                if probs[i] > probs[j] + 1e-9:
                    assert out[i] > out[j], (probs, out)


def test_p01_stale_lake_is_explicit_and_strict_raises(monkeypatch):
    from storage.lake.full_query import LakeStale
    import storage.lake.full_query as fq

    class _StaleReader:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            raise LakeStale('模拟湖仓过期')

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(fq, 'FullLakeReader', _StaleReader)
    assert mu.fit_odds_calibrator(strict=False) is None
    with pytest.raises(LakeStale):
        mu.fit_odds_calibrator(strict=True)


# ---------------------------------------------------------------------------
# P0-2 train_all 元数据
# ---------------------------------------------------------------------------

def test_p02_train_all_keeps_trained_at_on_failure(monkeypatch):
    saved = {}
    monkeypatch.setattr(mu, '_log', lambda *_a, **_k: None)
    monkeypatch.setattr(mu, '_load_params',
                        lambda: {'trained_at': '2026-12-30 00:00',
                                 'dc_model': {'n': 1, 'teams': {}}})
    monkeypatch.setattr(mu, '_save_params', lambda p: saved.update(p))
    monkeypatch.setattr(mu, 'fit_odds_calibrator',
                        lambda *a, **k: (_ for _ in ()).throw(
                            RuntimeError('LakeStale: 模拟')))
    monkeypatch.setattr(mu, 'dc_mle_fit',
                        lambda *a, **k: {'n': 2, 'teams': {'x': {}}, 'fitted_at': 'now'})
    monkeypatch.setattr(mu, 'fit_confidence_calibrator',
                        lambda *a, **k: {'n': 2, 'xs': [0.0, 1.0], 'ys': [0.0, 1.0],
                                         'source': 'verify_history', 'fitted_at': 'now'})
    monkeypatch.setattr(mu, 'build_draw_window_samples',
                        lambda *a, **k: ([[0.2, 0.1], [0.4, 0.2]], [0.0, 1.0]))

    out = mu.train_all(verbose=False)
    assert saved['trained_at'] == '2026-12-30 00:00'
    assert saved['last_training_attempt'] != '2026-12-30 00:00'
    assert saved['training_status']['odds_calibrator']['ok'] is False
    assert 'LakeStale' in saved['training_status']['odds_calibrator']['error']
    assert saved['training_status']['dc_model']['ok'] is True
    assert saved['training_status']['conf_calibrator']['ok'] is True
    assert saved['training_status']['draw_window']['ok'] is True
    assert out is not None


def test_p02_train_all_updates_trained_at_when_all_succeed(monkeypatch):
    saved = {}
    monkeypatch.setattr(mu, '_log', lambda *_a, **_k: None)
    monkeypatch.setattr(mu, '_load_params',
                        lambda: {'trained_at': '2026-12-30 00:00'})
    monkeypatch.setattr(mu, '_save_params', lambda p: saved.update(p))
    monkeypatch.setattr(mu, 'fit_odds_calibrator',
                        lambda *a, **k: {'n': 10, 'source': 'x', 'fitted_at': 'now'})
    monkeypatch.setattr(mu, 'dc_mle_fit', lambda *a, **k: {'n': 2, 'teams': {}})
    monkeypatch.setattr(mu, 'fit_confidence_calibrator',
                        lambda *a, **k: {'n': 2, 'xs': [0.0, 1.0], 'ys': [0.0, 1.0]})
    monkeypatch.setattr(mu, 'build_draw_window_samples',
                        lambda *a, **k: ([[0.2, 0.1], [0.4, 0.2]], [0.0, 1.0]))
    mu.train_all(verbose=False)
    assert saved['trained_at'] == saved['last_training_attempt']
    assert saved['trained_at'] != '2026-12-30 00:00'


# ---------------------------------------------------------------------------
# P0-3 TTG 尾部门控与展示/审计一致性
# ---------------------------------------------------------------------------

def test_p03_ttg_tail_gate_ranking_and_dual_pick(monkeypatch):
    # 构造: 2球=0.20 与 4球=0.20 并列, 尾部合计 55%; 门控把 4球 扶正为主推
    dist = {'0-0': 0.02, '1-0': 0.05, '2-0': 0.20, '3-0': 0.18,
            '4-0': 0.20, '5-0': 0.13, '6-0': 0.11, '7-0': 0.11}
    monkeypatch.setattr(mk, 'compute_dc_matrix', lambda *a, **k: (dist, None))
    r = mk.compute_total_goals(1.6, 1.6)
    assert r['tail_gate_applied'] is True
    assert r['main'].startswith('4球(')
    assert r['top3'].startswith('4球:')
    assert r['dual_pick'] and len(set(r['dual_pick'].split('/'))) == 2
    assert r['dual_pick'] == '4球/2球'
    assert sum(r['probs'].values()) == pytest.approx(1.0, abs=1e-9)


def test_p03_result_builder_passes_total_goals_audit_fields():
    src = (ROOT / 'engine' / 'result_builder.py').read_text(encoding='utf-8')
    block = src.split("'total_goals': {", 1)[1].split('},', 1)[0]
    for token in ('tail_gate_applied', 'tail_gate_reason', 'dual_pick',
                  'dual_gap_pp', 'main_display'):
        assert token in block, token


# ---------------------------------------------------------------------------
# P1-1 静态校准 TTL 门禁与月度重算
# ---------------------------------------------------------------------------

def test_p11_static_calibration_ttl_gate(tmp_path):
    from engine.calibration_ttl import load_static_calibration, static_calibration_stale

    now = datetime(2026, 12, 31, 12, 0, 0)
    old = {'generated_at': (now - timedelta(days=120)).strftime('%Y-%m-%d %H:%M:%S')}
    fresh = {'generated_at': (now - timedelta(days=5)).strftime('%Y-%m-%d %H:%M:%S')}
    p_old = tmp_path / 'old.json'
    p_fresh = tmp_path / 'fresh.json'
    p_old.write_text(json.dumps(old), encoding='utf-8')
    p_fresh.write_text(json.dumps(fresh), encoding='utf-8')
    assert static_calibration_stale(old, p_old, now=now) == (True, 120)
    assert static_calibration_stale(fresh, p_fresh, now=now) == (False, 5)
    data, info = load_static_calibration(p_old, now=now)
    assert data is None and info['stale'] is True and '诊断' in info['reason']
    data, info = load_static_calibration(p_fresh, now=now)
    assert data == fresh and info['ok'] is True

    # 仓库当前状态: 无生成器的两张表超龄, 已重算的三张新鲜
    # 跨机器可移植: 未入库的桥机本地文件 (如 league_patterns_analysis.json,
    # 仅存在于取数桥, 被同步排除) 缺失时按运行时契约降级 —
    # TTL 门禁无法判定年龄 -> 保守 stale (True, None), 与 plan_refresh
    # 的「缺失视为到期」语义一致, 不应 FileNotFoundError 硬崩。
    for name, expect_stale in (('advanced_calibration.json', True),
                               ('odds_change_analysis_calibration.json', True),
                               ('odds_movement_calibration.json', False),
                               ('sporttery_pools_calibration.json', False),
                               ('league_patterns_analysis.json', False)):
        path = ROOT / 'predictions' / name
        if not path.is_file():
            stale, age = static_calibration_stale(None, path, now=now)
            assert stale is True and age is None, (name, stale, age)
            continue
        obj = json.loads(path.read_text(encoding='utf-8'))
        stale, age = static_calibration_stale(obj, path, now=now)
        assert stale is expect_stale, (name, stale, age)


def test_p11_refresh_plan_and_runner(tmp_path):
    from scripts.refresh_static_calibrations import plan_refresh, run_refresh
    now = datetime(2026, 12, 31, 12, 0, 0)
    pred = tmp_path / 'predictions'
    pred.mkdir()
    (pred / 'league_patterns_analysis.json').write_text(
        json.dumps({'analysis_meta': {'generated_at': '2026-12-30 12:00:00'}}),
        encoding='utf-8')
    (pred / 'odds_movement_calibration.json').write_text(
        json.dumps({'generated_at': '2026-10-01 12:00:00'}), encoding='utf-8')
    plan = plan_refresh(tmp_path, now=now, interval_days=30)
    by = {x['file']: x for x in plan['items']}
    assert by['league_patterns_analysis.json']['due'] is False
    assert by['odds_movement_calibration.json']['due'] is True
    assert by['sporttery_pools_calibration.json']['due'] is True  # 缺失视为到期
    assert by['advanced_calibration.json']['due'] is False
    calls = []
    rep = run_refresh(tmp_path, now=now, interval_days=30,
                      runner=lambda s, ws: calls.append(s) or 0)
    assert len(calls) == 2  # odds_movement + sporttery_pools
    assert all(r['rc'] == 0 for r in rep['results'])
    assert (pred / 'static_calibration_refresh.json').is_file()


# ---------------------------------------------------------------------------
# P1-2 draw_window 阈值可达
# ---------------------------------------------------------------------------

def test_p12_draw_window_threshold_is_reachable():
    params = _real_params()
    dw = params['draw_window']
    assert dw['n'] >= 200
    assert 0.30 <= dw['threshold'] <= 0.60
    w = dw['w']
    best = 0.0
    for i in range(0, 101):
        pd = i / 100
        for j in range(0, 101):
            gap = j / 100
            z = w[0] * pd + w[1] * gap + w[2]
            best = max(best, 1 / (1 + math.exp(-max(-30, min(30, z)))))
    assert best >= dw['threshold'] + 0.02, (best, dw['threshold'])


def test_p12_draw_window_model_branch_triggers_using_params():
    from engine.cross_market import compute_cross_market_value
    params = _real_params()
    out = compute_cross_market_value(
        [0.375, 0.25, 0.375], {'had_open': True, 'h': 2.6, 'd': 3.5, 'a': 2.9},
        [0.40, 0.30, 0.30], {'h': 2.10, 'd': 3.40, 'a': 3.20},
        handicap=-1, lam_h=1.6, lam_a=1.1, mode='prob', had_open=True,
        mu=mu, upgrades={'draw_window_model': True}, upg_params=params)
    # 硬规则未触发(p_d=25%<26%), 模型分支按阈值触发
    assert out['draw_attention'] is None
    assert out['draw_window_hhad_priority'] is True


# ---------------------------------------------------------------------------
# P1-3 配置单源 / 门槛
# ---------------------------------------------------------------------------

def test_p13_calib_gates_read_from_config_and_check_total_ok():
    cfg = {'gates': {'min_total_samples': 500, 'min_bucket_n': 10,
                     'min_bias_pp': 1.5, 'require_ci_excludes_zero': True,
                     'total_samples': 600, 'total_ok': False}}
    g = calib_gates(cfg)
    assert g['min_total_samples'] == 500 and g['min_bucket_n'] == 10
    assert g['min_bias_pp'] == 1.5 and g['total_ok'] is False
    entry = {'n': 20, 'bias_pp': 3.0, 'ci95_low_pp': 1.0, 'ci95_high_pp': 5.0}
    ok, reason = calib_gate(entry, 600, schema_version='gated.v2', gates=g)
    assert not ok and 'total_ok=false' in reason
    # 总样本低于配置门槛时按配置值(500)拦截, 而非硬编码 1000
    ok, reason = calib_gate(entry, 400, schema_version='gated.v2', gates=g)
    assert not ok and '400<门槛500' in reason
    # 满足配置门槛与 total_ok 后放行
    ok, reason = calib_gate(entry, 600, schema_version='gated.v2',
                            gates={**g, 'total_ok': True})
    assert ok and reason is None


def test_p13_chain_tail_cap_after_model_calibration_and_sample_thresholds():
    src = (ROOT / 'engine' / 'fusion_pipeline.py').read_text(encoding='utf-8')
    block = src.split('if model_calib:', 1)[1].split('# P1:', 1)[0]
    assert 'apply_model_calibration' in block
    assert 'cap_extreme_probabilities' in block
    assert block.index('apply_model_calibration') < block.index('cap_extreme_probabilities')
    assert rules.MIN_SAMPLES['conf_ece'] >= 200
    assert rules.MIN_SAMPLES['draw_window'] >= 200


# ---------------------------------------------------------------------------
# P2 文案/诊断/数值卫生
# ---------------------------------------------------------------------------

def test_p2_draw_channel_reason_uses_pre_trigger_gap():
    out, on, reason = ai.apply_draw_channel([0.36, 0.31, 0.33],
                                            {'h': 2.1, 'd': 3.2, 'a': 3.4})
    assert on is True
    assert '5.0%' in reason and '-0.5%' not in reason
    assert out[1] > max(out[0], out[2])


def test_p2_isotonic_duplicate_x_no_jump():
    iso = mu.Isotonic().fit([0.01, 0.01, 0.50], [0.0, 0.333, 0.80])
    a = iso.predict(0.01)
    b = iso.predict(0.010001)
    assert abs(a - b) < 1e-9


def test_p2_accuracy_improvements_docs_match_report():
    src = (ROOT / 'engine' / 'accuracy_improvements.py').read_text(encoding='utf-8')
    assert '68%' in src and '65%' in src
    assert '8.66%' in src and '17.1%' in src
    assert '70%' not in src.split('"""', 2)[1]
    assert '9.90%' not in src and '28.0%' not in src


def test_p2_odds_movement_overall_signal_same_sign_convention():
    src = (ROOT / 'scripts' / 'analyze_odds_movement.py').read_text(encoding='utf-8')
    assert 'up_h_win/up_h - down_h_win/down_h' in src
    assert 'down_h_win/down_h - up_h_win/up_h' not in src

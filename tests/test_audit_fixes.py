"""只读审计发现项修复的回归测试 (严格解析、验证口径、周期状态、边界校验)。"""
from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

from data.softblock import classify  # noqa: E402
from engine.formatting import (normalize_pct_triple, parse_pct_triple,
                               parse_wdl_pct)  # noqa: E402
from engine.prob_state import ProbState, _probs_map, _r  # noqa: E402
from gen_drift_state import scaled_multipliers  # noqa: E402
from scripts import calibration_cycle  # noqa: E402
from scripts.pipeline import run_stage  # noqa: E402
from scripts.shadow_calibration import _verdict  # noqa: E402
from verification import core, stats  # noqa: E402
from v215_update import parse_update_input  # noqa: E402
from v215_verify import expand_range  # noqa: E402

import swot_fusion_v3 as swot  # noqa: E402


@pytest.mark.parametrize('text,expected', [
    ('40%/30%/30%', [0.4, 0.3, 0.3]),
    ('42%/27%/32%', [42 / 101, 27 / 101, 32 / 101]),
    ('100%/0%/0%', [1.0, 0.0, 0.0]),
    ('nan%/30%/30%', None),
    ('inf%/30%/30%', None),
    ('40%/30%', None),
    ('40%/30%/40%', None),
    ('40%/30%/30%/10%', None),
    ('未开盘', None),
    (None, None),
])
def test_parse_pct_triple_strict(text, expected):
    out = parse_pct_triple(text)
    if expected is None:
        assert out is None
    else:
        assert out == pytest.approx(expected)
        assert sum(out) == pytest.approx(1.0)


def test_normalize_pct_triple_rejects_nonfinite_and_out_of_range():
    assert normalize_pct_triple([40, 30, 30]) == pytest.approx([0.4, 0.3, 0.3])
    assert normalize_pct_triple([40, float('nan'), 30]) is None
    assert normalize_pct_triple([-1, 50, 51]) is None
    assert normalize_pct_triple([120, 0, 0]) is None
    assert parse_wdl_pct('100%/0%/0%') == pytest.approx([1.0, 0.0, 0.0])


def test_had_hit_uses_normalized_direction():
    pred = {'file': 'pred_test.json',
            'prediction': {'HAD': {'dir': ' 胜 ', 'p': '40%/30%/30%', 'conf': '★★★'},
                           'HHAD': {'dir': '让胜'}}}
    result = {'home': '主', 'away': '客', 'league': '英超', 'goal_line': -1,
              'had_odds': 1.8, 'had_result': '胜', 'hhad_result': '让胜',
              'total_goals': 2}
    out = core.verify_prediction(pred, result)
    assert out['had_hit'] is True
    assert out['hhad_hit'] is True


def test_calculate_rps_skips_nan_probabilities_without_nan_output():
    rows = [
        {'pred_had_p': 'nan%/30%/30%', 'pred_had_dir': '胜',
         'had_hit': True, 'actual_had': '胜'},
        {'pred_had_p': '40%/30%/30%', 'pred_had_dir': '胜',
         'had_hit': False, 'actual_had': '负'},
    ]
    out = core.calculate_rps(rows)
    assert out['n_samples'] == 1
    assert math.isfinite(out['rps']) and math.isfinite(out['log_loss'])
    # 实际向量由 actual_had 构造, 不依赖 pred_dir/had_hit 分支
    assert out['rps'] == pytest.approx((0.4 ** 2 + 0.7 ** 2) / 2, abs=1e-4)


def test_calibrate_confidence_tier_ece_weights_by_n_with_prob():
    def row(conf, p, had_hit):
        return {'pred_had_conf': conf, 'pred_had_p': p, 'pred_had_dir': '胜',
                'had_hit': had_hit, 'actual_had': '胜'}

    rows = [
        row('★★★★', '70%/20%/10%', True),
        row('★★★★', None, True),
        row('★★★★', None, True),
        row('★★★', '40%/30%/30%', True),
    ]
    out = core.calibrate_confidence(rows)
    high = next(r for r in out['calibration'] if r['level'] != '低(<2.5)'
                and r['total'] == 3)
    assert high['n_with_prob'] == 1
    assert out['tier_ece'] == pytest.approx((1 * abs(1.0 - 0.7) + 1 * abs(1.0 - 0.4)) / 2)


def test_stats_calibration_core_exposes_ece_starred_same_denominator():
    def sample(score, top, hit):
        return {'p': [top, (1 - top) / 2, (1 - top) / 2], 'top': top, 'hit': hit,
                'y': 0 if hit else 1, 'conf_score': score, 'hhad_p': None,
                'actual_hhad': None}

    samples = [sample(4.0, 0.7, 1), sample(4.0, 0.7, 0), sample(None, 0.5, 0)]
    out = stats._calibration_core(samples)
    assert out['n'] == 3
    assert out['n_starred'] == 2
    assert out['ece_starred'] is not None
    assert out['tiers'][0]['n_with_prob'] == 2


def test_wilson_interval_rejects_invalid_arguments():
    with pytest.raises(ValueError):
        stats._wilson_interval(-1, 10)
    with pytest.raises(ValueError):
        stats._wilson_interval(11, 10)
    with pytest.raises(ValueError):
        stats._wilson_interval(1, 10, z=0)


def test_prob_state_rejects_nonfinite_and_serializes_standard_json():
    assert _r(float('nan')) is None
    assert _r(float('inf')) is None
    assert _probs_map({'a': float('nan'), 'b': 0.25}) == {'b': 0.25}

    st = ProbState()
    st.set_had_sources({'market': [float('nan'), 0.3, 0.3]})
    assert st.to_dict()['had']['sources']['market'][0] is None
    # 模拟内部状态被污染出 NaN 时, to_dict 必须拒绝输出非法标准 JSON
    st._d['had']['sources']['market'][0] = float('nan')
    with pytest.raises(ValueError):
        st.to_dict()


def test_shadow_verdict_reports_raw_as_best_when_candidates_worse():
    m = {'raw': {'n': 100, 'logloss': 0.9823, 'brier': 0.58},
         'platt': {'n': 100, 'logloss': 0.9923, 'brier': 0.59},
         'isotonic': {'n': 100, 'logloss': 1.1356, 'brier': 0.62}}
    v = _verdict(m, 50)
    assert 'raw 原始概率最优' in v
    assert '最佳 platt' not in v


def test_swot_conf_adjust_normalizes_string_odds_and_dq_score():
    had = {'conf': '★★★½', 'odds': '1.58'}
    notes, changed = swot.apply_swot_conf_adjust(had, '+0.5★',
                                                 {'data_quality': {'score': float('nan')}})
    assert changed is True
    assert had['conf'] == '★★★'
    assert '低赔热门热度封顶★★★' in notes
    had2 = {'conf': '★★★½', 'odds': 'bad'}
    swot.apply_swot_conf_adjust(had2, '+0.5★')
    assert had2['conf'] == '★★★★'


def test_calibration_cycle_validates_contract_types_and_reports_stale_static(tmp_path):
    pred = tmp_path / 'predictions'
    pred.mkdir()
    (pred / 'calibration_cycle.json').write_text(
        json.dumps({'last_evaluated_at': '2026-12-29T12:00:00', 'last_status': 'ok'}),
        encoding='utf-8')
    for name, _tk, _cat, required in calibration_cycle.CALIBRATION_FILES:
        body = {k: 1 for k in required}
        body[_tk] = '2026-12-29 12:00:00'
        for k, typ in calibration_cycle.CONTRACT_TYPES[name].items():
            body[k] = {} if typ is dict else ('v1' if typ is str else 100)
        (pred / name).write_text(json.dumps(body), encoding='utf-8')
    ok = calibration_cycle.check_freshness(tmp_path)
    assert ok['status'] == 'ok'
    assert ok['problems'] == []

    # 结构破坏: 顶层键存在但类型错误 → 必须判 corrupt
    path = pred / 'advanced_calibration.json'
    bad = json.loads(path.read_text(encoding='utf-8'))
    bad['ht_ft_transition'] = 'corrupt'
    path.write_text(json.dumps(bad), encoding='utf-8')
    bad_rep = calibration_cycle.check_freshness(tmp_path)
    assert 'advanced_calibration.json' in bad_rep['problems']


def test_calibration_run_cycle_does_not_reuse_stale_validation(tmp_path, monkeypatch):
    pred = tmp_path / 'predictions'
    pred.mkdir()
    (tmp_path / 'recalibrate_model.py').write_text('pass\n', encoding='utf-8')
    (pred / 'calibration_cycle.json').write_text('{}', encoding='utf-8')
    (pred / 'model_calibration.validation.json').write_text(
        json.dumps({'status': 'promoted', 'production_changed': True}), encoding='utf-8')

    class Proc:
        returncode = 0
        stdout = 'done'
        stderr = ''

    monkeypatch.setattr(calibration_cycle.subprocess, 'run',
                        lambda *a, **kw: Proc())
    out = calibration_cycle.run_cycle(tmp_path, force=True)
    assert out['status'] == 'error'
    assert out['production_changed'] is False
    assert '未刷新' in out['tail']


def test_scaled_multipliers_ignores_nonfinite_drift():
    for bad in (None, float('nan'), float('inf'), True, 'bad'):
        mult, scale = scaled_multipliers(bad)
        assert scale == 0.0
        assert all(v == 1.0 for v in mult.values())


def test_pipeline_rejects_unknown_only_and_bad_date():
    with pytest.raises(ValueError, match='未知步骤'):
        run_stage('forecast', only=['nonexistent'])
    with pytest.raises(ValueError, match='未知步骤'):
        run_stage('forecast', only=['verify'])
    with pytest.raises(ValueError, match='YYMMDD'):
        run_stage('forecast', date='2026-12-30')


def test_expand_range_rejects_reversed_and_out_of_bounds():
    assert expand_range('001-003') == '001,002,003'
    with pytest.raises(ValueError, match='倒序'):
        expand_range('003-001')
    from v215_verify import _range_bounds
    with pytest.raises(ValueError, match='越界'):
        _range_bounds(0, 1000)


def test_parse_update_input_validates_explicit_dates():
    assert parse_update_input('2026-12-30 201,202') == ('2026-12-30', ['201', '202'])
    with pytest.raises(ValueError):
        parse_update_input('2026-02-30 201,202')
    with pytest.raises(ValueError):
        parse_update_input('13月40日 201,202')


def test_softblock_detects_nowscore_empty_odds_shell():
    html = '<html><head><title>\r\n VS,指数走势-捷报指数 </title></head><body></body></html>'
    out = classify(200, None, html, url_type='nowscore_3in1')
    assert out['verdict'] == 'empty_shell'
    assert out['reason'] == 'empty_odds_shell'
    assert out['is_blocked'] is False

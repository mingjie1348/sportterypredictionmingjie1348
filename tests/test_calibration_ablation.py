"""P1-4: HAD 级联校准消融纯函数测试。"""
import importlib.util
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'calibration_ablation.py'
spec = importlib.util.spec_from_file_location('calibration_ablation', SCRIPT)
ablation = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ablation)


def _pairs(n, good_after):
    """y 在 0/1 间交替; before 恒定中性, after 恒定优于/劣于 before。"""
    before = [0.40, 0.35, 0.25]
    good = ([0.70, 0.15, 0.15], [0.15, 0.70, 0.15])
    bad = ([0.15, 0.70, 0.15], [0.70, 0.15, 0.15])
    after_pool = good if good_after else bad
    return [(f'2026-12-{i % 28 + 1:02d}', before, after_pool[i % 2], i % 2)
            for i in range(n)]


def test_gain_sign_and_gate_verdicts():
    good = ablation._metrics_entry('keep_me', 'a', 'b', 'desc', _pairs(160, True))
    assert good['n'] == 160
    assert good['metrics']['brier']['gain'] > 0
    assert good['metrics']['brier']['ci_low'] > 0
    assert good['verdict'] == 'supports_keep'

    bad = ablation._metrics_entry('drop_me', 'a', 'b', 'desc', _pairs(160, False))
    assert bad['metrics']['brier']['gain'] < 0
    assert bad['metrics']['brier']['ci_high'] < 0
    assert bad['verdict'] == 'supports_disable'

    small = ablation._metrics_entry('too_small', 'a', 'b', 'desc', _pairs(10, True))
    assert small['verdict'] == 'insufficient_sample'


def test_strata_buckets_and_min_sample():
    pairs = []
    for i in range(30):
        pairs.append(('2026-12-01', [0.40, 0.35, 0.25], [0.34, 0.33, 0.33], i % 3))
    for i in range(25):
        pairs.append(('2026-12-02', [0.50, 0.30, 0.20], [0.34, 0.33, 0.33], i % 3))
    strata = ablation._strata(pairs)
    assert strata['low_lt45']['n'] == 30
    assert strata['mid_45_60']['n'] == 25
    assert 'high_ge60' not in strata


def test_evaluate_skips_missing_stages():
    row = {'date': '2026-12-29', 'key': '周二001', 'y': 0,
           'stages': {'raw_fuse': [0.50, 0.30, 0.20],
                      'model_pre_anchor': [0.40, 0.30, 0.30]}}
    out = ablation.evaluate([row])
    names = {e['name'] for e in out}
    assert names == {'full_calibration_chain'}
    assert out[0]['n'] == 1
    assert out[0]['half_consistent'] is None

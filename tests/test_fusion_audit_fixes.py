"""融合实现审计修复的回归测试 (2027-01-01)。

覆盖 FUSION_AUDIT_20270101.md 中的 F1-F9 修复点 (#1-#6, #8):
- #1 ensemble_fuse 防御: 零/负权重回退, 长度校验, n=1 拷贝 (engine.stats)
- #2 compute_fuse_weights drift_mult 钳位 [0.05,5.0] (engine.fusion)
- #3/F1 默认参数可跑通 + state safe wrapper (engine.fusion_pipeline)
- #4/F6 model_calib 后重算主推方向 (规则让位语义保留)
- #5/F4 hcap int 归一化 + F5 calibrate_probabilities 输入防护 (engine.calibration)
- #6/F9 match_difficulty_score 守卫 + quality.py 检查项 (engine.fusion/quality)
- F8 杯赛惩罚异常可见化 / 裸赔率防护 (engine.fusion_pipeline)

每个修复点均包含: 旧行为复现 → 修复效果 → 常规范围行为不变 (回归)。
"""
import math

import pytest

from engine.stats import ensemble_fuse
from engine.fusion import compute_fuse_weights, match_difficulty_score
from engine.calibration import (calibrate_probabilities,
                                post_fusion_draw_calibration,
                                post_fusion_hhad_draw_calibration)
from engine.quality import assess_data_quality
from engine.fusion_pipeline import run_fusion_pipeline


# ----------------------------------------------------------------
# 工具: ctx 构造 / state 桩
# ----------------------------------------------------------------

def make_ctx(rng=None, **over):
    rng = rng or __import__('random').Random(0)
    had = over.pop('had', {'h': 1.85, 'd': 3.4, 'a': 4.2})
    hhad = over.pop('hhad', {'h': 3.6, 'd': 3.3, 'a': 2.05, 'goalLine': -1})
    pw = over.pop('p1_w', 0.40); pd = over.pop('p1_d', 0.28)
    pl = over.pop('p1_l', 1.0 - pw - pd)
    ctx = {
        'sp': {'league': over.pop('league', '英超'), 'HAD': had, 'HHAD': hhad,
               'sporttery_bonus': {},
               'ouzhi': {'latest_w': 1.9, 'latest_d': 3.3, 'latest_l': 4.0}},
        'had': had, 'hhad': hhad,
        'ow': over.pop('ow', 1.9), 'od': over.pop('od', 3.2), 'ol': over.pop('ol', 4.0),
        'scores': over.pop('scores', {'poisson_wdl': [42.0, 24.0, 34.0]}),
        'lam_h': over.pop('lam_h', 1.6), 'lam_a': over.pop('lam_a', 1.1),
        'p1_w': pw, 'p1_d': pd, 'p1_l': pl,
        'home_form_cache': [0.6, 1.1], 'away_form_cache': [0.4, 0.9],
        'home_stats': {'avg_gf': 1.6, 'avg_ga': 1.0},
        'away_stats': {'avg_gf': 1.2, 'avg_ga': 1.3},
        '_hist_elo_h': over.pop('_hist_elo_h', 1650),
        '_hist_elo_a': over.pop('_hist_elo_a', 1580),
        'handicap': over.pop('handicap', -1),
        'market_goal_line': over.pop('market_goal_line', 2.5),
        'match_num': over.pop('match_num', '260101001'),
        '_xg_home': over.pop('_xg_home', {'xg': 1.5}),
        '_xg_away': over.pop('_xg_away', {'xg': 1.1}),
        '_ppda_stab_factor': 0.5,
        'home_name': '主队', 'away_name': '客队',
        'had_min_idx': over.pop('had_min_idx', 0),
    }
    ctx.update(over)
    return ctx


class StateStub:
    """记录全部调用的 state 桩; fail=True 时所有方法抛异常"""
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    def __getattr__(self, name):
        def _fn(*args, **kwargs):
            if self.fail:
                raise RuntimeError(f'state {name} down')
            self.calls.append(name)
        return _fn


GATES = {'total_samples': 200, 'total_ok': True, 'min_total_samples': 1,
         'min_bucket_n': 1, 'min_bias_pp': 1.0, 'require_ci_excludes_zero': False}
MC_NEG = {'total_ok': True, 'schema_version': 2, 'gates': dict(GATES),
          'probability_correction': {'35-45%': {'bias_pp': -25.0, 'applied': True, 'n': 200}}}
CAL_HCAP = {'hcap_calibration': {'-1': {'by_range': {'1.5-1.8': {'sample': 50,
                                                            'actual_draw_rate': 0.30}}}}}


# ----------------------------------------------------------------
# #1 ensemble_fuse 防御
# ----------------------------------------------------------------

class TestEnsembleFuse:
    def test_zero_weights_fallback(self):
        # 旧: ZeroDivisionError
        fused, ag = ensemble_fuse([[0.4, 0.3, 0.3], [0.3, 0.4, 0.3]], weights=[0.0, 0.0])
        assert abs(sum(fused) - 1.0) < 1e-9
        assert all(x > 0 for x in fused)

    def test_negative_weights_clamped(self):
        # 旧: 负权重进入对数空间 (数学无意义)
        fused, ag = ensemble_fuse([[0.4, 0.3, 0.3], [0.3, 0.4, 0.3]], weights=[1.0, -2.0])
        assert abs(sum(fused) - 1.0) < 1e-9

    def test_nan_weights_fallback(self):
        fused, ag = ensemble_fuse([[0.4, 0.3, 0.3], [0.3, 0.4, 0.3]],
                                  weights=[float('nan'), 1.0])
        assert abs(sum(fused) - 1.0) < 1e-9

    def test_length_mismatch_raises(self):
        # 旧: IndexError (难定位)
        with pytest.raises(ValueError):
            ensemble_fuse([[0.4, 0.3, 0.3], [0.3, 0.4, 0.3]], weights=[1.0])

    def test_n1_returns_copy(self):
        # 旧: 返回源列表对象本身 (别名泄漏)
        src = [[0.5, 0.3, 0.2]]
        fused, ag = ensemble_fuse(src, weights=[1.0])
        fused[0] = 0.99
        assert src[0][0] == 0.5

    def test_normal_regression(self):
        # 常规路径不变: 两源方向不同 → agreement 0.5, 融合结果居中
        a, b = [0.5, 0.3, 0.2], [0.2, 0.3, 0.5]
        fused, ag = ensemble_fuse([a, b], weights=[1.0, 1.0])
        assert abs(sum(fused) - 1.0) < 1e-9
        assert fused[0] > 0.3 and fused[2] > 0.3
        assert ag == 0.5

    def test_pipeline_zero_drift(self):
        # 旧: 管道级 ZeroDivisionError (drift_state.json 全零)
        st = StateStub()
        r = run_fusion_pipeline(make_ctx(), state=st, query_draw_bias_fn=lambda: 0.0,
                                drift_mult_fn=lambda: {'market': 0, 'power': 0,
                                                       'poisson': 0, 'elo': 0})
        assert abs(sum(r['fused_probs']) - 1.0) < 1e-6
        assert all(w > 0 for w in r['fuse_weights'])


# ----------------------------------------------------------------
# #2 compute_fuse_weights drift_mult 钳位
# ----------------------------------------------------------------

class TestFuseWeightsDrift:
    def test_negative_clamped(self):
        # 旧: 负乘数 → 负权重 [-6.06, ...] 静默进入融合
        w = compute_fuse_weights(60, drift_mult={'market': -2.0, 'power': 1.0,
                                                 'poisson': 1.0, 'elo': 1.0})
        assert all(x > 0 for x in w)

    def test_zero_clamped(self):
        w = compute_fuse_weights(60, drift_mult={'market': 0, 'power': 1.0,
                                                 'poisson': 1.0, 'elo': 1.0})
        assert all(x > 0 for x in w)

    def test_nan_fallback_one(self):
        w1 = compute_fuse_weights(60, drift_mult={'market': float('nan'), 'power': 1.0,
                                                  'poisson': 1.0, 'elo': 1.0})
        w2 = compute_fuse_weights(60, drift_mult={'market': 1.0, 'power': 1.0,
                                                  'poisson': 1.0, 'elo': 1.0})
        assert w1 == w2

    def test_clamp_bounds(self):
        w = compute_fuse_weights(60, drift_mult={'market': 100.0, 'power': 1.0,
                                                 'poisson': 1.0, 'elo': 1.0})
        # market 基础 ~2.9-3.2 × 5.0 上限
        assert w[0] <= 3.2 * 5.0 + 1e-9

    def test_normal_unchanged(self):
        # 无 drift_mult / 乘数 1.0 → 与历史口径逐位一致
        # dq=60: f=(60-40)/35, market=2.9+0.3(1-f)=3.029, power=1.957,
        #        poisson=0.307, elo=min(0.373,0.35)=0.35
        w_none = compute_fuse_weights(60)
        w_one = compute_fuse_weights(60, drift_mult={'market': 1.0, 'power': 1.0,
                                                     'poisson': 1.0, 'elo': 1.0})
        assert w_none == w_one == [3.029, 1.957, 0.307, 0.35]


# ----------------------------------------------------------------
# #3/F1 默认参数 + F5 输入防护
# ----------------------------------------------------------------

class TestPipelineContracts:
    def test_default_params_no_crash(self):
        # 旧: 不传 query_draw_bias_fn → TypeError (draw_bias=None)
        r = run_fusion_pipeline(make_ctx())
        assert abs(sum(r['fused_probs']) - 1.0) < 1e-6

    def test_qdb_returns_none(self):
        # 回调返回 None (feedback.py 契约允许) → 按 0.0 处理
        r = run_fusion_pipeline(make_ctx(), query_draw_bias_fn=lambda: None)
        assert abs(sum(r['fused_probs']) - 1.0) < 1e-6

    def test_state_failure_degrades(self):
        # 旧: set_had_draw_calib 抛错 → 整场崩溃
        st = StateStub(fail=True)
        r = run_fusion_pipeline(make_ctx(), state=st)
        assert abs(sum(r['fused_probs']) - 1.0) < 1e-6
        diag = [n for n in r['notes'] if '[诊断] state.' in n]
        assert diag, 'state 故障必须记诊断 note'

    def test_cup_leg_failure_noted(self):
        # 旧: except: pass 完全静默
        def boom(*a):
            raise RuntimeError('db down')
        r = run_fusion_pipeline(make_ctx(), get_cup_leg_fn=boom)
        assert any('杯赛惩罚计算失败' in n for n in r['notes'])

    def test_pipeline_invariants(self):
        # 主链不变量: p1_* 与 fused_probs 一致 / sum=1 / 方向与 argmax 一致
        r = run_fusion_pipeline(make_ctx())
        fp = r['fused_probs']
        assert fp == [r['p1_w'], r['p1_d'], r['p1_l']]
        assert abs(sum(fp) - 1.0) < 1e-6
        assert r['had_min_idx'] == fp.index(max(fp))

    def test_string_odds_no_crash(self):
        # F8: 字符串赔率不再 TypeError (HAD 客胜/od 非数值走防护)
        ctx = make_ctx()
        ctx['had'] = {'h': 1.85, 'd': 3.4, 'a': '4.2'}
        ctx['sp']['HAD'] = ctx['had']
        r = run_fusion_pipeline(ctx)
        assert abs(sum(r['fused_probs']) - 1.0) < 1e-6


class TestCalibrateGuards:
    def test_nan_input_no_garbage(self):
        # 旧: NaN → 0.588 垃圾概率静默输出
        out = calibrate_probabilities([float('nan'), 0.3, 0.4], source='poisson')
        assert all(math.isfinite(x) for x in out)
        assert abs(sum(out) - 1.0) < 1e-9

    def test_string_odds(self):
        # 旧: TypeError
        out = calibrate_probabilities([0.4, 0.3, 0.3], draw_odds='3.2')
        assert abs(sum(out) - 1.0) < 1e-9

    def test_draw_bias_none(self):
        # F1 双保险: calibrate_probabilities 层 None → 0.0
        out = calibrate_probabilities([0.4, 0.3, 0.3], draw_bias=None)
        ref = calibrate_probabilities([0.4, 0.3, 0.3], draw_bias=0.0)
        assert out == ref

    def test_normal_regression(self):
        # 常规输入: 归一化不变 (floor 归一化后可低于 0.18, 属历史口径)
        out = calibrate_probabilities([0.5, 0.1, 0.4], source='market',
                                      lam_total=2.7, lam_h=1.4, lam_a=1.3)
        assert abs(sum(out) - 1.0) < 1e-9
        assert all(x > 0 for x in out)


# ----------------------------------------------------------------
# #4/F6 model_calib 主推方向重算
# ----------------------------------------------------------------

class TestModelCalibDirection:
    def test_flip_recomputed(self):
        # 旧: 负 bias 翻转 argmax 后 had_min_idx 仍是旧方向
        ctx = make_ctx(p1_w=0.44, p1_d=0.31, p1_l=0.25, had_min_idx=0)
        r = run_fusion_pipeline(ctx, model_calib=MC_NEG)
        fp = r['fused_probs']
        # 修正中心是主推"胜"(bias -25pp), 输出 argmax 可能翻转; 无论是否翻转,
        # 主推必须与最终概率 argmax 对齐 (无规则让位时)
        assert r['had_min_idx'] == fp.index(max(fp))

    def test_flip_effect_reproduced(self):
        # 复现翻转本身: 直接单测 apply_model_calibration
        from engine.advanced_calibration import apply_model_calibration
        out, notes = apply_model_calibration([0.44, 0.31, 0.25], 0, MC_NEG)
        assert out.index(max(out)) != 0  # 负 bias 确实翻转到"平"
        assert any('模型校准' in n for n in notes)

    def test_rule_override_preserved(self):
        # 偏离门槛让位生效时 (方向≠argmax), model_calib 不得重算规则方向
        ctx = make_ctx(p1_w=0.30, p1_d=0.25, p1_l=0.45,
                       had={'h': 1.55, 'd': 3.6, 'a': 5.8})
        r = run_fusion_pipeline(ctx, model_calib=MC_NEG)
        # 主推是市场锚热门方向或模型方向, 但必须与规则链路最终决策一致:
        # 若偏离门槛触发 (deviation_gated), had_min_idx 必须等于锚热门方向
        mf = r['_market_first']
        if r['flags'].get('deviation_gated'):
            assert r['had_min_idx'] == mf['fav_dir'] == 0  # 锚 fav=胜
            assert r['had_min_idx'] != r['fused_probs'].index(max(r['fused_probs']))


# ----------------------------------------------------------------
# #5/F4 hcap int 归一化
# ----------------------------------------------------------------

class TestHcapNormalization:
    _PROBS = [0.5, 0.2, 0.3]
    _HAD = {'h': 1.7, 'd': 3.5, 'a': 5.0}
    _HHAD = {'h': 2.0, 'd': 3.0, 'a': 3.5}

    def test_float_equals_int(self):
        # 旧: handicap=-1.0 → 键 '-1.0' miss → 校准静默失效
        out_f = post_fusion_hhad_draw_calibration(self._PROBS, self._HAD, self._HHAD,
                                                  -1.0, '英超', calibration=CAL_HCAP)
        out_i = post_fusion_hhad_draw_calibration(self._PROBS, self._HAD, self._HHAD,
                                                  -1, '英超', calibration=CAL_HCAP)
        assert out_f == out_i
        assert out_f != self._PROBS  # 确实触发了校准

    def test_non_integer_skipped(self):
        # 非整数盘口 (竞彩不存在) 不参与校准
        out = post_fusion_hhad_draw_calibration(self._PROBS, self._HAD, self._HHAD,
                                                -1.5, '英超', calibration=CAL_HCAP)
        assert out == self._PROBS

    def test_string_handicap(self):
        out = post_fusion_hhad_draw_calibration(self._PROBS, self._HAD, self._HHAD,
                                                '-1', '英超', calibration=CAL_HCAP)
        out_ref = post_fusion_hhad_draw_calibration(self._PROBS, self._HAD, self._HHAD,
                                                    -1, '英超', calibration=CAL_HCAP)
        assert out == out_ref


# ----------------------------------------------------------------
# #6/F9 match_difficulty_score + quality
# ----------------------------------------------------------------

class TestDifficultyAndQuality:
    def test_difficulty_short_input(self):
        # 旧: IndexError
        notes = []
        assert match_difficulty_score([0.5], 0.5, 60, 0.8, notes=notes) == 0.0
        assert match_difficulty_score([], 0.5, 60, 0.8, notes=notes) == 0.0
        assert any('[难度]' in n for n in notes)

    def test_difficulty_normal_unchanged(self):
        s = match_difficulty_score([0.5, 0.3, 0.2], 0.5, 60, 0.8)
        assert 0 <= s <= 100

    def test_quality_partial_had_incomplete(self):
        # 旧: HAD 只有 'h' 也记满分 15
        r = assess_data_quality({'HAD': {'h': 1.9}, 'ouzhi': {}})
        assert r['score'] == 0 and 'HAD✗' in r['details']

    def test_quality_full_score(self):
        # 满分 99 (非文档误写的 100): 15+15+15+20+10+24
        r = assess_data_quality({
            'HAD': {'h': 1.9, 'd': 3.2, 'a': 3.5}, 'HHAD': {'h': 2.5, 'd': 3.2, 'a': 2.6},
            'ouzhi': {'w': 1}, 'shuju': {'form_home': [1], 'stats_x': 1},
            'daxiao': {'num_bookmakers': 5},
            'init_ouzhi': 1, 'init_yazhi': 1, 'init_daxiao': 1})
        assert r['score'] == 99


# ----------------------------------------------------------------
# 融合后平局校准常规回归 (未改动路径)
# ----------------------------------------------------------------

class TestDrawCalibRegression:
    def test_post_fusion_normalization(self):
        cal = {'draw_by_odds_range': {'2.0-2.5': {'sample': 100, 'actual_draw_rate': 0.30}},
               'draw_by_d_odds_range': {'3.0-3.3': {'sample': 50, 'actual_draw_rate': 0.28}}}
        out = post_fusion_draw_calibration([0.45, 0.20, 0.35], {'h': 2.2, 'd': 3.1, 'a': 3.4},
                                           '英超', calibration=cal)
        assert abs(sum(out) - 1.0) < 1e-9
        assert all(0 <= x <= 1 for x in out)

    def test_no_calibration_passthrough(self):
        probs = [0.45, 0.20, 0.35]
        assert post_fusion_draw_calibration(probs, {'h': 2.2}, '英超', calibration=None) == probs

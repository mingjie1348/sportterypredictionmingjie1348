# -*- coding: utf-8 -*-
"""CONF_VERIF_AUDIT_20270101 修复回归测试 (V1/V2/V3/V4/V5/V6/V7/V8)

覆盖审计报告 CONF_VERIF_AUDIT_20270101.md 第六节全部修复项:
  P1  V3 让平校准 Step11 不再突破 Step7 floor
  P1  V1 dq<50 时 HHAD 与 HAD 同步封顶 3.0
  P2  V2 衰减 H2H 先验在旧 H2H 缺失时真实生效且 notes 与实际一致
  P2  V4 星级顶档护栏/庄家意图/跨市场 统一去水口径 (implied_probs_devig)
  P3  V5 HHAD 未开盘路径同样过平局 Logit 校准
  P3  V6 跨市场信号三赔率不完整时跳过 (不 2-way 归一化)
  P3  V7 静默异常记录 flag/notes
  P3  V8 calibrate_hhad_hit_rate 连续化 / 总进球平线不判
"""
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from engine.math import implied_probs_devig, shin_method
from engine.confidence import (
    compute_confidence, calibrate_hhad_hit_rate, hit_rate_to_score)
from engine.calibration import post_fusion_hhad_draw_calibration
from engine.advanced_calibration import apply_advanced_calibration
from engine.hhad_pipeline import run_hhad_pipeline
from engine.score_predictions import build_score_predictions


def _conf_ctx(**over):
    """与 tests/test_star_rating_consistency._ctx 同构的基础 ctx"""
    ctx = {
        'had_probs': [0.68, 0.20, 0.12],
        'hhad_final_probs': [0.55, 0.25, 0.20],
        'had_min_idx': 0, 'hhad_final_idx': 0,
        'dq': {'score': 90},
        '_xg_is_proxy': False,
        '_xg_data': {'cv_quality_avg': 0.0},
        '_xg_home': {}, '_xg_away': {},
        'scores': {'poisson_wdl': [60, 25, 15]},
        'model_agreement': 0.8,
        'hhad': {'h': 1.8, 'd': 3.4, 'a': 4.5},
        'had_dir': '胜', 'hhad_dir': '让胜',
        'odds': 1.45, 'hhad_odds_val': 1.9,
        'bookmaker_intent': None,
        'cup_leg_penalty_info': None,
        'sp': {'league': '英超'},
    }
    ctx.update(over)
    return ctx


# ----------------------------------------------------------------
# V1: dq<50 时 HHAD 同步封顶 3.0
# ----------------------------------------------------------------

class TestV1DqHhadCap:
    def test_low_dq_caps_both_had_and_hhad(self):
        """E1 场景: dq=45 → HAD/HHAD 均 ≤3.0 (修复前 HHAD 4.0)"""
        ctx = _conf_ctx(
            had_probs=[0.62, 0.20, 0.18], hhad_final_probs=[0.58, 0.22, 0.20],
            dq={'score': 45}, odds=1.85,
            scores={'poisson_wdl': [58, 22, 20]},
            hhad={'h': 1.5, 'd': 3.2, 'a': 2.1}, hhad_odds_val=1.55,
            _xg_data=None, _xg_home=None, _xg_away=None,
            sp={'league': '德甲'})
        out = compute_confidence(ctx)
        assert out['had_conf_score'] <= 3.0
        assert out['hhad_conf_score'] <= 3.0

    def test_high_dq_keeps_hhad_uncapped(self):
        """对照: dq=85 (其余同 E1) → HHAD 保持高星 (封顶不误伤)"""
        ctx = _conf_ctx(
            had_probs=[0.62, 0.20, 0.18], hhad_final_probs=[0.58, 0.22, 0.20],
            dq={'score': 85}, odds=1.85,
            scores={'poisson_wdl': [58, 22, 20]},
            hhad={'h': 1.5, 'd': 3.2, 'a': 2.1}, hhad_odds_val=1.55,
            _xg_data=None, _xg_home=None, _xg_away=None,
            sp={'league': '德甲'})
        out = compute_confidence(ctx)
        assert out['hhad_conf_score'] > 3.0

    def test_hhad_none_low_dq_no_crash(self):
        """HHAD 未开盘 + 低 DQ: 调整跳过, 不产生 None 数值错误"""
        ctx = _conf_ctx(dq={'score': 45}, hhad_final_probs=None,
                        hhad_final_idx=None, hhad_odds_val=None)
        out = compute_confidence(ctx)
        assert out['hhad_conf_score'] is None
        assert out['had_conf_score'] <= 3.0


# ----------------------------------------------------------------
# V2: 衰减 H2H 先验不再静默 no-op
# ----------------------------------------------------------------

_QE = {'h2h_decayed': {'raw_total': 5, 'weighted_total': 3.2,
                       'home_win_rate': 0.7, 'weighted_draws': 0.5,
                       'weighted_away_wins': 0.7, 'weighted_home_wins': 2.0}}


def _adv_sp(qe=True):
    sp = {'league': '英超', 'home': 'A', 'away': 'B', 'match_date': '2027-01-01'}
    if qe:
        sp['qiumiwu_enhancements'] = _QE
    return sp


class TestV2DecayedH2H:
    def test_decayed_prior_applied_when_old_h2h_missing(self):
        """E3 场景: 旧 H2H 缺失 → 衰减先验完整应用, pw 向 0.7 移动"""
        probs = [0.45, 0.28, 0.27]
        out, notes = apply_advanced_calibration(
            probs, _adv_sp(), {'h': 2.0, 'd': 3.3, 'a': 3.5}, None,
            adv_calib={'placeholder': {}}, rest_days_fn=None,
            league_param_fn=None, form_score_fn=None,
            h2h_fn=None, model_calib=None)
        # 先验生效: 主胜概率向 0.7 移动 (修复前逐位不变)
        assert out[0] > probs[0]
        assert out[0] > 0.45 * (1 - 0.096)  # prior_w = min(0.15, 3.2*0.03)=0.096
        # notes 与实际一致: 衰减 note 存在
        assert any('H2H(衰减)' in n for n in notes)

    def test_decayed_prior_with_old_h2h_blends(self):
        """旧 H2H 存在 → 40% blend 增量路径仍生效"""
        probs = [0.45, 0.28, 0.27]
        h2h = {'total': 5, 'home_wins': 2, 'draws': 2, 'away_wins': 1}
        out, notes = apply_advanced_calibration(
            probs, _adv_sp(), {'h': 2.0, 'd': 3.3, 'a': 3.5}, None,
            adv_calib={'placeholder': {}}, rest_days_fn=None,
            league_param_fn=None, form_score_fn=None,
            h2h_fn=lambda h, a, d: h2h, model_calib=None)
        assert out != probs
        assert any('H2H(衰减)' in n for n in notes)

    def test_note_only_when_probs_change(self):
        """概率未变 (先验率与现值重合) 时不追加 H2H(衰减) note"""
        probs = [0.7, 0.2, 0.1]
        # 先验率 0.7/0.15625/0.21875 与现值不同 → 必然变化; 构造重合:
        # weighted_total=3.2, prior_w=0.096, d_h_rate=0.7
        # pw_new = 0.7*(1-0.096)+0.7*0.096 = 0.7 → 概率不变 (近似)
        qe = {'h2h_decayed': {'raw_total': 5, 'weighted_total': 3.2,
                              'home_win_rate': 0.7, 'weighted_draws': 0.5,
                              'weighted_away_wins': 0.7, 'weighted_home_wins': 2.0}}
        sp = {'league': '英超', 'home': 'A', 'away': 'B',
              'match_date': '2027-01-01', 'qiumiwu_enhancements': qe}
        out, notes = apply_advanced_calibration(
            probs, sp, {'h': 2.0, 'd': 3.3, 'a': 3.5}, None,
            adv_calib={}, rest_days_fn=None, league_param_fn=None,
            form_score_fn=None, h2h_fn=None, model_calib=None)
        pw_changed = abs(out[0] - 0.7) > 1e-12
        has_note = any('H2H(衰减)' in n for n in notes)
        assert pw_changed == has_note


# ----------------------------------------------------------------
# V3: Step11 不再突破 Step7 floor
# ----------------------------------------------------------------

_CAL_HIGH_TARGET = {
    'hcap_calibration': {
        '-1': {'by_range': {'1.5-1.8': {'sample': 200, 'actual_draw_rate': 0.40,
                                        'draw_bias': 0.02}},
               'by_league': {}},
    }
}


class TestV3Step11Floor:
    _HAD = {'h': 1.6, 'd': 3.5, 'a': 4.5}
    _HHAD = {'h': 2.6, 'd': 3.3, 'a': 2.5}

    def test_high_target_respects_floor(self):
        """E8 场景: target=0.40 (floor=0.30) → 出参让平 ≥0.30 (修复前 0.26-0.29)"""
        for pd0 in (0.20, 0.25, 0.30):
            probs = [1 - pd0 - 0.30, pd0, 0.30]
            out = post_fusion_hhad_draw_calibration(
                probs, self._HAD, self._HHAD, -1, '挪超',
                calibration=_CAL_HIGH_TARGET)
            assert out[1] >= 0.30 - 1e-9, f'入参 {pd0} → 出参 {out[1]}'

    def test_deflate_still_works_for_low_target(self):
        """target 低 (回归场景) 时下修仍然触发, 不因修复而失效"""
        cal = {'hcap_calibration': {
            '-1': {'by_range': {'1.5-1.8': {'sample': 200, 'actual_draw_rate': 0.157,
                                            'draw_bias': 0.0}},
                   'by_league': {}}}}
        probs = [0.45, 0.27, 0.28]
        out = post_fusion_hhad_draw_calibration(
            probs, self._HAD, self._HHAD, -1, '挪超', calibration=cal)
        # gap<0 → 有界下调发生, 出参仍归一化
        assert abs(sum(out) - 1.0) < 1e-9
        assert 0.08 <= out[1] <= 0.45

    def test_output_normalized_and_bounded(self):
        for pd0 in (0.20, 0.25, 0.30):
            probs = [1 - pd0 - 0.30, pd0, 0.30]
            out = post_fusion_hhad_draw_calibration(
                probs, self._HAD, self._HHAD, -1, '挪超',
                calibration=_CAL_HIGH_TARGET)
            assert abs(sum(out) - 1.0) < 1e-9
            assert all(p > 0 for p in out)


# ----------------------------------------------------------------
# V4: 三处统一去水口径
# ----------------------------------------------------------------

class TestV4Devig:
    def test_devig_normalizes(self):
        imp = implied_probs_devig([2.0, 3.4, 3.6])
        assert imp is not None
        assert abs(sum(imp) - 1.0) < 1e-12
        assert all(p > 0 for p in imp)
        # 与比例归一化数学一致
        inv = [1 / o for o in (2.0, 3.4, 3.6)]
        s = sum(inv)
        assert all(abs(a - b / s) < 1e-12 for a, b in zip(imp, inv))

    def test_devig_rejects_missing_leg(self):
        assert implied_probs_devig([2.0, None, 3.6]) is None
        assert implied_probs_devig([2.0]) is None
        assert implied_probs_devig([2.0, 0, 3.6]) is None
        assert implied_probs_devig([2.0, 1.0, 3.6]) is None
        assert implied_probs_devig(['x', 3.4, 3.6]) is None

    def test_guardrail_uses_devig_when_triple_available(self):
        """护栏分歧: 有三腿 → 去水口径; 无三腿 → 裸 1/odds 回退 (note 中数值可验证)"""
        ctx = _conf_ctx(had_probs=[0.62, 0.20, 0.18], odds=2.05,
                        scores={'poisson_wdl': [58, 22, 20]},
                        _xg_data=None, _xg_home=None, _xg_away=None,
                        sp={'league': '德甲'})
        raw_p = 1.0 / 2.05
        devig_p = implied_probs_devig([2.05, 3.5, 3.4])[0]
        assert abs(raw_p - devig_p) > 0.02  # 两口径确有差异, 测试可区分

        c_no = compute_confidence(dict(ctx))
        note_no = next(n for n in c_no['notes'] if '星级护栏' in n)
        assert f'{abs(0.62 - raw_p) * 100:.1f}pp' in note_no

        c_devig = compute_confidence(dict(ctx, had={'h': 2.05, 'd': 3.5, 'a': 3.4}))
        note_devig = next(n for n in c_devig['notes'] if '星级护栏' in n)
        assert f'{abs(0.62 - devig_p) * 100:.1f}pp' in note_devig

    def test_intent_devig_same_math(self):
        """intent.py 市场分歧与公共函数数学一致 (口径同源)"""
        from engine.intent import analyze_bookmaker_intent
        had_final = {'h': 2.0, 'd': 3.4, 'a': 3.6}
        had_init = dict(had_final)
        imp = implied_probs_devig([2.0, 3.4, 3.6])
        out = analyze_bookmaker_intent(had_final, had_init, 0, had_probs=[imp[0], 0.2, 0.2])
        assert out['market_div_pp'] == 0.0  # 模型 p = 去水隐含 → 分歧 0
        out2 = analyze_bookmaker_intent(had_final, had_init, 0, had_probs=[imp[0] + 0.10, 0.1, 0.1])
        assert out2['market_div_pp'] == 10.0


# ----------------------------------------------------------------
# V5: HHAD 未开盘路径同样过平局校准
# ----------------------------------------------------------------

def _hhad_ctx_unopened():
    return {
        'had': {}, 'hhad': {}, 'handicap': -1,
        'had_min_idx': 0, 'had_dirs': ['胜', '平', '负'], 'odds': None,
        'p1_w': 0.40, 'p1_d': 0.24, 'p1_l': 0.36,
        'scores': {'hhad_wdl': [40, 24, 36], 'poisson_wdl': [40, 24, 36]},
        'lam_h': 1.4, 'lam_a': 1.2, 'lam_total': 2.6,
        '_league_for_cal': '英超', '_draw_odds_for_cal': None,
        'dq': {'score': 80}, '_hist_elo_h': None, '_hist_elo_a': None,
        '_elo_lam_h': None, '_elo_lam_a': None,
        '_xg_is_proxy': False, '_ppda_stab_factor': 1.0,
        '_xg_missing': True, 'market_features': {}, 'sp': {'league': '英超'},
    }


class TestV5UnopenedCalibrated:
    def test_unopened_path_applies_draw_calibration(self):
        """未开盘: 原始泊松 [0.40,0.24,0.36] 经平局校准 (实测让平 0.24→0.2693)"""
        r = run_hhad_pipeline(_hhad_ctx_unopened())
        assert r['hhad_final_probs'] is not None
        assert r['hhad_final_probs'] != [0.40, 0.24, 0.36]
        assert abs(sum(r['hhad_final_probs']) - 1.0) < 1e-9
        assert r['hhad_odds_val'] is None  # 记录层保持 None

    def test_handicap_missing_still_skipped(self):
        """盘口未知仍显式跳过 (不补 0, RULE 语义不变)"""
        ctx = _hhad_ctx_unopened()
        ctx['handicap'] = None
        r = run_hhad_pipeline(ctx)
        assert r['hhad_final_probs'] is None
        assert r['hhad_final_idx'] is None
        assert r['hhad_dir'] == '未开盘'


# ----------------------------------------------------------------
# V6: 跨市场信号三赔率不完整时跳过
# ----------------------------------------------------------------

_CROSS_CAL = {
    'cross_market': {
        'disagree': {'英超': {'sample': 50, 'h_rate': 0.50, 'a_rate': 0.30}},
        'agree': {'英超': {'sample': 50, 'h_rate': 0.40, 'a_rate': 0.30}},
    }
}


class TestV6CrossMarketGuard:
    def test_missing_legs_skips_no_2way_normalize(self):
        """d/a 缺失 → 跳过并记 note (修复前 2-way 归一化 implied_h 虚高 0.667)"""
        probs = [0.45, 0.28, 0.27]
        out, notes = apply_advanced_calibration(
            probs, _adv_sp(qe=False), {'h': 2.0}, None,
            adv_calib=_CROSS_CAL, rest_days_fn=None, league_param_fn=None,
            form_score_fn=None, h2h_fn=None, model_calib=None,
            )
        # hhad 无 goalLine 时的跳过 note (原有路径)
        assert any('跨市场' in n for n in notes)
        assert out[0] == probs[0]  # 跨市场子校准未施加

    def test_missing_legs_with_goalline_records_skip(self):
        """仅有主赔 + 盘口存在 → 三赔率不完整 note, 不做 2-way 归一化"""
        probs = [0.45, 0.28, 0.27]
        out, notes = apply_advanced_calibration(
            probs, _adv_sp(qe=False), {'h': 2.0}, {'goalLine': -1},
            adv_calib=_CROSS_CAL, rest_days_fn=None, league_param_fn=None,
            form_score_fn=None, h2h_fn=None, model_calib=None)
        assert any('三赔率不完整' in n for n in notes)
        # 跨市场子校准未施加: 修复前 2-way 归一化 implied_h=0.667>0.45 会触发修正
        assert out[0] == probs[0]
        # 上游判定依据: devig 对残缺三腿返回 None
        assert implied_probs_devig([2.0, None, None]) is None

    def test_full_triple_cross_market_still_applies(self):
        """三腿完整 + 盘口矛盾 → 跨市场修正仍生效 (回归保护)"""
        probs = [0.45, 0.28, 0.27]
        out, notes = apply_advanced_calibration(
            probs, _adv_sp(qe=False), {'h': 1.5, 'd': 3.5, 'a': 4.5},
            {'goalLine': 1},
            adv_calib=_CROSS_CAL, rest_days_fn=None, league_param_fn=None,
            form_score_fn=None, h2h_fn=None, model_calib=None)
        assert out != probs


# ----------------------------------------------------------------
# V7: 静默异常留痕
# ----------------------------------------------------------------

class TestV7SilentExcept:
    def test_ece_failure_records_flag(self):
        """ECE 封顶失败 → flags['ece_cap_failed'] + note (不再静默)"""
        class _BadMu:
            def calibrated_confidence(self, delta, calib):
                raise RuntimeError('boom')
        ctx = _conf_ctx(had_probs=[0.70, 0.18, 0.12], _xg_data=None,
                        _xg_home=None, _xg_away=None)
        out = compute_confidence(ctx, mu=_BadMu(), upgrades={'conf_ece': True},
                                 upg_params={'conf_calibrator': {'kind': 'test'}})
        assert out['flags'].get('ece_cap_failed') is True
        assert any('ECE' in n and '失败' in n for n in out['notes'])

    def test_v215_e2e_silent_excepts_logged(self):
        """v215_e2e.py: 不再存在 except Exception: pass / 裸 except: pass"""
        import io
        import re
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        src = io.open(os.path.join(root, 'v215_e2e.py'), encoding='utf-8').read()
        assert not re.search(r'except Exception:\n\s+pass', src)
        assert not re.search(r'except:\n\s+pass', src)
        assert 'import logging' in src

    def test_hhad_pipeline_odds_change_failure_recorded(self):
        """可靠性降权异常 → notes 留痕, 不中断预测"""
        ctx = _hhad_ctx_unopened()
        ctx['had'] = {'h': 1.9, 'd': 3.4, 'a': 3.8}
        ctx['hhad'] = {'h': 2.4, 'd': 3.2, 'a': 2.9}

        def _boom(*a, **kw):
            raise RuntimeError('odds-change boom')
        r = run_hhad_pipeline(ctx, odds_change_fn=_boom,
                              odds_change_calib={'placeholder': {}})
        assert r['hhad_final_probs'] is not None
        assert any('异常' in n for n in r['_oca_hhad_notes'])


# ----------------------------------------------------------------
# V8: 边界平滑与小口径
# ----------------------------------------------------------------

class TestV8SmallFixes:
    def test_hhad_hit_rate_continuous_at_060(self):
        """p=0.60 边界: 跳变 ≤0.5pp (修复前 +3.6pp)"""
        lo = calibrate_hhad_hit_rate(0.5999)
        hi = calibrate_hhad_hit_rate(0.60)
        assert hi - lo < 0.005

    def test_hhad_hit_rate_monotonic(self):
        ps = [0.30 + 0.01 * i for i in range(61)]
        vals = [calibrate_hhad_hit_rate(p) for p in ps]
        assert vals == sorted(vals)

    def test_hhad_hit_rate_endpoints_unchanged(self):
        assert abs(calibrate_hhad_hit_rate(0.40) - 0.38) < 1e-12
        assert abs(calibrate_hhad_hit_rate(0.60) - 0.636) < 1e-12
        assert calibrate_hhad_hit_rate(0.95) == 0.95  # 平顶 0.95 保持
        assert abs(calibrate_hhad_hit_rate(0.30) - 0.30 * 0.95) < 1e-12

    def test_over_under_equal_line_no_call(self):
        """λ合计 == 盘口线 → 平线不判 (修复前误判 '小')"""
        base_ctx = {
            'lam_h': 1.3, 'lam_a': 1.3, 'p1_w': 0.40, 'p1_d': 0.30, 'p1_l': 0.30,
            'sp': {'league': '英超'}, '_xg_data': None, '_xg_home': None,
            '_xg_away': None, 'home_stats': None, 'away_stats': None,
            'market_features': {},
        }
        eq = build_score_predictions(dict(base_ctx, market_goal_line=2.6), state=None)
        assert eq['goals'].get('over_under') is None
        over = build_score_predictions(dict(base_ctx, market_goal_line=2.5), state=None)
        assert over['goals'].get('over_under') == '大'
        under = build_score_predictions(dict(base_ctx, market_goal_line=2.7), state=None)
        assert under['goals'].get('over_under') == '小'
        none_line = build_score_predictions(dict(base_ctx, market_goal_line=None), state=None)
        assert none_line['goals'].get('over_under') is None

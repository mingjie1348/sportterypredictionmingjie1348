"""预测链路审计修复回归测试 (P1-A/P1-B/P2-C/P2-D)。

对应 PIPELINE_AUDIT_20270101.md:
- P1-A  score_calibration._over_prob_for 旧口径残留 → 统一复用 markets.over_prob_for_gl
- P1-B  engine/predict.py fusion λ 重分配后 lam_total 过期传递 → fusion 返回后重算
- P2-C  odds_pipeline 返还率全零 ZeroDivisionError → 显式降级
- P2-D  odds_pipeline 防御缺口 (B1 HAD缺键 / B3 avg_odds非正 / B4 latest None)
"""
from __future__ import annotations

import copy

import pytest

import engine.fusion_pipeline as fpipe
import engine.predict as ep
import engine.score_calibration as scal
from engine.markets import over_prob_for_gl
from engine.odds_pipeline import run_odds_pipeline

from conftest import make_runtime, make_sp


# ---------- 工具 ----------

def _mk_matrix(lam_h=1.6, lam_a=1.1, n=6):
    """合成归一化比分概率矩阵 {i-j: p} (0..n-1 x 0..n-1)。"""
    import math
    probs = {}
    for i in range(n):
        for j in range(n):
            ph = math.exp(-lam_h) * lam_h ** i / math.factorial(i)
            pa = math.exp(-lam_a) * lam_a ** j / math.factorial(j)
            probs[f'{i}-{j}'] = ph * pa
    t = sum(probs.values())
    return {k: v / t for k, v in probs.items()}


def _odds_ctx(had, shuju, ouzhi, init_ouzhi=None, hhad_gl=None):
    return {
        'had': had, 'hhad': {'goalLine': hhad_gl}, 'shuju': shuju,
        'ouzhi': ouzhi, 'init_ouzhi': init_ouzhi,
        'league': '英超', 'match_num': '测试',
        'v611_notes': [], 'v611_flags': {},
    }


def _rr(lw, ld, ll, iw=None, id_=None, il=None, rr=True):
    return {'is_return_rate': rr, 'latest_w': lw, 'latest_d': ld, 'latest_l': ll,
            'init_w': iw if iw is not None else lw,
            'init_d': id_ if id_ is not None else ld,
            'init_l': il if il is not None else ll, 'change_w': 0.0}


# ---------- P1-A: 口径统一 ----------

@pytest.mark.parametrize('lam_h,lam_a', [(1.6, 1.1), (1.2, 1.9), (2.0, 2.0)])
def test_p1a_over_prob_for_matches_markets(lam_h, lam_a):
    """P1-A 复现+修复: _over_prob_for 与 markets.over_prob_for_gl 同矩阵同盘口差 < 1e-12。

    修复前 0.25/0.75 盘口为旧口径副本 (实测 +5.1pp/-3.5pp), 现必须逐位一致。
    """
    probs = _mk_matrix(lam_h, lam_a)
    sorted_list = sorted(probs.items(), key=lambda x: x[1], reverse=True)
    gl = 1.25
    while gl <= 3.75 + 1e-9:
        assert abs(scal._over_prob_for(sorted_list, gl)
                   - over_prob_for_gl(gl, probs)) < 1e-12, f'gl={gl}'
        gl = round(gl + 0.25, 2)


def test_p1a_zero_zero_calibration_uses_unified_gl():
    """P1-A 集成: 0-0 校准触发时 over_* 派生字段与 markets 口径一致。"""
    probs = _mk_matrix()
    scores = {'all_probs': copy.deepcopy(probs), 'market_gl': 2.25}
    notes, flags = scal.apply_zero_zero_calibration(
        scores, {}, 2.25, detect_fn=lambda p, c: (True, 0.3, 0.02, 0.5))
    assert flags.get('zero_zero_fix') is True
    calibrated = scores['all_probs']
    assert scores['over_main'] == pytest.approx(
        round(over_prob_for_gl(2.25, calibrated) * 100, 1))
    # 0.25/0.75 盘口按两半注平均: P(>=3) + 0.25*P(==2), 不再是 +0.5*P(==2) 旧口径
    p_ge3 = sum(p for s, p in calibrated.items() if int(s[0]) + int(s[2]) >= 3)
    p_eq2 = sum(p for s, p in calibrated.items() if int(s[0]) + int(s[2]) == 2)
    assert scores['over_main'] == pytest.approx(round((p_ge3 + 0.25 * p_eq2) * 100, 1))


# ---------- P1-B: lam_total 过期传递 ----------

def _spy_hhad(monkeypatch):
    """捕获 run_hhad_pipeline 每次调用的 ctx lam 字段; 返回 (calls, 还原函数)。

    生产路径 = 第一次调用 (λ 冲突影子 A/B 在其后执行)。
    """
    calls = []
    orig = ep.run_hhad_pipeline

    def spy(ctx, **kw):
        calls.append({'lam_total': ctx['lam_total'],
                      'lam_h': ctx['lam_h'], 'lam_a': ctx['lam_a']})
        return orig(ctx, **kw)

    monkeypatch.setattr(ep, 'run_hhad_pipeline', spy)
    return calls


def test_p1b_normal_match_lam_total_consistent(monkeypatch):
    """P1-B 常规回归: 无 λ 冲突场次 lam_total == lam_h + lam_a。"""
    calls = _spy_hhad(monkeypatch)
    ep.predict_match('周六001', make_sp(), runtime=make_runtime())
    assert calls, 'run_hhad_pipeline 未被调用'
    prod = calls[0]
    assert prod['lam_total'] == pytest.approx(prod['lam_h'] + prod['lam_a'])


def test_p1b_lambda_recalib_recomputes_lam_total(monkeypatch):
    """P1-B 复现+修复: λ 冲突重分配后生产路径 lam_total 必须重算。

    修复前: hhad_ctx['lam_total'] 为 fusion 前旧值 (实测 3.127 vs 重分配后 2.0)。
    """
    calls = _spy_hhad(monkeypatch)
    monkeypatch.setattr(fpipe, 'lambda_direction_conflict', lambda *a, **k: True)
    monkeypatch.setattr(fpipe, 'reallocate_lambdas',
                        lambda lh, la, w, d, l: (1.2, 0.8))
    result = ep.predict_match('周六001', make_sp(), runtime=make_runtime())

    assert len(calls) >= 1
    prod = calls[0]
    # 冲突重分配真实发生 (λ 变为 (1.2, 0.8)), 生产路径 lam_total 同步重算
    assert prod['lam_h'] == pytest.approx(1.2)
    assert prod['lam_a'] == pytest.approx(0.8)
    assert prod['lam_total'] == pytest.approx(2.0)
    # 影子路径 (若有) 依旧携带旧 λ 与正确 lam_total, 不受影响
    if len(calls) > 1:
        shadow = calls[1]
        assert shadow['lam_total'] == pytest.approx(shadow['lam_h'] + shadow['lam_a'])
    # 校准 note 落 evidence
    assert any('λ校准' in str(e) for e in result.get('evidence', []))


# ---------- P2-C: 返还率全零 ----------

def test_p2c_rr_all_zero_degrades_without_crash():
    """P2-C 复现+修复: ouzhi 返还率全零 → 不再 ZeroDivisionError, 显式降级。"""
    ctx = _odds_ctx(None, {}, _rr(0.0, 0.0, 0.0, 0.0, 0.0, 0.0))
    r = run_odds_pipeline(ctx)
    assert ctx['v611_flags'].get('market_anchor_degraded') is True
    assert any('返还率数据无效' in n for n in ctx['v611_notes'])
    # 回退默认锚, p1 归一化
    assert (r['ow'], r['od'], r['ol']) == (2.0, 3.2, 3.0)
    assert r['pw5'] is not None and r['pd5'] is not None and r['pl5'] is not None
    assert abs(r['p1_w'] + r['p1_d'] + r['p1_l'] - 1.0) < 1e-9
    assert r['_euro_anchor_src'] == '默认值(⚠️无真实市场锚)'


def test_p2c_rr_latest_none_degrades():
    """P2-C 变体: ouzhi rr latest 键存在值 None → 降级不崩。"""
    ctx = _odds_ctx(None, {}, _rr(None, None, None, 0.0, 0.0, 0.0))
    r = run_odds_pipeline(ctx)
    assert ctx['v611_flags'].get('market_anchor_degraded') is True
    assert r['pw5'] is not None
    assert abs(r['p1_w'] + r['p1_d'] + r['p1_l'] - 1.0) < 1e-9


def test_p2c_rr_valid_path_unchanged():
    """P2-C 回归: 返还率有效路径行为逐位不变 (raw 比率直用, ow=0, 无 Shin)。"""
    ctx = _odds_ctx(None, {}, _rr(2.10, 3.30, 3.70))
    r = run_odds_pipeline(ctx)
    rs = 2.10 + 3.30 + 3.70
    assert r['pw5'] == pytest.approx(2.10 / rs)
    assert r['pd5'] == pytest.approx(3.30 / rs)
    assert r['pl5'] == pytest.approx(3.70 / rs)
    assert (r['ow'], r['od'], r['ol']) == (0, 0, 0)
    assert r['_euro_anchor_src'] == '500.com欧指返还率'
    assert ctx['v611_flags'] == {}


def test_p2c_rr_spread0_bad_init_falls_back_to_latest():
    """P2-C 边界: spread<0.05 用 init, init 全零 → 回退即时赔率而非除零。"""
    ctx = _odds_ctx(None, {}, _rr(2.2, 3.3, 3.3, 0.0, 0.0, 0.0))
    r = run_odds_pipeline(ctx)
    rs = 2.2 + 3.3 + 3.3
    assert r['pw5'] == pytest.approx(2.2 / rs)
    assert r['_euro_anchor_src'] == '500.com欧指返还率'


# ---------- P2-D: 防御缺口 ----------

def test_p2d_b1_had_partial_key_no_keyerror():
    """P2-D B1 复现+修复: HAD 缺键 (只有 'h') → 不再 KeyError 'd'。"""
    ctx = _odds_ctx({'h': 1.8}, {}, {})
    r = run_odds_pipeline(ctx)
    assert ctx['v611_flags'].get('market_anchor_degraded') is True
    assert any('HAD赔率不全' in n for n in ctx['v611_notes'])
    assert r['had_min_idx'] in (0, 1, 2)
    assert abs(r['p1_w'] + r['p1_d'] + r['p1_l'] - 1.0) < 1e-9


def test_p2d_b1_had_partial_with_valid_avg_uses_avg():
    """P2-D B1 组合: HAD 缺键 + avg_odds 有效 → 用 avg 锚, 方向回退 avg 列表。"""
    ctx = _odds_ctx({'h': 1.8}, {'avg_odds': {'w': 1.85, 'd': 3.45, 'l': 4.10}}, {})
    r = run_odds_pipeline(ctx)
    assert ctx['v611_flags'] == {}
    assert (r['ow'], r['od'], r['ol']) == (1.85, 3.45, 4.10)
    assert r['odds'] == pytest.approx(1.85)


def test_p2d_b3_avg_odds_zero_degrades():
    """P2-D B3 复现+修复: avg_odds 全零 → 不再 UnboundLocalError(pw5), 降级默认锚。"""
    ctx = _odds_ctx(None, {'avg_odds': {'w': 0, 'd': 0, 'l': 0}}, {})
    r = run_odds_pipeline(ctx)
    assert ctx['v611_flags'].get('market_anchor_degraded') is True
    assert r['pw5'] is not None
    assert abs(r['p1_w'] + r['p1_d'] + r['p1_l'] - 1.0) < 1e-9


def test_p2d_b3_avg_odds_zero_with_rr_uses_rr():
    """P2-D B3 组合: avg_odds 无效 + ouzhi rr 有效 → 降级到 rr 锚。"""
    ctx = _odds_ctx(None, {'avg_odds': {'w': 0, 'd': 0, 'l': 0}},
                    _rr(2.10, 3.30, 3.70))
    r = run_odds_pipeline(ctx)
    assert ctx['v611_flags'] == {}
    rs = 2.10 + 3.30 + 3.70
    assert r['pw5'] == pytest.approx(2.10 / rs)
    assert r['_euro_anchor_src'] == '500.com欧指返还率'


def test_p2d_b4_nonrr_latest_none_falls_to_init():
    """P2-D B4 复现+修复: non-rr latest_w 键存在值 None → 不再 TypeError, 回退初赔AJAX。"""
    ctx = _odds_ctx(
        None, {},
        {'is_return_rate': False, 'latest_w': None, 'latest_d': 3.45, 'latest_l': 4.10,
         'init_w': 1.9, 'init_d': 3.4, 'init_l': 4.0, 'change_w': 0.0},
        init_ouzhi={'avg_initial': [1.85, 3.50, 4.10], 'avg_instant': [1.80, 3.50, 4.20]})
    r = run_odds_pipeline(ctx)
    assert (r['ow'], r['od'], r['ol']) == (1.80, 3.50, 4.20)
    assert r['_euro_anchor_src'] == '初赔AJAX平均欧指'


def test_p2d_avg_valid_path_unchanged():
    """P2-D 回归: avg_odds 有效路径行为逐位不变。"""
    ctx = _odds_ctx({'h': 1.80, 'd': 3.50, 'a': 4.20},
                    {'avg_odds': {'w': 1.85, 'd': 3.45, 'l': 4.10},
                     'form_home': 'WWDLW', 'form_away': 'LWDWL'},
                    _rr(1.85, 3.45, 4.10, rr=False),
                    init_ouzhi={'avg_initial': [1.85, 3.50, 4.10],
                                'avg_instant': [1.80, 3.50, 4.20]})
    r = run_odds_pipeline(ctx)
    assert (r['ow'], r['od'], r['ol']) == (1.85, 3.45, 4.10)
    assert r['_euro_anchor_src'] == 'shuju页平均欧指'
    assert ctx['v611_flags'] == {}
    assert abs(r['p1_w'] + r['p1_d'] + r['p1_l'] - 1.0) < 1e-9


def test_p2d_no_anchor_default_flag():
    """P2-D 边界: 全部锚缺失 → 默认锚 + market_anchor_degraded。"""
    ctx = _odds_ctx(None, {}, {}, init_ouzhi=None)
    r = run_odds_pipeline(ctx)
    assert ctx['v611_flags'].get('market_anchor_degraded') is True
    assert r['_euro_anchor_src'] == '默认值(⚠️无真实市场锚)'
    assert abs(r['p1_w'] + r['p1_d'] + r['p1_l'] - 1.0) < 1e-9

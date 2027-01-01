"""泊松实现审计修复的回归测试 (2027-01-01)。

覆盖 POISSON_AUDIT_20270101.md 中的 P1-P6 修复点:
- P1 大小球 0.25/0.75 机构线口径 (engine.markets.over_prob_for_gl)
- P2 DC tau 下限截断 + λ 入口防护 (engine.matrix.compute_dc_matrix)
- P3 hhad_same_source 与 bivariate_poisson 解耦 (engine.markets.compute_scores)
- P4 skellam 极端 λ 数值稳定 (engine.math.skellam_pmf)
- P5 bayes_had rho 符号语义 (行为回归)
- P6 poisson lgamma 统一 + bp_matrix 死代码清理 (行为回归)

每个修复点均包含: 旧行为复现 → 修复效果 → 常规范围行为不变 (回归)。
"""
import math
import types

import pytest

from engine.math import negbin_pmf, poisson, skellam_pmf
from engine.matrix import LEAGUE_RHO_PARAM, compute_dc_matrix
from engine.markets import compute_scores, over_prob_for_gl
from engine.bayes_had import poisson_pmf, score_matrix, matrix_to_had
from model_upgrades import bp_matrix


# ----------------------------------------------------------------
# 参考实现 (修复前的原逻辑, 用于回归对照)
# ----------------------------------------------------------------

def poisson_old(k, lam):
    if k < 0:
        return 0.0
    if lam <= 0:
        return 1.0 if k == 0 else 0.0
    return math.exp(-lam) * (lam ** k) / math.factorial(k)


def skellam_pmf_old(k, lam_h, lam_a):
    """旧版 skellam (静默 except 版) — 仅用于常规 λ 回归对照"""
    if lam_h <= 0 or lam_a <= 0:
        if lam_h <= 0 and lam_a <= 0:
            return 1.0 if k == 0 else 0.0
        lam_pos = lam_h if lam_h > 0 else lam_a
        return poisson_old(-k if lam_h <= 0 else k, lam_pos)
    n = abs(k)
    x = 2.0 * math.sqrt(lam_h * lam_a)
    # 旧版内联 _iv 级数
    if x < 0:
        return 0.0
    if x == 0:
        return (math.exp(-(lam_h + lam_a) + (k / 2.0) * math.log(lam_h / lam_a))
                if n == 0 else 0.0)
    half_x = x / 2.0
    term = (half_x ** n) / math.exp(math.lgamma(n + 1))
    result = term
    for m in range(1, 30):
        term *= (half_x * half_x) / (m * (m + n))
        result += term
        if abs(term) < 1e-15:
            break
    log_base = -(lam_h + lam_a) + (k / 2.0) * math.log(lam_h / lam_a)
    return math.exp(log_base) * result


def skellam_reference(k, lam_h, lam_a, jmax=120):
    """独立泊松差卷积参考: P(D=k) = Σ_j P_H(j+k)·P_A(j)"""
    s = 0.0
    for j in range(0, jmax):
        ph = poisson(j + k, lam_h)
        pa = poisson(j, lam_a)
        if ph > 0 and pa > 0:
            s += ph * pa
    return s


def over_prob_old(gl, probs):
    """修复前的 over_prob (嵌套版, 提升为纯函数便于对照)"""
    int_part = int(gl)
    frac = round(gl - int_part, 2)

    def tg(s):
        return int(s[0]) + int(s[2])

    if frac == 0.5:
        return sum(p for s, p in probs.items() if tg(s) >= int_part + 1)
    elif frac == 0.0:
        return sum(p for s, p in probs.items() if tg(s) >= int_part + 1)
    elif frac == 0.25:
        full = sum(p for s, p in probs.items() if tg(s) >= int_part + 1)
        half = sum(p for s, p in probs.items() if tg(s) == int_part)
        return full + half * 0.5
    elif frac == 0.75:
        full = sum(p for s, p in probs.items() if tg(s) >= int_part + 2)
        half = sum(p for s, p in probs.items() if tg(s) == int_part + 1)
        return full + half * 0.5
    return sum(p for s, p in probs.items() if tg(s) >= int_part + 1)


def _score_probs(lam_h=1.4, lam_a=1.3, max_goals=9):
    """独立泊松截断比分矩阵 (与 compute_dc_matrix(use_negbin=False, use_dc=False) 同构)"""
    probs = {}
    for i in range(max_goals + 1):
        for j in range(max_goals + 1):
            probs[f"{i}-{j}"] = poisson_old(i, lam_h) * poisson_old(j, lam_a)
    total = sum(probs.values())
    return {k: v / total for k, v in probs.items()}


def _total_dist(probs):
    dist = {}
    for s, p in probs.items():
        t = int(s[0]) + int(s[2])
        dist[t] = dist.get(t, 0.0) + p
    return dist


# ----------------------------------------------------------------
# P6: poisson lgamma 统一
# ----------------------------------------------------------------

class TestPoissonLgamma:
    def test_matches_factorial_reference(self):
        """常规范围与旧 factorial 实现一致 (相对误差 < 1e-12)"""
        worst = 0.0
        for lam in (0.1, 0.5, 1.3, 2.7, 5.0, 8.0):
            for k in range(0, 11):
                a, b = poisson(k, lam), poisson_old(k, lam)
                if b > 0:
                    worst = max(worst, abs(a - b) / b)
        assert worst < 1e-12

    def test_edges(self):
        assert poisson(-1, 2.0) == 0.0
        assert poisson(0, 0.0) == 1.0
        assert poisson(1, 0.0) == 0.0
        assert poisson(0, -3.0) == 1.0

    def test_mass_normalized(self):
        for lam in (0.5, 2.7, 6.0):
            assert abs(sum(poisson(k, lam) for k in range(200)) - 1.0) < 1e-9

    def test_bayes_had_pmf_same(self):
        for lam in (0.8, 2.5, 5.0):
            for k in range(0, 11):
                assert abs(poisson_pmf(k, lam) - poisson_old(k, lam)) < 1e-12 * max(poisson_old(k, lam), 1e-300)


# ----------------------------------------------------------------
# P4: skellam 数值稳定
# ----------------------------------------------------------------

class TestSkellam:
    @pytest.mark.parametrize("lam_h,lam_a", [(2.7, 1.3), (5.0, 0.5), (1.0, 1.0), (3.2, 2.9)])
    def test_matches_reference_normal_range(self, lam_h, lam_a):
        """常规 λ: 与卷积参考一致 (消除静默 except 后行为不变)"""
        for k in range(-8, 9):
            assert skellam_pmf(k, lam_h, lam_a) == pytest.approx(
                skellam_reference(k, lam_h, lam_a), rel=1e-9, abs=1e-12)

    @pytest.mark.parametrize("lam_h,lam_a", [(2.7, 1.3), (5.0, 0.5)])
    def test_matches_old_implementation(self, lam_h, lam_a):
        """常规 λ: 与旧实现逐位一致 (回归保障)"""
        for k in range(-10, 11):
            assert skellam_pmf(k, lam_h, lam_a) == pytest.approx(
                skellam_pmf_old(k, lam_h, lam_a), rel=1e-10, abs=1e-15)

    def test_extreme_lambda_no_underflow(self):
        """λ=(400,400): 旧实现返回 0.0 (e^-800 下溢), 新实现给出正确渐近值"""
        old = skellam_pmf_old(0, 400.0, 400.0)
        new = skellam_pmf(0, 400.0, 400.0)
        assert old == 0.0  # 复现旧 bug
        # 渐近: e^{-800}·I_0(800) = e^{-0.5·ln(2π·800)} ≈ 1.41e-2
        assert 5e-3 < new < 1e-1
        log_expect = -800.0 + 800.0 - 0.5 * math.log(2.0 * math.pi * 800.0)
        assert new == pytest.approx(math.exp(log_expect), rel=0.05)

    def test_extreme_lambda_monotone_decay(self):
        """极端 λ 下形状仍正确: |k| 越大概率越小"""
        p0 = skellam_pmf(0, 400.0, 400.0)
        p5 = skellam_pmf(5, 400.0, 400.0)
        p20 = skellam_pmf(20, 400.0, 400.0)
        assert p0 > p5 > p20 > 0.0

    def test_zero_lambda_edges(self):
        assert skellam_pmf(0, 0.0, 0.0) == 1.0
        assert skellam_pmf(1, 0.0, 0.0) == 0.0
        # 主队 λ=0: 净胜 k = -客队进球
        assert skellam_pmf(-2, 0.0, 2.0) == pytest.approx(poisson(2, 2.0), rel=1e-12)
        assert skellam_pmf(2, 2.0, 0.0) == pytest.approx(poisson(2, 2.0), rel=1e-12)
        assert skellam_pmf(3, 0.0, 2.0) == 0.0

    def test_normalization(self):
        for lh, la in ((2.7, 1.3), (5.0, 0.5), (4.0, 4.0)):
            # ±150 覆盖 Skellam 多项式型尾部的截断误差 < 1e-12
            assert abs(sum(skellam_pmf(k, lh, la) for k in range(-150, 151)) - 1.0) < 1e-7


# ----------------------------------------------------------------
# P2: DC tau 截断 + λ 入口防护
# ----------------------------------------------------------------

class TestDcTauClamp:
    def test_normal_range_unchanged(self):
        """常规 λ/rho: 修复后与旧实现完全一致 (截断不生效)"""
        for lh, la in ((2.7, 1.3), (1.0, 1.0), (3.5, 0.9)):
            probs_new, margin_new = compute_dc_matrix(lh, la, use_negbin=False, use_dc=True)
            # 旧逻辑内联重算
            probs_old = _score_probs(lh, la)
            rho_factor = max(0.5, min(1.5, 1.5 - (lh + la) / 2.5))
            rho = -0.05 * rho_factor
            diff = abs(lh - la)
            if diff < 0.15:
                rho *= 2.0
            elif diff < 0.30:
                rho *= 1.5
            rho = max(-0.15, min(-0.01, rho))
            probs_old['0-0'] *= (1 - lh * la * rho)
            probs_old['1-0'] *= (1 + la * rho)
            probs_old['0-1'] *= (1 + lh * rho)
            probs_old['1-1'] *= (1 - rho)
            tp = sum(probs_old.values())
            probs_old = {k: v / tp for k, v in probs_old.items()}
            for key in probs_old:
                assert probs_new[key] == pytest.approx(probs_old[key], abs=1e-12)

    def test_tau_clamp_prevents_negative_prob(self):
        """league rho=-0.20 + λ主≈λ客≈5.5: 旧实现 0-1 格 tau=1+5.5·(-0.2)=-0.1 为负;
        修复后全格 >= 0 且归一"""
        key = '_AUDIT_TEST_LEAGUE'
        LEAGUE_RHO_PARAM[key] = -0.20
        try:
            lh, la = 5.5, 5.4
            # 确认该场景确实会触发 tau<0 (问题复现)
            from engine.stats import dynamic_dc_rho
            rho = dynamic_dc_rho(lh, la, league_rho=LEAGUE_RHO_PARAM[key])
            assert rho == pytest.approx(-0.20)
            assert 1.0 + lh * rho < 0.0

            probs, margin = compute_dc_matrix(lh, la, use_negbin=False, use_dc=True, league=key)
            assert min(probs.values()) >= 0.0
            assert sum(probs.values()) == pytest.approx(1.0, abs=1e-9)
            # 所有格有限
            assert all(math.isfinite(v) for v in probs.values())
        finally:
            LEAGUE_RHO_PARAM.pop(key, None)

    def test_lambda_input_guard(self):
        """负 λ / NaN / None 等非法输入不崩溃, 退化为全质量在 0-0"""
        for bad in ((-1.0, 1.0), (float('nan'), 1.0), (1.0, float('inf')), ('x', 1.0)):
            probs, margin = compute_dc_matrix(bad[0], bad[1], use_negbin=False, use_dc=True)
            assert all(math.isfinite(v) for v in probs.values())
            assert sum(probs.values()) == pytest.approx(1.0, abs=1e-9)
            assert min(probs.values()) >= 0.0
            assert abs(sum(margin.values()) - 1.0) < 1e-9

    def test_negbin_path_unchanged(self):
        """use_negbin=True 常规 λ 回归: 与旧实现一致"""
        lh, la = 2.7, 1.3
        r_param = max(6.0, min(14.0, 10.0 + (lh + la - 2.5) * 1.5))
        probs_new, _ = compute_dc_matrix(lh, la, use_negbin=True, use_dc=False)
        ref = {}
        for i in range(10):
            for j in range(10):
                ref[f"{i}-{j}"] = negbin_pmf(i, lh, r=r_param) * negbin_pmf(j, la, r=r_param)
        tp = sum(ref.values())
        ref = {k: v / tp for k, v in ref.items()}
        for k in ref:
            assert probs_new[k] == pytest.approx(ref[k], abs=1e-12)


# ----------------------------------------------------------------
# P1: 大小球 0.25/0.75 机构线口径
# ----------------------------------------------------------------

class TestOverProbQuarterLines:
    _probs = _score_probs(1.4, 1.3)
    _dist = _total_dist(_probs)

    def _expected(self, gl):
        q = self._dist
        p_ge = lambda n: sum(q[t] for t in q if t >= n)
        p_eq = lambda n: q.get(n, 0.0)
        int_part = int(gl)
        frac = round(gl - int_part, 2)
        if frac == 0.25:
            # 两半注 (n 整数盘 / n+0.5 半球盘) 平均, 推球计半胜
            return 0.5 * (p_ge(int_part + 1) + 0.5 * p_eq(int_part)) + 0.5 * p_ge(int_part + 1)
        if frac == 0.75:
            # 两半注 (n+0.5 半球盘 / n+1 整数盘) 平均, 推球计半胜
            return 0.5 * p_ge(int_part + 1) + 0.5 * (p_ge(int_part + 2) + 0.5 * p_eq(int_part + 1))
        if frac == 0.5:
            return p_ge(int_part + 1)
        if frac == 0.0:
            return p_ge(int_part + 1)
        raise ValueError(gl)

    @pytest.mark.parametrize("gl", [2.25, 2.75, 3.25, 3.75, 1.25])
    def test_quarter_lines_match_two_half_stake_average(self, gl):
        assert over_prob_for_gl(gl, self._probs) == pytest.approx(self._expected(gl), abs=1e-12)

    @pytest.mark.parametrize("gl", [2.5, 3.0, 2.0, 3.5])
    def test_half_and_integer_lines_unchanged(self, gl):
        """0.5/整数盘行为与旧实现一致"""
        assert over_prob_for_gl(gl, self._probs) == pytest.approx(over_prob_old(gl, self._probs), abs=1e-12)

    def test_quarter_line_fix_direction(self):
        """复现并确认修复方向: 0.25 线旧值高估, 0.75 线旧值低估"""
        old_225 = over_prob_old(2.25, self._probs)
        new_225 = over_prob_for_gl(2.25, self._probs)
        assert new_225 < old_225
        assert new_225 == pytest.approx(old_225 - 0.25 * self._dist.get(2, 0.0), abs=1e-12)

        old_275 = over_prob_old(2.75, self._probs)
        new_275 = over_prob_for_gl(2.75, self._probs)
        q = self._dist
        p_ge = lambda n: sum(q[t] for t in q if t >= n)
        assert new_275 > old_275
        assert new_275 == pytest.approx(old_275 + 0.5 * p_ge(3) - 0.5 * p_ge(4) - 0.25 * q.get(3, 0.0), abs=1e-12)

    def test_result_in_valid_range(self):
        for gl in (1.25, 1.5, 1.75, 2.25, 2.5, 2.75, 3.0, 3.25, 3.5):
            v = over_prob_for_gl(gl, self._probs)
            assert 0.0 <= v <= 1.0

    def test_compute_scores_quarter_lines_consistent(self):
        """compute_scores 输出的 over_ml/over_mh (市场±0.25) 与新口径一致"""
        res = compute_scores(1.4, 1.3, goal_line=None, market_goal_line=3.0,
                             use_dc=True, mu=None, upgrades=None)
        probs = res['all_probs']
        assert res['over_ml'] == pytest.approx(round(over_prob_for_gl(2.75, probs) * 100, 1), abs=0.05)
        assert res['over_mh'] == pytest.approx(round(over_prob_for_gl(3.25, probs) * 100, 1), abs=0.05)
        assert res['over_main'] == pytest.approx(round(over_prob_for_gl(3.0, probs) * 100, 1), abs=0.05)


# ----------------------------------------------------------------
# P3: hhad_same_source 解耦
# ----------------------------------------------------------------

class _BpGuard:
    """mu 替身: bivariate_poisson 关闭时 bp_matrix 不应被调用"""

    def bp_matrix(self, *a, **kw):
        raise AssertionError('bivariate_poisson 关闭时不应调用 bp_matrix')


class TestHhadSameSourceDecoupled:
    LH, LA, GL = 2.7, 1.3, -1  # 让球盘口

    def _hhad_from_matrix(self, probs, gl):
        w = sum(p for s, p in probs.items() if (int(s.split('-')[0]) - int(s.split('-')[1])) + gl > 0)
        d = sum(p for s, p in probs.items() if (int(s.split('-')[0]) - int(s.split('-')[1])) + gl == 0)
        l = sum(p for s, p in probs.items() if (int(s.split('-')[0]) - int(s.split('-')[1])) + gl < 0)
        return [round(x * 100, 1) for x in (w, d, l)]

    def test_same_source_alone_now_effective(self):
        """单开 hhad_same_source (无 bivariate_poisson): HHAD 取自比分矩阵"""
        res = compute_scores(self.LH, self.LA, goal_line=self.GL,
                             mu=_BpGuard(), upgrades={'hhad_same_source': True})
        assert res['hhad_wdl'] == self._hhad_from_matrix(res['all_probs'], self.GL)

    def test_old_double_switch_still_works(self):
        """双开关同开 (生产现状): 行为不变"""
        res = compute_scores(self.LH, self.LA, goal_line=self.GL,
                             mu=_BpGuard(), upgrades={'hhad_same_source': True,
                                                      'bivariate_poisson': True})
        assert res['hhad_wdl'] == self._hhad_from_matrix(res['all_probs'], self.GL)

    def test_switch_off_falls_back_to_skellam(self):
        """开关全关: 回退 Skellam margin (与矩阵口径不同, 存在可测差异)"""
        res = compute_scores(self.LH, self.LA, goal_line=self.GL,
                             mu=None, upgrades={})
        probs, margin = compute_dc_matrix(self.LH, self.LA, use_negbin=False, use_dc=True)
        w = sum(v for k, v in margin.items() if k + self.GL > 0)
        d = sum(v for k, v in margin.items() if k + self.GL == 0)
        l = sum(v for k, v in margin.items() if k + self.GL < 0)
        assert res['hhad_wdl'] == [round(w * 100, 1), round(d * 100, 1), round(l * 100, 1)]
        # 且与矩阵同源结果确实不同 (口径差异真实存在)
        assert res['hhad_wdl'] != self._hhad_from_matrix(res['all_probs'], self.GL)

    def test_goal_line_none_still_none(self):
        res = compute_scores(self.LH, self.LA, goal_line=None,
                             mu=_BpGuard(), upgrades={'hhad_same_source': True})
        assert res['hhad_wdl'] is None


# ----------------------------------------------------------------
# P5/P6: bayes_had 与 bp_matrix 回归
# ----------------------------------------------------------------

class TestBayesHadRegression:
    def test_score_matrix_matches_reference(self):
        """tau 公式与归一化行为不变"""
        lh, la, rho, mg = 2.2, 1.6, -0.05, 8
        mat = score_matrix(lh, la, rho, max_goals=mg)
        ph = [poisson_old(i, lh) for i in range(mg + 1)]
        pa = [poisson_old(j, la) for j in range(mg + 1)]
        ref = [[0.0] * (mg + 1) for _ in range(mg + 1)]
        for i in range(mg + 1):
            for j in range(mg + 1):
                tau = 1.0
                if i == 0 and j == 0:
                    tau = 1.0 - lh * la * rho
                elif i == 0 and j == 1:
                    tau = 1.0 + lh * rho
                elif i == 1 and j == 0:
                    tau = 1.0 + la * rho
                elif i == 1 and j == 1:
                    tau = 1.0 - rho
                ref[i][j] = ph[i] * pa[j] * max(tau, 1e-9)
        tp = sum(sum(r) for r in ref)
        for i in range(mg + 1):
            for j in range(mg + 1):
                assert mat[i][j] == pytest.approx(ref[i][j] / tp, abs=1e-12)
        assert sum(sum(r) for r in mat) == pytest.approx(1.0, abs=1e-9)

    def test_negative_rho_boosts_draws(self):
        """标准 DC 符号语义: rho<0 抬高平局 (docstring 修正后的正确方向)"""
        base = matrix_to_had(score_matrix(2.2, 1.6, 0.0, max_goals=8))
        boosted = matrix_to_had(score_matrix(2.2, 1.6, -0.05, max_goals=8))
        assert boosted[1] > base[1]

    def test_tau_clamp_guard_kept(self):
        """极端 rho 正值时 tau 仍有 max(tau,1e-9) 保护, 不产生负概率"""
        mat = score_matrix(5.0, 5.0, 0.15, max_goals=8)
        assert min(min(r) for r in mat) >= 0.0


class TestBpMatrixRegression:
    def test_sum_and_diag_boost(self):
        bp = bp_matrix(2.7, 1.3, rho=0.12, max_goals=9)
        assert sum(bp.values()) == pytest.approx(1.0, abs=1e-9)
        diag = sum(p for (x, y), p in bp.items() if x == y)
        ind_diag = sum(poisson_old(i, 2.7) * poisson_old(i, 1.3) for i in range(10))
        assert diag > ind_diag  # 共同冲击抬对角
        assert diag == pytest.approx(0.1716, abs=0.005)  # 审计时锚点值

    def test_matches_factorial_reference(self):
        """lgamma 化后与旧 factorial 实现逐格一致"""
        lh, la, rho, mg = 2.7, 1.3, 0.12, 9
        lam3 = max(0.0, rho * min(lh, la))
        l1, l2 = max(1e-6, lh - lam3), max(1e-6, la - lam3)

        def pois_old(k, lam):
            return math.exp(-lam) * lam ** k / math.factorial(k)

        ref = {}
        for x in range(mg + 1):
            for y in range(mg + 1):
                p = sum(pois_old(x - k, l1) * pois_old(y - k, l2) * pois_old(k, lam3)
                        for k in range(min(x, y) + 1))
                ref[(x, y)] = p
        s = sum(ref.values())
        bp = bp_matrix(lh, la, rho=rho, max_goals=mg)
        for key in ref:
            assert bp[key] == pytest.approx(ref[key] / s, abs=1e-12)


if __name__ == '__main__':
    pytest.main([__file__, '-v'])

"""engine.markets — 市场概率计算（比分/半全场/总进球）

从 v215_e2e.py 迁入，行为完全一致。
运行时依赖（_MU/UPGRADES/校准数据）通过可选参数注入，缺省时跳过对应校准块。
"""
from __future__ import annotations

import math
import re

from .math import negbin_pmf, shin_method
from .matrix import LEAGUE_HT_RATIO, LEAGUE_R_N, LEAGUE_R_PARAM, LEAGUE_RHO_PARAM, compute_dc_matrix
from .stats import dynamic_dc_rho


def compute_scores(lam_h, lam_a, goal_line=0, market_goal_line=None, top_n=5,
                   use_dc=True, league=None, mu=None, upgrades=None):
    """泊松比分矩阵 — 动态多盘口概率 + 按盘口方向过滤的比分推荐"""
    probs, margin_probs = compute_dc_matrix(
        lam_h, lam_a, use_negbin=True, use_dc=use_dc, league=league, mu=mu, upgrades=upgrades)

    sorted_all = sorted(probs.items(), key=lambda x: x[1], reverse=True)

    def total_goals(s):
        return int(s[0]) + int(s[2])

    w = sum(p for s, p in probs.items() if int(s[0]) > int(s[2]))
    d = sum(p for s, p in probs.items() if int(s[0]) == int(s[2]))
    l = sum(p for s, p in probs.items() if int(s[0]) < int(s[2]))

    def over_prob(gl):
        int_part = int(gl)
        frac = round(gl - int_part, 2)
        if frac == 0.5:
            return sum(p for s, p in probs.items() if total_goals(s) >= int_part + 1)
        elif frac == 0.0:
            return sum(p for s, p in probs.items() if total_goals(s) >= int_part + 1)
        elif frac == 0.25:
            full = sum(p for s, p in probs.items() if total_goals(s) >= int_part + 1)
            half = sum(p for s, p in probs.items() if total_goals(s) == int_part)
            return full + half * 0.5
        elif frac == 0.75:
            full = sum(p for s, p in probs.items() if total_goals(s) >= int_part + 2)
            half = sum(p for s, p in probs.items() if total_goals(s) == int_part + 1)
            return full + half * 0.5
        return sum(p for s, p in probs.items() if total_goals(s) >= int_part + 1)

    if market_goal_line is not None:
        market_goal_line = round(float(market_goal_line), 2)
        gl_low = round(market_goal_line - 0.5, 2)
        gl_ml = round(market_goal_line - 0.25, 2)
        gl_main = round(market_goal_line, 2)
        gl_mh = round(market_goal_line + 0.25, 2)
        gl_high = round(market_goal_line + 0.5, 2)

        over_main = over_prob(gl_main)
        over_high = over_prob(gl_high)
        main_dir = '大' if over_main > 0.5 else '小'
        high_dir = '大' if over_high > 0.5 else '小'
    else:
        # 盘口未知: 大小球维度不参与计算, 派生字段一律 None (禁止用 2.5 占位)
        gl_low = gl_ml = gl_main = gl_mh = gl_high = None
        over_main = over_high = None
        main_dir = high_dir = None

    top3_filtered = sorted_all[:top_n]
    high_top3 = sorted_all[:top_n]

    hw = sum(v for k, v in margin_probs.items() if k + goal_line > 0)
    hd = sum(v for k, v in margin_probs.items() if k + goal_line == 0)
    hl = sum(v for k, v in margin_probs.items() if k + goal_line < 0)

    if mu and (upgrades or {}).get('hhad_same_source') and (upgrades or {}).get('bivariate_poisson'):
        try:
            hw = sum(p for s, p in probs.items()
                     if (int(s.split('-')[0]) - int(s.split('-')[1])) + goal_line > 0)
            hd = sum(p for s, p in probs.items()
                     if (int(s.split('-')[0]) - int(s.split('-')[1])) + goal_line == 0)
            hl = sum(p for s, p in probs.items()
                     if (int(s.split('-')[0]) - int(s.split('-')[1])) + goal_line < 0)
        except Exception:
            pass

    def fmt_gl(gl):
        int_part = int(gl)
        frac = round(gl - int_part, 2)
        if frac == 0.75:
            return f"{int_part}.5/{int_part+1}"
        elif frac == 0.25:
            return f"{int_part}/{int_part}.5"
        elif frac == 0.0:
            return f"{int_part}"
        else:
            return f"{gl}"

    def _pct(gl):
        return round(over_prob(gl) * 100, 1) if gl is not None else None

    def _gls(gl):
        return fmt_gl(gl) if gl is not None else None

    return {
        'top5_raw': [[s, round(p * 100, 1)] for s, p in sorted_all[:top_n]],
        'top3_filtered': [[s, round(p * 100, 1)] for s, p in top3_filtered[:3]],
        'high_top3': [[s, round(p * 100, 1)] for s, p in high_top3[:3]],
        'poisson_wdl': [round(w * 100, 1), round(d * 100, 1), round(l * 100, 1)],
        'all_probs': dict(probs),
        'market_gl': gl_main,
        'market_gl_str': _gls(gl_main),
        'over_low': _pct(gl_low),
        'over_ml': _pct(gl_ml),
        'over_main': _pct(gl_main),
        'over_mh': _pct(gl_mh),
        'over_high': _pct(gl_high),
        'gl_low_str': _gls(gl_low),
        'gl_ml_str': _gls(gl_ml),
        'gl_main_str': _gls(gl_main),
        'gl_mh_str': _gls(gl_mh),
        'gl_high_str': _gls(gl_high),
        'main_dir': main_dir,
        'high_dir': high_dir,
        'hhad_wdl': [round(hw * 100, 1), round(hd * 100, 1), round(hl * 100, 1)],
    }


def compute_half_full(lam_h, lam_a, fused_wdl=None, league=None):
    """半全场胜平负概率计算"""
    ht_ratio = LEAGUE_HT_RATIO.get(league, 0.45) if league else 0.45
    _league_rho = LEAGUE_RHO_PARAM.get(league)  # P-B: None 时走原启发式 (零变化)
    lam_h_half = lam_h * ht_ratio
    lam_a_half = lam_a * ht_ratio
    lam_h_second = lam_h * (1.0 - ht_ratio)
    lam_a_second = lam_a * (1.0 - ht_ratio)

    total_lam = lam_h + lam_a
    r_base = LEAGUE_R_PARAM.get(league, 0)
    if r_base <= 0:
        r_base = max(6.0, min(14.0, 10.0 + (total_lam - 2.5) * 1.5))
    r_half = min(20.0, r_base * 1.3)
    r_second = min(20.0, r_base * 1.1)

    ht_probs = {}
    for i in range(8):
        for j in range(8):
            ht_probs[(i, j)] = negbin_pmf(i, lam_h_half, r=r_half) * negbin_pmf(j, lam_a_half, r=r_half)

    sh_probs_base = {}
    for i in range(8):
        for j in range(8):
            sh_probs_base[(i, j)] = negbin_pmf(i, lam_h_second, r=r_second) * negbin_pmf(j, lam_a_second, r=r_second)

    for probs, lh, la in ((ht_probs, lam_h_half, lam_a_half),
                           (sh_probs_base, lam_h_second, lam_a_second)):
        rho = dynamic_dc_rho(lh, la, league_rho=_league_rho)
        if (0, 0) in probs:
            probs[(0, 0)] *= (1 - lh * la * rho)
            probs[(1, 0)] *= (1 + la * rho)
            probs[(0, 1)] *= (1 + lh * rho)
            probs[(1, 1)] *= (1 - rho)

    ht_total = sum(ht_probs.values())
    sh_total = sum(sh_probs_base.values())
    for k in ht_probs:
        ht_probs[k] /= ht_total
    for k in sh_probs_base:
        sh_probs_base[k] /= sh_total

    _HTL_HIGH_PROB_THRESHOLD = 0.001

    combos = {
        '胜胜': 0, '胜平': 0, '胜负': 0,
        '平胜': 0, '平平': 0, '平负': 0,
        '负胜': 0, '负平': 0, '负负': 0,
    }

    for (ht_h, ht_a), ht_p in ht_probs.items():
        if ht_p < 1e-9:
            continue
        if ht_h > ht_a:
            ht_result = '胜'
        elif ht_h == ht_a:
            ht_result = '平'
        else:
            ht_result = '负'

        if ht_h != ht_a and ht_p >= _HTL_HIGH_PROB_THRESHOLD:
            if ht_h > ht_a:
                l_lead_h = 0.90
                l_trail_a = 1.10
            else:
                l_lead_a = 0.90
                l_trail_h = 1.10

            if ht_h > ht_a:
                adj_sh_h = lam_h_second * l_lead_h
                adj_sh_a = lam_a_second * l_trail_a
            else:
                adj_sh_h = lam_h_second * l_trail_h
                adj_sh_a = lam_a_second * l_lead_a

            sh_probs = {}
            for i in range(8):
                for j in range(8):
                    sh_probs[(i, j)] = negbin_pmf(i, adj_sh_h, r=r_second) * negbin_pmf(j, adj_sh_a, r=r_second)
            rho = dynamic_dc_rho(adj_sh_h, adj_sh_a, league_rho=_league_rho)
            if (0, 0) in sh_probs:
                sh_probs[(0, 0)] *= (1 - adj_sh_h * adj_sh_a * rho)
                sh_probs[(1, 0)] *= (1 + adj_sh_a * rho)
                sh_probs[(0, 1)] *= (1 + adj_sh_h * rho)
                sh_probs[(1, 1)] *= (1 - rho)
            sh_total = sum(sh_probs.values())
            if sh_total > 0:
                for k in sh_probs:
                    sh_probs[k] /= sh_total
        else:
            sh_probs = sh_probs_base

        for (sh_h, sh_a), sh_p in sh_probs.items():
            if sh_p < 1e-9:
                continue
            ft_h = ht_h + sh_h
            ft_a = ht_a + sh_a
            if ft_h > ft_a:
                ft_result = '胜'
            elif ft_h == ft_a:
                ft_result = '平'
            else:
                ft_result = '负'
            combo_key = f"{ht_result}{ft_result}"
            combos[combo_key] += ht_p * sh_p

    if fused_wdl and len(fused_wdl) == 3 and sum(fused_wdl) > 0.5:
        model_ft = {'胜': 0.0, '平': 0.0, '负': 0.0}
        for (ht_h, ht_a), ht_p in ht_probs.items():
            if ht_p < 1e-9:
                continue
            if ht_h != ht_a and ht_p >= _HTL_HIGH_PROB_THRESHOLD:
                if ht_h > ht_a:
                    adj_sh_h = lam_h_second * 0.90
                    adj_sh_a = lam_a_second * 1.10
                else:
                    adj_sh_h = lam_h_second * 1.10
                    adj_sh_a = lam_a_second * 0.90
                sh_probs = {}
                for i in range(8):
                    for j in range(8):
                        sh_probs[(i, j)] = negbin_pmf(i, adj_sh_h, r=r_second) * negbin_pmf(j, adj_sh_a, r=r_second)
                rho = dynamic_dc_rho(adj_sh_h, adj_sh_a, league_rho=_league_rho)
                if (0, 0) in sh_probs:
                    sh_probs[(0, 0)] *= (1 - adj_sh_h * adj_sh_a * rho)
                if (1, 0) in sh_probs:
                    sh_probs[(1, 0)] *= (1 + adj_sh_a * rho)
                if (0, 1) in sh_probs:
                    sh_probs[(0, 1)] *= (1 + adj_sh_h * rho)
                if (1, 1) in sh_probs:
                    sh_probs[(1, 1)] *= (1 - rho)
                sh_total = sum(sh_probs.values())
                if sh_total > 0:
                    for k in sh_probs:
                        sh_probs[k] /= sh_total
            else:
                sh_probs = sh_probs_base

            for (sh_h, sh_a), sh_p in sh_probs.items():
                if sh_p < 1e-9:
                    continue
                ft_h, ft_a = ht_h + sh_h, ht_a + sh_a
                r = '胜' if ft_h > ft_a else ('平' if ft_h == ft_a else '负')
                model_ft[r] += ht_p * sh_p

        fw = {'胜': fused_wdl[0], '平': fused_wdl[1], '负': fused_wdl[2]}
        for key in combos:
            ft_r = key[1]
            mp = model_ft.get(ft_r, 0)
            if mp > 0.01:
                w = max(0.5, min(2.0, fw[ft_r] / mp))
                combos[key] *= w
        total_c = sum(combos.values())
        if total_c > 0:
            for key in combos:
                combos[key] /= total_c

    sorted_combos = sorted(combos.items(), key=lambda x: x[1], reverse=True)
    top1 = sorted_combos[0]

    return {
        'top3': ' '.join(f"{k}:{p * 100:.1f}" for k, p in sorted_combos[:3]),
        'main': f"{top1[0]}({top1[1] * 100:.1f}%)",
        'lam_half': f"{lam_h_half:.1f}/{lam_a_half:.1f}",
        'probs': dict(combos),
    }


def compute_total_goals(lam_h, lam_a, ttg_odds=None, league=None, xg_cv_quality=None,
                        mu=None, upgrades=None, pools_calib=None,
                        over_under_calib=None, league_patterns_calib=None):
    """总进球数概率计算"""
    dc_probs, _ = compute_dc_matrix(
        lam_h, lam_a, use_negbin=True, use_dc=True, league=league, mu=mu, upgrades=upgrades)

    goals_probs = {f"{k}球": 0.0 for k in range(7)}
    for score, p in dc_probs.items():
        parts = score.split('-')
        total = int(parts[0]) + int(parts[1])
        if total < 7:
            goals_probs[f"{total}球"] += p

    goals_probs["7+球"] = sum(p for s, p in dc_probs.items()
                              if int(s.split('-')[0]) + int(s.split('-')[1]) >= 7)

    total_lam = lam_h + lam_a
    r_param = LEAGUE_R_PARAM.get(league, 0)
    if r_param <= 0:
        r_param = max(6.0, min(14.0, 10.0 + (total_lam - 2.5) * 1.5))
    nb_ccdf_7 = 1.0 - sum(negbin_pmf(k, total_lam, r=r_param * 2) for k in range(7))
    matrix_7plus = goals_probs["7+球"]
    if nb_ccdf_7 > matrix_7plus * 1.05:
        correction = (nb_ccdf_7 - matrix_7plus) * 0.5
        goals_probs["7+球"] = matrix_7plus + correction
        other_keys = [k for k in goals_probs if k != "7+球"]
        other_total = sum(goals_probs[k] for k in other_keys)
        if other_total > 0:
            scale = 1.0 - correction / other_total
            for k in other_keys:
                goals_probs[k] *= scale

    total = sum(goals_probs.values())
    if total > 0:
        for k in goals_probs:
            goals_probs[k] /= total

    f_model = 0.70
    f_market = 0.30

    if ttg_odds and isinstance(ttg_odds, dict) and len(ttg_odds) >= 6:
        ttg_keys = [0, 1, 2, 3, 4, 5, 6, 7]
        odds_list = [ttg_odds.get(k, 0) for k in ttg_keys]
        odds_list = [o for o in odds_list if o > 1]
        if len(odds_list) >= 6:
            market_probs = shin_method(odds_list)
            market_map = {}
            valid_keys = [k for k in ttg_keys if ttg_odds.get(k, 0) > 1]
            for i, k in enumerate(valid_keys):
                label = f"{int(k)}球" if int(k) < 7 else "7+球"
                if i < len(market_probs):
                    market_map[label] = market_probs[i]

            if market_map:
                xg_boost = 0.0
                if xg_cv_quality is not None:
                    xg_boost = min(0.10, xg_cv_quality * 0.12)
                r_sample_boost = 0.0
                _r_n = LEAGUE_R_N.get(league, 0)
                if _r_n >= 100:
                    r_sample_boost = 0.05
                elif _r_n >= 50:
                    r_sample_boost = 0.03
                market_depth = len(odds_list)
                if market_depth < 7:
                    f_market_penalty = 0.05
                else:
                    f_market_penalty = 0.0
                f_model = min(0.85, max(0.55, 0.70 + xg_boost + r_sample_boost - f_market_penalty))
                f_market = 1.0 - f_model

                for label in goals_probs:
                    if label in market_map:
                        goals_probs[label] = goals_probs[label] * f_model + market_map[label] * f_market

                total = sum(goals_probs.values())
                if total > 0:
                    for k in goals_probs:
                        goals_probs[k] /= total

    # Step 3: 体彩TTG池校准
    if pools_calib:
        ttg_cal = pools_calib.get('ttg', {}).get('direction_calibration', {})
        if ttg_cal:
            small_bias = ttg_cal.get('小(0-2球)', {}).get('bias_pp', 0)
            big_bias = ttg_cal.get('大(4+球)', {}).get('bias_pp', 0)
            if abs(small_bias) > 1 and abs(big_bias) > 1:
                small_correction = small_bias / 100.0 * 0.5
                big_correction = big_bias / 100.0 * 0.5
                small_total = sum(goals_probs.get(f"{k}球", 0) for k in range(3))
                if small_total > 0:
                    for k in range(3):
                        label = f"{k}球"
                        goals_probs[label] *= (1.0 + small_correction)
                big_total = sum(goals_probs.get(f"{k}球", 0) for k in range(4, 8))
                if big_total > 0:
                    for k in range(4, 8):
                        label = f"{k}球" if k < 7 else "7+球"
                        goals_probs[label] *= (1.0 + big_correction)
                total = sum(goals_probs.values())
                if total > 0:
                    for k in goals_probs:
                        goals_probs[k] /= total

    # Step 4: 大小球方向偏差校准
    if over_under_calib:
        ou_overall = over_under_calib.get('overall', {})
        over_bias = ou_overall.get('over_bias_pp', 0)
        if abs(over_bias) > 0.3 and ou_overall.get('total_matches', 0) >= 1000:
            correction = over_bias / 100.0 * 0.3
            big_total = sum(goals_probs.get(f"{k}球", 0) for k in range(3, 8))
            small_total = sum(goals_probs.get(f"{k}球", 0) for k in range(3))
            if big_total > 0 and small_total > 0:
                big_factor = 1.0 - correction
                small_factor = 1.0 + correction * (big_total / small_total)
                for k in range(3, 8):
                    label = f"{k}球" if k < 7 else "7+球"
                    goals_probs[label] *= big_factor
                for k in range(3):
                    goals_probs[f"{k}球"] *= small_factor
                total = sum(goals_probs.values())
                if total > 0:
                    for k in goals_probs:
                        goals_probs[k] /= total

    # Step 5: 联赛实际进球分布校准
    if league_patterns_calib and league:
        lg_goal_dist = league_patterns_calib.get('part1_goal_distribution', {}).get(league)
        if not lg_goal_dist:
            lg_short = re.sub(r'_\d{4}(-\d{2})?$', '', league)
            if lg_short != league:
                lg_goal_dist = league_patterns_calib.get('part1_goal_distribution', {}).get(lg_short)
        if lg_goal_dist and lg_goal_dist.get('n', 0) >= 30:
            actual_big = lg_goal_dist.get('big_rate_3plus', 0.5)
            pred_big = sum(goals_probs.get(f"{k}球", 0) for k in range(3, 8))
            big_gap = actual_big - pred_big
            if abs(big_gap) >= 0.05:
                corr = big_gap * 0.30
                small_total = sum(goals_probs.get(f"{k}球", 0) for k in range(3))
                if big_gap > 0:
                    big_factor = 1.0 + corr
                    small_factor = 1.0 - corr * (pred_big / small_total) if small_total > 0 else 1.0
                else:
                    big_factor = 1.0 + corr
                    small_factor = 1.0 - corr * (pred_big / small_total) if small_total > 0 else 1.0
                for k in range(3, 8):
                    label = f"{k}球" if k < 7 else "7+球"
                    goals_probs[label] *= big_factor
                for k in range(3):
                    goals_probs[f"{k}球"] *= small_factor
                total = sum(goals_probs.values())
                if total > 0:
                    for k in goals_probs:
                        goals_probs[k] /= total

    sorted_goals = sorted(goals_probs.items(), key=lambda x: x[1], reverse=True)
    top1 = sorted_goals[0]

    return {
        'top3': ' '.join(f"{k}:{p * 100:.1f}%" for k, p in sorted_goals[:3]),
        'main': f"{top1[0]}({top1[1] * 100:.1f}%)",
        'lam_total': f"{total_lam:.1f}",
        'probs': dict(goals_probs),
        'fusion_weight': round(f_model, 3),
    }

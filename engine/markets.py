"""engine.markets — 市场概率计算（比分/半全场/总进球）

从 v215_e2e.py 迁入，行为完全一致。
运行时依赖（_MU/UPGRADES/校准数据）通过可选参数注入，缺省时跳过对应校准块。
"""
from __future__ import annotations

import re

from .math import negbin_pmf, poisson, shin_method
from .matrix import LEAGUE_HT_RATIO, LEAGUE_R_N, LEAGUE_R_PARAM, LEAGUE_RHO_PARAM, compute_dc_matrix
from .stats import dynamic_dc_rho
from .accuracy_improvements import apply_ttg_tail_gate


def over_prob_for_gl(gl, probs):
    """大小球盘口大球概率 (P1 修复: 0.25/0.75 机构线按两半注平均, 推球计半胜)。

    gl: 盘口 (0.5 步进整数/半球, 或 0.25/0.75 机构线); probs: {"h-a": p} 比分矩阵。
    - 半球/整数线: 赢盘概率 (推球质量不计)
    - 0.25 线 (= n 与 n+0.5 各半): P(≥n+1) + 0.25·P(==n)
      [旧实现误记 0.5·P(==n), 高估约 0.25·P(==n)]
    - 0.75 线 (= n+0.5 与 n+1 各半): 0.5·P(≥n+1) + 0.5·P(≥n+2) + 0.25·P(==n+1)
      [旧实现漏掉 0.5·P(≥n+1) 半注, 低估约 0.5·P(≥n+1) - 0.5·P(≥n+2) - 0.25·P(==n+1)]
    """
    int_part = int(gl)
    frac = round(gl - int_part, 2)

    def _tg(s):
        return int(s[0]) + int(s[2])

    def p_ge(n):
        return sum(p for s, p in probs.items() if _tg(s) >= n)

    def p_eq(n):
        return sum(p for s, p in probs.items() if _tg(s) == n)

    if frac == 0.25:
        return p_ge(int_part + 1) + 0.25 * p_eq(int_part)
    if frac == 0.75:
        return 0.5 * p_ge(int_part + 1) + 0.5 * (p_ge(int_part + 2) + 0.5 * p_eq(int_part + 1))
    # 0.5 / 0.0 及其它: 赢盘概率 (与原口径一致)
    return p_ge(int_part + 1)


def _blend_crs_market(probs, crs_market, weight=0.5):
    """比分矩阵与竞彩 CRS 市场分布按质量守恒融合 (CRS 专有)。

    市场只列出部分比分; 三个"其他"桶齐全时, 用市场给出的列出/未列出质量比
    重分配, 否则保持模型自身的列出质量、只在列出比分内部按条件概率融合。
    任一必要数据缺失 → 原样返回, 不做估算。
    """
    listed = {s: p for s, p in (crs_market.get('market') or {}).items()
              if s in probs and p > 0}
    if len(listed) < 6:
        return probs, False
    model_listed = sum(probs[s] for s in listed)
    market_listed = sum(listed.values())
    if model_listed <= 0 or market_listed <= 0:
        return probs, False

    other_total = crs_market.get('other_total')
    if other_total is not None:
        target_listed = (1.0 - weight) * model_listed + weight * market_listed
    else:
        target_listed = model_listed
    target_listed = min(max(target_listed, 1e-6), 1.0 - 1e-6)

    new = dict(probs)
    for s, p in listed.items():
        model_cond = probs[s] / model_listed
        market_cond = p / market_listed
        new[s] = target_listed * ((1.0 - weight) * model_cond + weight * market_cond)

    unlisted_mass = 1.0 - model_listed
    if unlisted_mass > 1e-9:
        scale = (1.0 - target_listed) / unlisted_mass
        for s in new:
            if s not in listed:
                new[s] *= scale
    total = sum(new.values())
    if total <= 0:
        return probs, False
    for s in new:
        new[s] /= total
    return new, True


def compute_scores(lam_h, lam_a, goal_line=0, market_goal_line=None, top_n=5,
                   use_dc=True, league=None, mu=None, upgrades=None):
    """泊松比分矩阵 — 动态多盘口概率 + 按盘口方向过滤的比分推荐"""
    # 比分矩阵改用泊松底 + DC (2026-11-17): DC 的 τ 修正与联赛 ρ 标定均按泊松
    # 推导, 之前在其下再铺一层 NegBin(r≈10, 方差+13%)属于估计/施加口径不一致。
    # holdout 4,371 场: CRS-LL 2.9697→2.9588, TTG-LL 1.8959→1.8900,
    # HAD-LL 1.0234→1.0215, 平局 24.8%→25.1%(实际25.3%)。
    probs, margin_probs = compute_dc_matrix(
        lam_h, lam_a, use_negbin=False, use_dc=use_dc, league=league, mu=mu, upgrades=upgrades)

    sorted_all = sorted(probs.items(), key=lambda x: x[1], reverse=True)

    def total_goals(s):
        return int(s[0]) + int(s[2])

    w = sum(p for s, p in probs.items() if int(s[0]) > int(s[2]))
    d = sum(p for s, p in probs.items() if int(s[0]) == int(s[2]))
    l = sum(p for s, p in probs.items() if int(s[0]) < int(s[2]))

    def over_prob(gl):
        # P1 修复后统一走模块级实现 (0.25/0.75 机构线口径修正, 其余盘口行为不变)
        return over_prob_for_gl(gl, probs)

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

    if goal_line is None:
        # 盘口未知: 让球三项无法判定, 一律 None (禁止用 0 盘口伪装成让球市场)
        hw = hd = hl = None
    else:
        hw = sum(v for k, v in margin_probs.items() if k + goal_line > 0)
        hd = sum(v for k, v in margin_probs.items() if k + goal_line == 0)
        hl = sum(v for k, v in margin_probs.items() if k + goal_line < 0)

    # P3 修复: hhad_same_source 不再要求 bivariate_poisson 同时开启。
    # 升级#8 语义是 "HHAD 与比分矩阵同源", 与是否启用二元泊松无关;
    # 生产环境两开关本就同 True, 行为不变, 解耦仅消除单开 #8 失效的隐患。
    if (goal_line is not None and mu and (upgrades or {}).get('hhad_same_source')):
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
        'hhad_wdl': ([round(hw * 100, 1), round(hd * 100, 1), round(hl * 100, 1)]
                     if hw is not None else None),
    }


def apply_crs_market(scores, crs_market):
    """把竞彩比分市场分布融合进 CRS 专用网格 (CRS 专有)。

    只更新 CRS 输出 (all_probs/top5/top3), 不改 poisson_wdl/hhad_wdl,
    避免比分盘污染胜平负与让球玩法。缺失或无法融合时原样返回。
    """
    if not crs_market or not isinstance(scores, dict):
        return scores, False
    base = scores.get('all_probs')
    if not base:
        return scores, False
    blended, used = _blend_crs_market(base, crs_market)
    if not used:
        return scores, False
    out = dict(scores)
    out['all_probs'] = blended
    sorted_all = sorted(blended.items(), key=lambda x: x[1], reverse=True)
    out['top5_raw'] = [[s, round(p * 100, 1)] for s, p in sorted_all[:5]]
    out['top3_filtered'] = [[s, round(p * 100, 1)] for s, p in sorted_all[:3]]
    out['high_top3'] = [[s, round(p * 100, 1)] for s, p in sorted_all[:3]]
    out['crs_market_used'] = True
    return out, True


def compute_half_full(lam_h, lam_a, fused_wdl=None, league=None,
                      hafu_market=None, ht_ratio_home=None, ht_ratio_away=None,
                      ht_transition=None):
    """半全场胜平负概率计算 (HAFU 专有数据基础)

    半场进球占比优先级: 球队级 > 联赛级; 两侧都取不到时返回 None,
    不再用 0.45 固定值兜底。HAFU 九格按自身市场/联赛转移校准,
    HAD 仅在没有 HAFU 市场数据时作为软锚 (权重 0.5)。
    """
    _league_ratio = LEAGUE_HT_RATIO.get(league) if league else None
    _h_ratio = ht_ratio_home if ht_ratio_home is not None else _league_ratio
    _a_ratio = ht_ratio_away if ht_ratio_away is not None else _league_ratio
    if _h_ratio is None or _a_ratio is None:
        return None
    _league_rho = LEAGUE_RHO_PARAM.get(league)  # P-B: None 时走原启发式 (零变化)
    lam_h_half = lam_h * _h_ratio
    lam_a_half = lam_a * _a_ratio
    lam_h_second = lam_h * (1.0 - _h_ratio)
    lam_a_second = lam_a * (1.0 - _a_ratio)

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

    # HAFU 专有: 联赛 HT→FT 条件分布校准 (逐半场方向, 缺失跳过)
    _ft_code = {'胜': 'H', '平': 'D', '负': 'A'}
    _transition_used = False
    if ht_transition and ht_transition.get('probs'):
        for ht_label, ht_code in (('胜', 'H'), ('平', 'D'), ('负', 'A')):
            row_keys = [k for k in combos if k[0] == ht_label]
            row_total = sum(combos[k] for k in row_keys)
            target = ht_transition['probs'].get(ht_code)
            if row_total <= 0 or not target:
                continue
            t_sum = sum(target.values())
            if t_sum <= 0:
                continue
            for k in row_keys:
                model_share = combos[k] / row_total
                market_share = target.get(_ft_code[k[1]], 0.0) / t_sum
                combos[k] = row_total * (0.5 * model_share + 0.5 * market_share)
        _transition_used = True

    # HAFU 专有: 竞彩半全场九格市场融合; 有市场数据时不再用 HAD 缩放
    _market_used = False
    if hafu_market:
        total_m = sum(hafu_market.values())
        if total_m > 0:
            for k in combos:
                combos[k] = 0.5 * combos[k] + 0.5 * (hafu_market.get(k, 0.0) / total_m)
            _market_used = True

    # HAD 软锚: 仅在没有 HAFU 市场数据时, 把全场边际向 HAD 融合 50%
    _had_anchor_used = False
    if (not _market_used) and fused_wdl and len(fused_wdl) == 3 and sum(fused_wdl) > 0.5:
        fw = {'胜': fused_wdl[0], '平': fused_wdl[1], '负': fused_wdl[2]}
        group_mass = {'胜': 0.0, '平': 0.0, '负': 0.0}
        for k, p in combos.items():
            group_mass[k[1]] += p
        for k in combos:
            g = k[1]
            if group_mass[g] > 0:
                combos[k] *= 0.5 + 0.5 * (fw[g] / group_mass[g])
        _had_anchor_used = True

    total_c = sum(combos.values())
    if total_c > 0:
        for k in combos:
            combos[k] /= total_c

    sorted_combos = sorted(combos.items(), key=lambda x: x[1], reverse=True)
    top1 = sorted_combos[0]

    return {
        'top3': ' '.join(f"{k}:{p * 100:.1f}" for k, p in sorted_combos[:3]),
        'main': f"{top1[0]}({top1[1] * 100:.1f}%)",
        'lam_half': f"{lam_h_half:.1f}/{lam_a_half:.1f}",
        'probs': dict(combos),
        'ht_ratio_home': round(_h_ratio, 4),
        'ht_ratio_away': round(_a_ratio, 4),
        'ht_ratio_source': ('team' if (ht_ratio_home is not None or ht_ratio_away is not None)
                            else 'league'),
        'market_used': _market_used,
        'transition_used': _transition_used,
        'had_anchor_used': _had_anchor_used,
    }


def compute_total_goals(lam_h, lam_a, ttg_odds=None, league=None, xg_cv_quality=None,
                        mu=None, upgrades=None, pools_calib=None,
                        league_patterns_calib=None, ttg_market=None, ttg_team=None):
    """总进球数概率计算"""
    # 泊松底 + DC (同 compute_scores, 2026-11-17): TTG-LL 1.8959→1.8900
    dc_probs, _ = compute_dc_matrix(
        lam_h, lam_a, use_negbin=False, use_dc=True, league=league, mu=mu, upgrades=upgrades)

    goals_probs = {f"{k}球": 0.0 for k in range(7)}
    for score, p in dc_probs.items():
        parts = score.split('-')
        total = int(parts[0]) + int(parts[1])
        if total < 7:
            goals_probs[f"{total}球"] += p

    goals_probs["7+球"] = sum(p for s, p in dc_probs.items()
                              if int(s.split('-')[0]) + int(s.split('-')[1]) >= 7)

    total_lam = lam_h + lam_a
    # 尾部口径与矩阵保持一致 (2026-11-17): 矩阵已改为泊松底, 参考分布同步改用泊松,
    # 不再用 NegBin(2r) 向 7+ 注入过离散质量 (旧口径会在 7+ 上加约 0.2pp)。
    poisson_ccdf_7 = 1.0 - sum(poisson(k, total_lam) for k in range(7))
    matrix_7plus = goals_probs["7+球"]
    if poisson_ccdf_7 > matrix_7plus * 1.05:
        correction = (poisson_ccdf_7 - matrix_7plus) * 0.5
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

    # 模型/市场基础权重: scripts/backtest_ttg.py 8309场TTG回测(验证集>=2026-06)
    # 0.70→0.55: 验证集 LogLoss 1.8923→1.8871, Brier 0.8309→0.8298, Top1 持平
    f_model = 0.45
    f_market = 0.45

    # TTG 专有市场源: 优先使用 engine.market_data 只取实际存在档位的 Shin 分布
    market_map = None
    market_depth = 0
    if ttg_market and ttg_market.get('probs'):
        market_map = ttg_market['probs']
        market_depth = ttg_market.get('depth') or len(market_map)
    elif ttg_odds and isinstance(ttg_odds, dict) and len(ttg_odds) >= 6:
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
            market_depth = len(odds_list)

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
        f_market_penalty = 0.05 if market_depth < 7 else 0.0
        # 下限 0.50: 基础值已到 0.55, 保留市场浅薄时的 -0.05 惩罚有效
        f_model = min(0.85, max(0.50, 0.45 + xg_boost + r_sample_boost - f_market_penalty))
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

    # Step 5: 联赛实际进球分布校准
    def _shift_big_share(target_big, weight):
        """把 3+ 球总质量向目标占比移动; target 缺失时不做任何调整。"""
        if target_big is None:
            return
        pred_big = sum(goals_probs.get(f"{k}球", 0) for k in range(3, 8))
        big_gap = target_big - pred_big
        if abs(big_gap) < 0.05:
            return
        corr = big_gap * weight
        small_total = sum(goals_probs.get(f"{k}球", 0) for k in range(3))
        big_factor = 1.0 + corr
        small_factor = (1.0 - corr * (pred_big / small_total)) if small_total > 0 else 1.0
        for k in range(3, 8):
            label = f"{k}球" if k < 7 else "7+球"
            goals_probs[label] *= big_factor
        for k in range(3):
            goals_probs[f"{k}球"] *= small_factor
        total = sum(goals_probs.values())
        if total > 0:
            for k in goals_probs:
                goals_probs[k] /= total

    if league_patterns_calib and league:
        lg_goal_dist = league_patterns_calib.get('part1_goal_distribution', {}).get(league)
        if not lg_goal_dist:
            lg_short = re.sub(r'_\d{4}(-\d{2})?$', '', league)
            if lg_short != league:
                lg_goal_dist = league_patterns_calib.get('part1_goal_distribution', {}).get(lg_short)
        if lg_goal_dist and lg_goal_dist.get('n', 0) >= 30:
            _shift_big_share(lg_goal_dist.get('big_rate_3plus'), 0.30)

    # Step 6: TTG 专有 — 球队总进球倾向校准 (主队主场/客队客场最近场次)
    if ttg_team:
        _h_rate = ttg_team.get('home_big_rate')
        _a_rate = ttg_team.get('away_big_rate')
        if _h_rate is not None and _a_rate is not None:
            _shift_big_share((_h_rate + _a_rate) / 2.0, 0.25)

    _goal_order = ['0球', '1球', '2球', '3球', '4球', '5球', '6球', '7+球']
    sorted_goals = sorted(
        goals_probs.items(),
        key=lambda x: (-x[1], _goal_order.index(x[0]) if x[0] in _goal_order else 99))
    # 改进3: 4/5/7+ 尾部候选门控 (只改主推档位, 不改概率分布与 P(y) 质量)
    main_key, tail_gate = apply_ttg_tail_gate(goals_probs, total_lam)
    # 门控后重排: 主推置首, 其余按概率降序 (排除 main 自身), 保证 top3[0]==main
    # 且 dual_pick 两档不重复、top2 不取到 main 自身。
    rest_goals = [(k, p) for k, p in sorted_goals if k != main_key]
    ordered_goals = [(main_key, goals_probs[main_key])] + rest_goals
    top1 = ordered_goals[0]

    # 展示层双选 (dual@1.0 回测标定): 前二概率差 <1.0pp 时并列展示两个进球数。
    # 只影响展示字段, 不改变 probs / main / 任何赔率与概率计算。
    top2 = ordered_goals[1]
    # 门控可让主推不是概率最高档, 用绝对差衡量"前二接近程度"
    dual_gap_pp = round(abs(top1[1] - top2[1]) * 100, 2)
    if dual_gap_pp < 1.0:
        dual_pick = f"{top1[0]}/{top2[0]}"
        dual_cover = (top1[1] + top2[1]) * 100
        main_display = f"{dual_pick}(合计{dual_cover:.1f}%)"
    else:
        dual_pick = None
        main_display = f"{top1[0]}({top1[1] * 100:.1f}%)"

    return {
        'top3': ' '.join(f"{k}:{p * 100:.1f}%" for k, p in ordered_goals[:3]),
        'main': f"{top1[0]}({top1[1] * 100:.1f}%)",
        'main_display': main_display,
        'dual_pick': dual_pick,
        'dual_gap_pp': dual_gap_pp,
        'lam_total': f"{total_lam:.1f}",
        'probs': dict(goals_probs),
        'fusion_weight': round(f_model, 3),
        'market_used': bool(market_map),
        'team_profile_used': bool(ttg_team),
        'tail_gate_applied': tail_gate['applied'],
        'tail_gate_reason': tail_gate.get('reason'),
    }

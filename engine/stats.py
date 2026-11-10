"""engine.stats — 统计/概率融合纯函数（无 IO）

从 v215_e2e.py 迁入，行为完全一致。
"""
from __future__ import annotations

import math
from collections import Counter


def dynamic_dc_rho(lam_h, lam_a, league_rho=None):
    """动态 Dixon-Coles ρ 参数

    league_rho: 联赛标定 ρ (P-B, 从 historical_matches 低比分格 MLE 拟合,
                由 matrix.LEAGUE_RHO_PARAM 注入)。None 时走原有启发式 (零变化);
                有值时替换 -0.05 基准, 保留 λ 自适应微调, 最终 clip [-0.20, 0.0]。
    """
    total_lam = lam_h + lam_a
    factor = max(0.5, min(1.5, 1.5 - total_lam / 2.5))
    _league_mode = league_rho is not None
    if _league_mode:
        # P-B: 联赛标定基准 + 原有总进球因子缩放 (保持启发式的 λ 响应形状)
        rho = league_rho * factor
    else:
        rho = -0.05 * factor

    lam_diff = abs(lam_h - lam_a)
    if lam_diff < 0.15:
        rho *= 2.0
    elif lam_diff < 0.30:
        rho *= 1.5

    if _league_mode:
        rho = max(-0.20, min(0.0, rho))
    else:
        # 原启发式路径 clip 不变 (零变化)
        rho = max(-0.15, min(-0.01, rho))
    return rho


def bayesian_shrinkage(sample_mean, sample_size, league_mean, k=10):
    """贝叶斯收缩 — 有限数据时向联赛均值收缩"""
    if sample_size <= 0:
        return league_mean
    return (sample_size * sample_mean + k * league_mean) / (sample_size + k)


def ensemble_fuse(probs_list, weights=None):
    """多源概率融合 — 对数空间加权集成"""
    n = len(probs_list)
    if n == 0:
        return [0.33, 0.34, 0.33], 0.0
    if n == 1:
        return probs_list[0], 1.0

    directions = [p.index(max(p)) for p in probs_list]

    dir_counts = Counter(directions)
    majority_dir = dir_counts.most_common(1)[0]
    agreement = majority_dir[1] / n

    if weights is None:
        base_weights = [1.5, 0.8, 1.2, 1.0]
        if n <= len(base_weights):
            weights = base_weights[:n]
        else:
            weights = [1.0] * n
        if agreement < 0.5:
            weights[0] *= 1.5

    total_w = sum(weights)
    weights = [w / total_w for w in weights]

    log_fused = [0.0, 0.0, 0.0]
    for i, probs in enumerate(probs_list):
        for j in range(3):
            p = max(probs[j], 1e-6)
            log_fused[j] += weights[i] * math.log(p)

    max_log = max(log_fused)
    exp_vals = [math.exp(lf - max_log) for lf in log_fused]
    total_exp = sum(exp_vals)
    fused = [ev / total_exp for ev in exp_vals]

    return fused, agreement


def compute_js_agreement(probs_list):
    """JS 散度一致性: 0-1, 越高各源概率分布越相似"""
    n = len(probs_list)
    if n < 2:
        return 1.0
    avg = [sum(p[j] for p in probs_list) / n for j in range(3)]

    def _kl(a, b):
        return sum(a[j] * math.log(max(a[j], 1e-9) / max(b[j], 1e-9)) for j in range(3))

    js = sum(0.5 * _kl(p, avg) + 0.5 * _kl(avg, p) for p in probs_list) / n
    return round(max(0.0, 1.0 - js / math.log(2)), 3)


def elo_probabilities(home_stats, away_stats, home_form_wr, away_form_wr, league_home_adv=65,
                      hist_elo_h=None, hist_elo_a=None):
    """Elo 评级概率 (Ultra 5.0 — 第4个概率源)

    优先使用历史库真实 Elo，其次从球队统计推导，再用近况微调。
    返回 [P_win, P_draw, P_lose]。
    """
    if hist_elo_h is not None and hist_elo_a is not None:
        R_home = hist_elo_h
        R_away = hist_elo_a
    elif home_stats and away_stats:
        home_attack = home_stats.get('avg_gf', 1.3)
        home_defense = home_stats.get('avg_ga', 1.3)
        away_attack = away_stats.get('avg_gf', 1.3)
        away_defense = away_stats.get('avg_ga', 1.3)
        R_home = (home_attack - home_defense) * 100
        R_away = (away_attack - away_defense) * 100
    else:
        R_home = (home_form_wr - 0.5) * 200
        R_away = (away_form_wr - 0.5) * 200

    if hist_elo_h is None or hist_elo_a is None:
        R_home += (home_form_wr - 0.5) * 50
        R_away += (away_form_wr - 0.5) * 50

    diff = R_home - R_away + league_home_adv
    p_win_raw = 1.0 / (1.0 + 10 ** (-diff / 400.0))
    p_lose_raw = 1.0 - p_win_raw

    p_draw = max(0.15, 0.28 - 0.10 * abs(p_win_raw - p_lose_raw))

    remaining = 1.0 - p_draw
    p_win = p_win_raw * remaining / (p_win_raw + p_lose_raw) if (p_win_raw + p_lose_raw) > 0 else remaining / 2
    p_lose = remaining - p_win

    raw = [max(0.05, p_win), max(0.05, p_draw), max(0.05, p_lose)]
    s = sum(raw)
    return [x / s for x in raw]

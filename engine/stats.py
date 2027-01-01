"""engine.stats — 统计/概率融合纯函数（无 IO）

从 v215_e2e.py 迁入，行为完全一致。
"""
from __future__ import annotations

import math
from collections import Counter

from .math import poisson

# P-E2: Elo 差 → λ 强度系数 (时间切分样本外寻优, k=0.7 最优)
ELO_LAMBDA_K = 0.7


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


def shrink_to_prior(value, prior, n, k):
    """向先验收缩的统一工具 (B-P1-2): (n·value + k·prior) / (n + k)。

    等价于共轭正态/Gamma 先验均值形式: n 为样本量, k 为先验强度 (伪样本数)。
    n<=0 时完全回退先验; value/prior 非数值或非有限时返回 prior。
    """
    if n is None or n <= 0:
        return prior
    try:
        n_f = float(n)
        v = float(value)
        p = float(prior)
        k_f = float(k)
    except (TypeError, ValueError):
        return prior
    if not (math.isfinite(n_f) and math.isfinite(v) and math.isfinite(p) and math.isfinite(k_f)):
        return prior
    if k_f < 0:
        k_f = 0.0
    if n_f + k_f <= 0:
        return prior
    return (n_f * v + k_f * p) / (n_f + k_f)


def bayesian_shrinkage(sample_mean, sample_size, league_mean, k=10):
    """贝叶斯收缩 — 有限数据时向联赛均值收缩 (委托 shrink_to_prior)。"""
    return shrink_to_prior(sample_mean, league_mean, sample_size, k)


def ensemble_fuse(probs_list, weights=None):
    """多源概率融合 — 对数空间加权集成

    防御 (审计 F2/F3):
      - 权重全零/全负/总和<=0 → 回退均匀权重 (不再 ZeroDivisionError);
      - 单个负权重/非有限权重按 0 计 (对数空间负权无意义);
      - 权重长度与源数不匹配 → ValueError (不再静默 IndexError);
      - n=1 返回源概率拷贝 (不泄漏内部列表引用)。
    """
    n = len(probs_list)
    if n == 0:
        return [0.33, 0.34, 0.33], 0.0
    if n == 1:
        return list(probs_list[0]), 1.0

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
    else:
        if len(weights) != n:
            raise ValueError(
                f'ensemble_fuse: 权重数 {len(weights)} 与源数 {n} 不匹配')
        # 负权重/非有限值钳 0 (F3), 之后总和<=0 回退均匀 (F2)
        weights = [w if (isinstance(w, (int, float)) and math.isfinite(w) and w > 0)
                   else 0.0 for w in weights]

    total_w = sum(weights)
    if total_w > 0:
        weights = [w / total_w for w in weights]
    else:
        weights = [1.0 / n] * n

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


def _poisson_had(lam_h, lam_a, max_goals=9):
    """双 Poisson 比分分布 → [主胜, 平, 客胜] (超界概率按归一化吸收)"""
    p_home = p_draw = p_away = 0.0
    for i in range(max_goals):
        pi = poisson(i, lam_h)
        for j in range(max_goals):
            p = pi * poisson(j, lam_a)
            if i > j:
                p_home += p
            elif i == j:
                p_draw += p
            else:
                p_away += p
    total = p_home + p_draw + p_away
    if total <= 0:
        return None
    return [p_home / total, p_draw / total, p_away / total]


def poisson_hhad(lam_h, lam_a, goal_line, max_goals=9):
    """双 Poisson 比分分布 → 让球盘 [让胜, 让平, 让负] (P2: HHAD 第4源)

    goal_line 口径与 engine.markets 一致: 净胜球 + goal_line > 0 为让胜。
    """
    if goal_line is None:
        return None
    p_w = p_d = p_l = 0.0
    for i in range(max_goals):
        pi = poisson(i, lam_h)
        for j in range(max_goals):
            p = pi * poisson(j, lam_a)
            m = (i - j) + goal_line
            if m > 0:
                p_w += p
            elif m == 0:
                p_d += p
            else:
                p_l += p
    total = p_w + p_d + p_l
    if total <= 0:
        return None
    return [p_w / total, p_d / total, p_l / total]


def elo_lambdas(hist_elo_h, hist_elo_a, league_avg_goals):
    """Elo 差 → (λ_h, λ_a) 强度系数 (P-E2 口径, k=ELO_LAMBDA_K)

    前提不足 (无 hist_elo / 无联赛场均主客进球) 时返回 None。
    """
    if (hist_elo_h is None or hist_elo_a is None
            or not league_avg_goals or len(league_avg_goals) != 2
            or league_avg_goals[0] <= 0.3 or league_avg_goals[1] <= 0.3):
        return None
    d = (hist_elo_h - hist_elo_a) / 400.0
    return (league_avg_goals[0] * math.exp(ELO_LAMBDA_K * d),
            league_avg_goals[1] * math.exp(-ELO_LAMBDA_K * d))


def elo_probabilities(home_stats, away_stats, home_form_wr, away_form_wr, league_home_adv=65,
                      hist_elo_h=None, hist_elo_a=None, league_avg_goals=None):
    """Elo 评级概率 (Ultra 5.0 — 第4个概率源)

    优先使用历史库真实 Elo，其次从球队统计推导，再用近况微调。
    返回 [P_win, P_draw, P_lose]。

    P-E2: 当 hist_elo 与 league_avg_goals 同时可用时, 走 Elo→λ 映射 —
      λ_h = 联赛场均主进球 × exp(k·d),  λ_a = 联赛场均客进球 × exp(-k·d)
      d = (elo_h - elo_a) / 400
    再由 Poisson 得分分布得出 HAD (平局概率由分布自然产生, 取代原启发式)。
    任一前提缺失时走原公式, 零变化。
    """
    _lams = elo_lambdas(hist_elo_h, hist_elo_a, league_avg_goals)
    if _lams:
        _p = _poisson_had(_lams[0], _lams[1])
        if _p:
            return _p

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

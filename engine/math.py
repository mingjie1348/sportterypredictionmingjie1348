"""engine.math — 纯数学/概率函数（无 IO，可单测）

从 v215_e2e.py 迁入，行为完全一致。
"""
from __future__ import annotations

import math


# ============================================================
# 概率分布
# ============================================================

def poisson(k, lam):
    """泊松分布概率"""
    if k < 0:
        return 0.0
    if lam <= 0:
        return 1.0 if k == 0 else 0.0
    return math.exp(-lam) * (lam ** k) / math.factorial(k)


def negbin_pmf(k, lam, r=10.0):
    """负二项分布概率（建模足球过离散）"""
    if k < 0 or lam <= 0:
        return 0.0 if lam > 0 else (1.0 if k == 0 else 0.0)
    p = r / (r + lam)
    log_coeff = math.lgamma(k + r) - math.lgamma(k + 1) - math.lgamma(r)
    log_pmf = log_coeff + r * math.log(p) + k * math.log(1 - p)
    return math.exp(log_pmf)


def skellam_pmf(k, lam_h, lam_a):
    """Skellam 分布 — 两组独立泊松变量之差的概率"""
    if lam_h <= 0 or lam_a <= 0:
        if lam_h <= 0 and lam_a <= 0:
            return 1.0 if k == 0 else 0.0
        lam_pos = lam_h if lam_h > 0 else lam_a
        if lam_h <= 0:
            return poisson(-k, lam_pos)
        else:
            return poisson(k, lam_pos)
    try:
        bessel_val = _iv(abs(k), 2 * math.sqrt(lam_h * lam_a))
    except Exception:
        bessel_val = 0.0
    log_base = -(lam_h + lam_a)
    if lam_a > 0:
        log_base += (k / 2.0) * math.log(lam_h / lam_a)
    return math.exp(log_base) * bessel_val


def _iv(n, x):
    """修正贝塞尔函数第一类 I_n(x) — 级数展开"""
    if x < 0:
        return 0.0
    if x == 0:
        return 1.0 if n == 0 else 0.0
    half_x = x / 2.0
    term = (half_x ** n) / math.exp(math.lgamma(n + 1))
    result = term
    for m in range(1, 30):
        term *= (half_x * half_x) / (m * (m + n))
        result += term
        if abs(term) < 1e-15:
            break
    return result


# ============================================================
# 概率归一化方法
# ============================================================

def normalize(w, d, l):
    t = w + d + l
    return w / t, d / t, l / t


def shin_method(odds_list):
    """Shin's method — 从赔率提取真实概率"""
    N = len(odds_list)
    if N < 2:
        return [1.0] + [0.0] * (len(odds_list) - 1)
    valid = [(i, 1.0 / o) for i, o in enumerate(odds_list) if o > 0]
    if len(valid) < N:
        s = sum(io for _, io in valid)
        if s > 0:
            probs = [0.0] * N
            for i, io in valid:
                probs[i] = io / s
            return probs
        return [1.0 / N] * N
    inv_odds = [io for _, io in valid]
    sum_inv = sum(inv_odds)
    margin = sum_inv - 1.0
    z = margin / (N - 1)
    if z < 0 or z >= 1.0 / N:
        return [io / sum_inv for io in inv_odds]
    denom = 1.0 - N * z
    if denom < 1e-6:
        return [io / sum_inv for io in inv_odds]
    probs = [(io - z) / denom for io in inv_odds]
    probs = [max(0, p) for p in probs]
    s = sum(probs)
    if s > 0:
        probs = [p / s for p in probs]
    else:
        probs = [1.0 / N] * N
    return probs


def power_method(odds_list):
    """Power 方法 — 用幂参数 β 调整 1/odds 锐度"""
    N = len(odds_list)
    if N < 2:
        return [1.0] + [0.0] * (len(odds_list) - 1)
    valid = [(i, 1.0 / o) for i, o in enumerate(odds_list) if o > 0]
    if len(valid) < N:
        s = sum(io for _, io in valid)
        if s > 0:
            probs = [0.0] * N
            for i, io in valid:
                probs[i] = io / s
            return probs
        return [1.0 / N] * N
    inv_odds = [io for _, io in valid]
    margin = sum(inv_odds) - 1.0
    beta = 1.0 / (1.0 + margin * 2.0) if margin > 0 else 1.0
    powered = [io ** beta for io in inv_odds]
    s = sum(powered)
    return [p / s for p in powered] if s > 0 else [1.0 / N] * N


# ============================================================
# 投注数学
# ============================================================

def pool_margin(odds_list):
    """玩法抽水率: margin = 1 - 1/Σ(1/o)"""
    valid = [o for o in odds_list if o and o > 1]
    s = sum(1.0 / o for o in valid)
    return max(0.0, 1.0 - 1.0 / s) if s > 0 else 0.0


# Kelly 仓位参数 (2026-11-11 离线回测标定)
# 样本: regression.db verify_history+archive 153 场 / 6 个比赛日, HAD 主推方向
# 实测: 被标记 value 的 24 注 模型p=0.596 / 市场p=0.556 / 实际命中=0.500, ROI=-34.7%
#       —— "模型比市场准"的假设在价值注单上不成立, 因此先做市场锚定收缩再算 Kelly。
# 纯调杠杆无效 (λ=0.25→0.125 仅把亏损减半, 机制问题保留), 故保留 1/4 Kelly 不动。
KELLY_FRACTION = 0.25       # 1/4 Kelly (防破产杠杆, 维持原值)
KELLY_MARKET_SHRINK = 0.75  # 概率向市场隐含概率 1/odds 收缩的权重
                            # α 训练/验证同向: 0/-0.0148 → 0.75/-0.0040 → 0.9/-0.0016 (train log/bet)
                            # α=0.75 时回测 log/bet -0.0077→-0.0019, 最大回撤 0.184→0.046
KELLY_MAX_STAKE_PCT = 5.0   # 单场仓位硬上限 5% (防长尾赔率下 f* 给出极端仓位)


def kelly_criterion(prob, odds, margin=0.0):
    """市场锚定收缩后的 1/4 Kelly 投注比例 + margin 加权 value 判定

    p_eff = (1-α)·prob + α·(1/odds), 再代入标准 Kelly f=(b·p-q)/b。
    prob == 市场隐含概率时 f 恒为 0 (无 edge 不下注); 仓位上限 KELLY_MAX_STAKE_PCT。
    返回 dict 结构与旧版一致 (stake_pct/ev/value), 消费方无需改动。
    """
    b = odds - 1
    if b <= 0:
        return {'stake_pct': 0, 'ev': 0, 'value': False}
    p_eff = (1.0 - KELLY_MARKET_SHRINK) * prob + KELLY_MARKET_SHRINK / odds
    f = (b * p_eff - (1 - p_eff)) / b
    ev = p_eff * odds - 1
    stake = min(max(0.0, f * KELLY_FRACTION) * 100, KELLY_MAX_STAKE_PCT)
    value_threshold = margin * 0.3
    return {'stake_pct': round(stake, 1), 'ev': round(ev * 100, 1),
            'value': f > 0 and ev >= value_threshold}

"""engine.math — 纯数学/概率函数（无 IO，可单测）

从 v215_e2e.py 迁入，行为完全一致。
"""
from __future__ import annotations

import math


# ============================================================
# 概率分布
# ============================================================

def poisson(k, lam):
    """泊松分布概率 (lgamma 实现, 对大 k 数值稳定)"""
    if k < 0:
        return 0.0
    if lam <= 0:
        return 1.0 if k == 0 else 0.0
    return math.exp(-lam + k * math.log(lam) - math.lgamma(k + 1))


def negbin_pmf(k, lam, r=10.0):
    """负二项分布概率（建模足球过离散）"""
    if k < 0 or lam <= 0:
        return 0.0 if lam > 0 else (1.0 if k == 0 else 0.0)
    p = r / (r + lam)
    log_coeff = math.lgamma(k + r) - math.lgamma(k + 1) - math.lgamma(r)
    log_pmf = log_coeff + r * math.log(p) + k * math.log(1 - p)
    return math.exp(log_pmf)


def skellam_pmf(k, lam_h, lam_a):
    """Skellam 分布 — 两组独立泊松变量之差的概率

    常规 λ 范围: 级数求 I_|k|(2√(λhλa)) 后与 exp 项相乘。
    x = 2√(λhλa) > 500 时 I_n 级数结果接近 e^x 会浮点上溢、exp 项会下溢,
    改用 log 渐近式 log I_n(x) ≈ x - 0.5·log(2πx) + log1p(-(4n²-1)/(8x))
    在对数空间合成, 极端 λ 不再归零 (P4 修复)。
    """
    if lam_h <= 0 or lam_a <= 0:
        if lam_h <= 0 and lam_a <= 0:
            return 1.0 if k == 0 else 0.0
        lam_pos = lam_h if lam_h > 0 else lam_a
        if lam_h <= 0:
            return poisson(-k, lam_pos)
        else:
            return poisson(k, lam_pos)
    n = abs(k)
    x = 2.0 * math.sqrt(lam_h * lam_a)
    log_base = -(lam_h + lam_a) + (k / 2.0) * math.log(lam_h / lam_a)
    if x > 500.0:
        log_iv = x - 0.5 * math.log(2.0 * math.pi * x) + math.log1p(-(4.0 * n * n - 1.0) / (8.0 * x))
        return math.exp(log_base + log_iv)
    bessel_val = _iv(n, x)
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


def implied_probs_devig(odds_list):
    """三腿赔率 → 去水隐含概率 (比例归一化 devig)。

    V4 统一口径 (2027-01-01): 星级顶档护栏 (confidence.py) / 庄家意图市场分歧
    (intent.py) / 跨市场信号 (advanced_calibration.py) 三处共用本函数,
    不允许各自使用裸 1/odds 或私有去水实现 — 口径分叉会让"模型-市场分歧"
    判定在同一赔率下得出不同结论。

    任一腿缺失/非法/<=1.01 时返回 None (调用方按 RULE-014 跳过该子判定,
    禁止 2-way 归一化伪装三腿市场, 见 V6)。
    """
    try:
        o = [float(x) for x in odds_list]
    except (TypeError, ValueError):
        return None
    if len(o) != 3 or not all(math.isfinite(x) and x > 1.01 for x in o):
        return None
    inv = [1.0 / x for x in o]
    s = sum(inv)
    if s <= 0:
        return None
    return [x / s for x in inv]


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
# 赔率水位 (仅用于概率去水/融合, 不涉及仓位或收益)
# ============================================================

def pool_margin(odds_list):
    """玩法抽水率: margin = 1 - 1/Σ(1/o)"""
    valid = [o for o in odds_list if o and o > 1]
    s = sum(1.0 / o for o in valid)
    return max(0.0, 1.0 - 1.0 / s) if s > 0 else 0.0

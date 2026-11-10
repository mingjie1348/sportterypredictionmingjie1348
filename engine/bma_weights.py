"""engine.bma_weights — BMA 权重 + Dirichlet 后验不确定性 (E 方案)

设计原则:
  1. 本模块**独立纯函数**, 不 import 任何内部模块, 不做 IO。
  2. 默认零行为变化: history_losses=None 或 sample_count=0 时,
     bma_softmax_weights 的输出 = prior_weights 逐项归一化 (与现有
     compute_fuse_weights 的"先验启发式"归一化结果完全一致)。
  3. 激活门槛: sample_count >= 60 才认为 BMA 学习信号足够可靠;
     低于门槛时 Dirichlet 后验向先验强收缩 (prior_strength=4 虚拟样本)。
  4. 市场源保底份额 >= 0.25。

用法 (由融合管线调用):
    from engine.bma_weights import bma_softmax_weights, dirichlet_ci_from_sources

    # E2: BMA 权重 — 先算启发式, 再叠加 BMA 学习
    prior = compute_fuse_weights(dq_score, ...)    # [1.5, 0.8, 1.2, 1.0]
    history_losses = [0.9, 1.1, 0.85, 1.05]        # 每源平均负 log-loss, 越小越好
    weights = bma_softmax_weights(
        prior, history_losses, sample_count=N,
        kappa=2.0, market_floor=0.25)              # 默认 sample_count=0 → 零变化

    # E1: Dirichlet 后验不确定性 — 不依赖历史样本, 基于四源间离散度
    ci = dirichlet_ci_from_sources(
        [market_probs, power_probs, poisson_calibrated, elo_probs],
        fused_probs)
"""
from __future__ import annotations

import math


# ---------------------------------------------------------------------------
# E2: BMA 权重融合
# ---------------------------------------------------------------------------

# Dirichlet 后验中的先验强度 (虚拟样本数)
# 4 = 每源 1 个虚拟样本 (四个源各占一份), 保证样本很少时不跳变
PRIOR_STRENGTH = 4.0

# 激活门槛: 历史样本 >= 60 场时, BMA 权重开始有足够统计功效
ACTIVATION_N = 60

# softmax 的缩放温度 κ
# κ 越大 → 对"好源"(低 loss) 加权越激进; 默认 2.0 适中
DEFAULT_KAPPA = 2.0

# 市场源保底份额
DEFAULT_MARKET_FLOOR = 0.25

# 源名 → 索引
SOURCE_NAMES = ('market', 'power', 'poisson', 'elo')


def _normalize(w):
    s = sum(w)
    if s <= 0:
        return [0.25, 0.25, 0.25, 0.25]
    return [x / s for x in w]


def bma_softmax_weights(prior_weights, history_losses=None, sample_count=0,
                        kappa=DEFAULT_KAPPA, market_floor=DEFAULT_MARKET_FLOOR,
                        prior_strength=PRIOR_STRENGTH, activation_n=ACTIVATION_N):
    """BMA 软最大化权重融合 (Dirichlet 后验 + softmax 学习)

    参数:
      prior_weights:   [market_w, power_w, poisson_w, elo_w] — 启发式先验 (compute_fuse_weights 输出)
      history_losses:  [loss_m, loss_p, loss_po, loss_e] — 每源历史平均负 log-loss (越小越好);
                       None 或含 None 项时视为"无历史"
      sample_count:    参与计算 history_losses 的有效历史场次
      kappa:           softmax 温度, 默认 2.0
      market_floor:    市场源保底份额, 默认 0.25
      prior_strength:  Dirichlet 后验先验强度 (虚拟样本数)
      activation_n:    BMA 有效激活门槛 (历史样本 ≥ 此数, 学习量才显著)

    返回:
      [market_w, power_w, poisson_w, elo_w] — 归一化后的最终权重 (和=1)

    关键不变量 (硬性验收):
      - sample_count == 0 或 history_losses 全 None → 输出 = _normalize(prior_weights)
        与 compute_fuse_weights 归一化后逐项相同, 零行为变化。
    """
    if not prior_weights or len(prior_weights) < 4:
        # 兜底: 按源名默认
        return [0.40, 0.20, 0.20, 0.20]

    w_prior = _normalize(prior_weights[:4])

    # --- 无历史 → 零变化 ---
    if (sample_count <= 0
            or not history_losses
            or len(history_losses) < 4
            or any(l is None or not math.isfinite(l) for l in history_losses[:4])):
        out = list(w_prior)
        out = _apply_floor(out, market_floor)
        return out

    # --- softmax(-κ · loss) ---
    losses = [max(float(l), 1e-6) for l in history_losses[:4]]
    # 归一化 loss 为非负, 避免 loss 差距过大导致 softmax 饱和
    l_min, l_max = min(losses), max(losses)
    if l_max - l_min > 1e-6:
        losses_n = [(l - l_min) / (l_max - l_min) for l in losses]
    else:
        losses_n = [0.0] * 4
    exps = [math.exp(-kappa * l) for l in losses_n]
    w_bma = [e / sum(exps) for e in exps]

    # --- Dirichlet 后验: 按 sample_count 向 w_bma 平滑过渡 ---
    # sample_count < activation_n 时, 学习量只占小部分权重
    # activation_n <= 0 → 立即全激活 (除零保护)
    if activation_n > 0:
        learn_share = min(1.0, sample_count / activation_n)
    else:
        learn_share = 1.0 if sample_count > 0 else 0.0
    alpha = [
        prior_strength * w_prior[i]
        + (sample_count * learn_share) * w_bma[i]
        for i in range(4)
    ]
    alpha_total = sum(alpha)
    if alpha_total <= 0:
        return _apply_floor(list(w_prior), market_floor)
    out = [a / alpha_total for a in alpha]

    # --- 市场保底 ---
    out = _apply_floor(out, market_floor)
    return out


def _apply_floor(weights, floor):
    """给 weights[0] (market) 保底 floor, 超出部分均摊给其余源。"""
    if weights[0] >= floor:
        return weights
    deficit = floor - weights[0]
    weights[0] = floor
    others = weights[1:]
    if sum(others) > 0:
        weights[1:] = [w - deficit * (w / sum(others)) for w in others]
    return weights


# ---------------------------------------------------------------------------
# E1: Dirichlet 后验不确定性 (不依赖历史样本)
# ---------------------------------------------------------------------------

def dirichlet_ci_from_sources(sources_probs, final_probs,
                              alpha_scale=2.0, z_score=1.96):
    """从四源概率离散度构造 Dirichlet 后验 95% CI

    不依赖历史验证数据, 仅用当前四源间的分歧程度估算"有效样本数 n_eff"——
    四源越一致 → n_eff 大 → CI 窄; 四源越分歧 → n_eff 小 → CI 宽。

    参数:
      sources_probs: list of [p_w, p_d, p_l], 长度 3 或 4 (HAD 四源 / HHAD 三源均可)
      final_probs:   [p_w, p_d, p_l] — 融合后的最终概率
      alpha_scale:   Dirichlet 浓度正则 (小正数, 避免 α=0)
      z_score:       CI 正态近似 z 值, 默认 1.96 (95%)

    返回 dict:
      ci:    [[w_lo,w_hi], [d_lo,d_hi], [l_lo,l_hi]]
      n_eff: 有效样本数 (四源间离散度估算)
      method: str

    注: 纯计算函数, 不写状态、无 IO。
    """
    if not sources_probs or len(sources_probs) < 2:
        # 源太少 → 无法估算离散度, 返回退化 CI (±0.3, 表示高度不确定)
        if final_probs and len(final_probs) == 3:
            ci = [[max(0.0, p - 0.3), min(1.0, p + 0.3)] for p in final_probs]
            return {'ci': ci, 'n_eff': 1.0, 'method': 'degenerate_single_source'}
        return None

    n_src = len(sources_probs)
    # 每方向源间方差
    variances = []
    for j in range(3):
        col = [s[j] for s in sources_probs if s and len(s) == 3]
        if len(col) < 2:
            variances.append(0.0)
            continue
        mean = sum(col) / len(col)
        var = sum((x - mean) ** 2 for x in col) / len(col)
        variances.append(var)

    mean_var = sum(variances) / 3.0
    # n_eff ≈ 1 / mean_var: 方差 0.1 → n_eff=10; 方差 0.001 → n_eff=1000
    # 加一个上限, 防止方差极小时 CI 窄到不合理
    n_eff = max(1.0, min(5000.0, 1.0 / max(mean_var, 1e-5)))

    # Dirichlet 后验参数
    # α_j = n_eff * final[j] + alpha_scale (alpha_scale 防止 α=0)
    if not final_probs or len(final_probs) != 3:
        # final 缺失 → 退化为四源均值作为中心
        final_probs = [
            sum(s[j] for s in sources_probs if s and len(s) == 3) / max(1, n_src)
            for j in range(3)
        ]
        s = sum(final_probs)
        if s > 0:
            final_probs = [p / s for p in final_probs]

    alpha = [max(alpha_scale, n_eff * final_probs[j]) for j in range(3)]
    alpha_total = sum(alpha)

    # Dirichlet 正态近似
    # 对第 j 个方向, 后验均值 μ_j = α_j / Σ, 方差 σ²_j = α_j*(Σ-α_j) / (Σ²*(Σ+1))
    ci = []
    for j in range(3):
        mu_j = alpha[j] / alpha_total
        var_j = alpha[j] * (alpha_total - alpha[j]) / (alpha_total ** 2 * (alpha_total + 1))
        sd_j = math.sqrt(max(var_j, 0.0))
        lo = max(0.0, mu_j - z_score * sd_j)
        hi = min(1.0, mu_j + z_score * sd_j)
        ci.append([round(lo, 4), round(hi, 4)])

    return {
        'ci': ci,
        'n_eff': round(n_eff, 2),
        'method': f'dirichlet_from_{n_src}_sources',
    }

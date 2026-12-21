"""engine.bma_weights — Dirichlet 后验不确定性 (E1)

不依赖历史样本, 基于多个概率源之间的离散度估算有效样本数与 95% CI。
本模块为独立纯函数, 不 import 内部模块, 不做 IO。

用法:
    from engine.bma_weights import dirichlet_ci_from_sources

    ci = dirichlet_ci_from_sources(
        [market_probs, power_probs, poisson_calibrated, elo_probs],
        fused_probs)
"""
from __future__ import annotations

import math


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

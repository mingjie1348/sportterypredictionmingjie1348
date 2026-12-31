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
                              alpha_scale=None, z_score=None,
                              correlation_discount=None, n_eff_max=None,
                              params=None):
    """从多源概率离散度构造 Dirichlet 后验 95% CI

    不依赖历史验证数据, 仅用当前各源间的分歧程度估算"有效样本数 n_eff"——
    源越一致 → n_eff 大 → CI 窄; 源越分歧 → n_eff 小 → CI 宽。

    参数:
      sources_probs: list of [p_w, p_d, p_l], 长度 2~4 (HAD 四源 / HHAD 三源均可)
      final_probs:   [p_w, p_d, p_l] — 最终概率 (CI 中心)
      alpha_scale:   Dirichlet 浓度正则下限 (避免 α 过小)
      z_score:       CI 正态近似 z 值, 默认 1.96 (95%)
      correlation_discount: 源相关折减系数 (0,1] (B-P1-1): 各源并非独立
                     观测 (market/power 同源赔率, poisson 经市场校准),
                     n_eff 乘以该系数以校正 CI 过窄。默认读配置
                     predictions/bayesian_params.json → dirichlet。
      n_eff_max:     n_eff 上限 (配置项)
      params:        直接传入 dirichlet 配置 dict (覆盖配置读取, 测试用)

    返回 dict:
      ci:    [[w_lo,w_hi], [d_lo,d_hi], [l_lo,l_hi]]
      n_eff: 有效样本数 (源间离散度估算 × 相关性折减)
      n_eff_raw: 折减前有效样本数
      correlation_discount: 实际使用的折减系数
      method: str

    注: 纯计算函数, 不写状态、无 IO。
    """
    if params is None:
        from engine.bayesian_config import load_bayesian_params
        params = load_bayesian_params()['dirichlet']
    if alpha_scale is None:
        alpha_scale = float(params.get('alpha_scale', 2.0))
    if z_score is None:
        z_score = float(params.get('z_score', 1.96))
    if correlation_discount is None:
        correlation_discount = float(params.get('correlation_discount', 0.5))
    if n_eff_max is None:
        n_eff_max = float(params.get('n_eff_max', 5000.0))
    n_eff_min = float(params.get('n_eff_min', 1.0))
    correlation_discount = max(0.05, min(1.0, float(correlation_discount)))

    if not sources_probs or len(sources_probs) < 2:
        # 源太少 → 无法估算离散度, 返回退化 CI (±0.3, 表示高度不确定)
        if final_probs and len(final_probs) == 3:
            ci = [[max(0.0, p - 0.3), min(1.0, p + 0.3)] for p in final_probs]
            return {'ci': ci, 'n_eff': 1.0, 'n_eff_raw': 1.0,
                    'correlation_discount': correlation_discount,
                    'method': 'degenerate_single_source'}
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
    # n_eff_raw ≈ 1 / mean_var; B-P1-1 源相关折减后再夹取
    n_eff_raw = 1.0 / max(mean_var, 1e-5)
    n_eff = max(n_eff_min, min(n_eff_max, n_eff_raw * correlation_discount))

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
    # 对第 j 个方向, 方差 σ²_j = α_j*(Σ-α_j) / (Σ²*(Σ+1))
    # B-P0-1: 区间一律以 final_probs 为中心。α_j 的浓度下限 (alpha_scale)
    # 会把后验均值 μ_j 从 final_probs 拉向 1/3, 直接以 μ_j 为中心会导致
    # "存档 CI 不包含最终概率"; 这里用同一方差宽度、以最终概率为区间中心。
    ci = []
    for j in range(3):
        var_j = alpha[j] * (alpha_total - alpha[j]) / (alpha_total ** 2 * (alpha_total + 1))
        sd_j = math.sqrt(max(var_j, 0.0))
        center = min(1.0, max(0.0, float(final_probs[j])))
        lo = max(0.0, center - z_score * sd_j)
        hi = min(1.0, center + z_score * sd_j)
        ci.append([round(lo, 4), round(hi, 4)])

    return {
        'ci': ci,
        'n_eff': round(n_eff, 2),
        'n_eff_raw': round(min(n_eff_raw, 1e12), 2),
        'correlation_discount': correlation_discount,
        'method': f'dirichlet_from_{n_src}_sources',
    }

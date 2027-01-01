"""engine.matrix — 比分概率矩阵计算（含负二项 + Dixon-Coles + 二元泊松）

从 v215_e2e.py 迁入，行为完全一致。
_MU / UPGRADES 通过依赖注入传入，保持纯函数可测性。
"""
from __future__ import annotations

import math

from .math import negbin_pmf, poisson, skellam_pmf
from .stats import dynamic_dc_rho

# 二元泊松共同冲击系数 (单一真源)
BP_RHO = 0.12

# 联赛特定离散参数 r (数据驱动, 运行时从 model_upgrades 加载)
# 默认空 dict 时使用自适应启发式
LEAGUE_R_PARAM = {}

# 联赛特定半场进球比例 (运行时从 model_upgrades 加载, 默认 0.45)
LEAGUE_HT_RATIO = {}

# 各联赛 r 参数样本量 (运行时从 model_upgrades 加载, 用于自适应 TTG 权重)
LEAGUE_R_N = {}

# P-B: 联赛特定 Dixon-Coles ρ (运行时从 historical_matches 低比分格 MLE 拟合加载,
# 空 dict 时 dynamic_dc_rho 走原有启发式, 零变化)
LEAGUE_RHO_PARAM = {}

# P-C: BP混合权重 w (DC矩阵与二元泊松矩阵的混合比, 运行时联赛级 MLE 拟合加载,
# 空 dict 时保持 0.5 固定混合, 零变化; 拟合在联赛ρ已固定的残差上进行)
LEAGUE_BP_WEIGHT = {}


def compute_dc_matrix(lam_h, lam_a, use_negbin=True, use_dc=True, league=None,
                      mu=None, upgrades=None):
    """计算比分概率矩阵 (10×10 + 负二项 + Dixon-Coles + 二元泊松)

    Args:
        mu: 模型升级对象 (提供 bp_matrix), None 时跳过二元泊松混合
        upgrades: 升级开关 dict, None 时跳过二元泊松混合
    """
    # λ 入口防护 (P2 配套): 负值/非有限值钳到 0, 下游 poisson/negbin/skellam
    # 对 lam<=0 均有正确退化路径
    try:
        lam_h = float(lam_h)
        lam_a = float(lam_a)
    except (TypeError, ValueError):
        lam_h = lam_a = 0.0
    if not (math.isfinite(lam_h) and lam_h > 0):
        lam_h = 0.0
    if not (math.isfinite(lam_a) and lam_a > 0):
        lam_a = 0.0

    probs = {}
    total_lam = lam_h + lam_a
    r_param = LEAGUE_R_PARAM.get(league, 0)
    if r_param <= 0:
        r_param = max(6.0, min(14.0, 10.0 + (total_lam - 2.5) * 1.5))

    _MAX_GOALS = 10
    for i in range(_MAX_GOALS):
        for j in range(_MAX_GOALS):
            if use_negbin:
                p = negbin_pmf(i, lam_h, r=r_param) * negbin_pmf(j, lam_a, r=r_param)
            else:
                p = poisson(i, lam_h) * poisson(j, lam_a)
            probs[f"{i}-{j}"] = p

    total_p = sum(probs.values())
    if total_p > 0:
        for k in probs:
            probs[k] /= total_p

    if use_dc:
        rho = dynamic_dc_rho(lam_h, lam_a, league_rho=LEAGUE_RHO_PARAM.get(league))
        # DC tau 下限截断 (P2 修复): league 模式 rho 可达 -0.20, λ主/λ客 > 1/|rho|
        # 时 (1 + lam*rho) 为负, 负概率进入归一化会污染全矩阵。与 bayes_had
        # score_matrix 的 max(tau, 1e-9) 保护对齐; 常规 λ/rho 范围内 tau≥1 不受影响。
        if '0-0' in probs:
            probs['0-0'] *= max(1.0 - lam_h * lam_a * rho, 0.0)
        if '1-0' in probs:
            probs['1-0'] *= max(1.0 + lam_a * rho, 0.0)
        if '0-1' in probs:
            probs['0-1'] *= max(1.0 + lam_h * rho, 0.0)
        if '1-1' in probs:
            probs['1-1'] *= max(1.0 - rho, 0.0)
        total_p = sum(probs.values())
        if total_p > 0:
            for k in probs:
                probs[k] /= total_p

    # 二元泊松共同冲击混合 (依赖 mu + upgrades, 缺省时跳过)
    if mu and (upgrades or {}).get('bivariate_poisson'):
        try:
            _bp = mu.bp_matrix(lam_h, lam_a, rho=BP_RHO, max_goals=_MAX_GOALS - 1)
            if _bp:
                # P-C: 混合权重联赛化 (MLE拟合; 空表保持0.5, 零变化)
                _bw = LEAGUE_BP_WEIGHT.get(league, 0.5)
                _bw = max(0.0, min(0.5, _bw))
                for _bi in range(_MAX_GOALS):
                    for _bj in range(_MAX_GOALS):
                        _bk = f"{_bi}-{_bj}"
                        _bpv = _bp.get((_bi, _bj), 0.0)
                        if _bk in probs:
                            probs[_bk] = (1.0 - _bw) * probs[_bk] + _bw * _bpv
                _tp = sum(probs.values())
                if _tp > 0:
                    for _bk in probs:
                        probs[_bk] /= _tp
        except Exception:
            pass

    margin_probs = {}
    for k in range(-10, 11):
        margin_probs[k] = skellam_pmf(k, lam_h, lam_a)
    tail = max(0.0, 1.0 - sum(margin_probs.values()))
    pos_share = lam_h / (lam_h + lam_a) if (lam_h + lam_a) > 0 else 0.5
    margin_probs[11] = tail * pos_share
    margin_probs[-11] = tail * (1 - pos_share)

    return probs, margin_probs

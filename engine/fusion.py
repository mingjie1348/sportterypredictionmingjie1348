"""engine.fusion — 融合权重 / 可预测性评分 / 让球推断（纯函数）

从 v215_e2e.py 迁入，行为完全一致。
运行时依赖（漂移乘数）通过 drift_mult 参数注入。
"""

import math

from engine.thresholds import DIFFICULTY_WEIGHTS, GOAL_LINE_TWO_CAP_ODDS


def compute_fuse_weights(dq_score, market_probs=None, power_probs=None,
                         hist_elo=False, xg_proxy=False, ppda_stab=0.0,
                         drift_mult=None, xg_missing=False):
    """根据数据质量/方向一致性/数据精度计算四源融合权重

    参数:
      dq_score:      数据质量评分 0-100 (assess_data_quality)
      market_probs:  市场概率 [w,d,l] (用于方向一致性判断)
      power_probs:   Power方法概率
      hist_elo:      是否有历史Elo (完整时间序列, 高精度)
      xg_proxy:      xG是否为proxy占位符 (非真实Understat)
      xg_missing:    xG是否完全缺失 (既无real也无proxy, 真实性最低)
      ppda_stab:     PPDA稳定性因子 0-1
      drift_mult:    CUSUM漂移乘数 dict {'market','power','poisson','elo'} 或 None
    返回:
      [market_w, power_w, poisson_w, elo_w]
    """
    # P2: dq渐变化 — 连续过渡替代二值跳变
    # 过渡带 40→75 (dq评分分布集中在40~70, 50→80会让多数比赛停在低区分度段)
    f = max(0.0, min(1.0, (dq_score - 40) / 35.0))  # 40→0, 75→1
    # P1 标定 (时间切分: 前70%拟合 / 后30%验证, 5836/2511场):
    #   旧区间 1.5~2.0 / 0.8~1.0 / 0.3~1.2 / 0.2~1.0 → 验证 log-loss 0.9824 命中 52.8%
    #   标定值 3.00 / 2.00 / 0.30 / 0.50         → 验证 log-loss 0.9757 命中 53.5%
    #   关键结论: 赔率双源合计约 92%, 模型双源约 8% (训练/验证分别标定方向一致)
    #   下方区间在 dq 过渡带两端之间线性取值, 归一化后占比贴近标定值
    market_w  = 2.9 + (1 - f) * 0.3    # 2.9~3.2 (低质量时偏向市场)
    power_w   = 1.85 + (1 - f) * 0.25  # 1.85~2.1 (Power同样源自赔率)
    poisson_w = 0.25 + f * 0.10        # 0.25~0.35 (渐变, 消除悬崖)
    elo_w     = 0.35 + f * 0.04        # 0.35~0.39; hist_elo 时 ×1.3 → 约 0.46~0.51

    # P12+P2: xG真实性维度 — Poisson可信度按 缺失<代理<真实 分级
    # (proxy=实际进球占位, 无法反映真实攻防; missing=连占位都没有, 权重应更低)
    if xg_missing:
        poisson_w = min(poisson_w, 0.13)
    elif xg_proxy:
        poisson_w = min(poisson_w, 0.18)
    elif ppda_stab > 0.7:
        # 报告建议4: PPDA稳定时Poisson小幅加权 (仅在真实xG前提下)
        poisson_w *= 1.1

    # P8: Elo按数据精度分级
    if hist_elo:
        elo_w = min(0.60, elo_w * 1.3)   # 历史Elo高精度 → 最高0.60
    else:
        elo_w = min(elo_w, 0.35)         # 推导Elo低精度 → 上限0.35

    # P3: Power悖论修复 — 方向一致时是独立验证信号, 应加分而非减分
    if market_probs and power_probs:
        if market_probs.index(max(market_probs)) == power_probs.index(max(power_probs)):
            power_w = max(power_w, 2.1)

    # Ultra 13.4: CUSUM漂移响应 — 漂移期降权Power/Elo, 偏向市场赔率
    # 依据: v215_verify CUSUM检测到2026-08-10起准确率显著下降 (42.9%→36.8%),
    #       建议降权Power/Elo源。乘数由 predictions/drift_state.json 提供。
    # 防御 (审计 F2/F3): 乘数钳位 [0.05, 5.0]; 非有限/非法值回退 1.0。
    # 零/负乘数会产生零/负权重进入对数空间融合 (数学无意义且曾导致除零崩溃)。
    if drift_mult:
        def _dm(name):
            try:
                v = float(drift_mult.get(name, 1.0))
            except (TypeError, ValueError):
                return 1.0
            if not math.isfinite(v):
                return 1.0
            return max(0.05, min(5.0, v))

        market_w *= _dm('market')
        power_w *= _dm('power')
        poisson_w *= _dm('poisson')
        elo_w *= _dm('elo')

    return [round(market_w, 3), round(power_w, 3), round(poisson_w, 3), round(elo_w, 3)]


def infer_goal_line_from_had(had):
    """P4: HHAD让球盘口缺失/为0时, 从HAD赔率反推让球档 (收紧版)

    竞彩让球为整数档, 主胜赔率与让球数强相关:
      主胜<1.20 → 让2球(-2); <1.40 → 让1球(-1)
      客胜<1.20 → 受让2球(+2); <1.80 → 受让1球(+1)
      其余 → None (赔率均衡, 无法判断, 不按平手盘处理)
    返回: 推断的goalLine; 赔率缺失/无效/均衡均返回 None (不补 0 档)
    """
    return infer_goal_line_from_had_detail(had)['goal_line']


def infer_goal_line_from_had_detail(had):
    """同 infer_goal_line_from_had, 额外返回可追溯的反推过程

    返回 dict:
      raw       反推原始档位 (可能被封顶/丢弃; 无法反推为 None)
      goal_line 最终采用的档位 (None=跳过 HHAD)
      capped    是否发生 ±2 → ±1 封顶
      reason    诊断原因
    """
    h, a = (had or {}).get('h'), (had or {}).get('a')
    if not isinstance(h, (int, float)) or not isinstance(a, (int, float)):
        return {'raw': None, 'goal_line': None, 'capped': False,
                'reason': 'HAD赔率缺失或非数值'}
    if h <= 1 or a <= 1:
        return {'raw': None, 'goal_line': None, 'capped': False,
                'reason': 'HAD赔率非法(<=1)'}

    def _two_or_cap(raw, side_odds):
        # ±2 仅当触发侧赔率 <1.20 时保留; 否则封顶 ±1
        if side_odds < GOAL_LINE_TWO_CAP_ODDS:
            return raw, False
        return (raw // 2), True

    if h < 1.40:
        gl, capped = _two_or_cap(-2, h)
        return {'raw': -2, 'goal_line': gl, 'capped': capped,
                'reason': f'主胜@{h:.2f}' + ('(封顶)' if capped else '')}
    if h < 1.80:
        return {'raw': -1, 'goal_line': -1, 'capped': False,
                'reason': f'主胜@{h:.2f}'}
    if a < 1.40:
        gl, capped = _two_or_cap(2, a)
        return {'raw': 2, 'goal_line': gl, 'capped': capped,
                'reason': f'客胜@{a:.2f}' + ('(封顶)' if capped else '')}
    if a < 1.80:
        return {'raw': 1, 'goal_line': 1, 'capped': False,
                'reason': f'客胜@{a:.2f}'}
    # 历史库中竞彩真实盘口从不出现 0; 赔率均衡时属"无法判断", 不再当成平手盘
    return {'raw': 0, 'goal_line': None, 'capped': False,
            'reason': f'赔率均衡(主{h:.2f}/客{a:.2f}), 无法判断盘口'}


def match_difficulty_score(had_probs, poisson_probs, data_quality, agreement,
                           notes=None):
    """比赛可预测性评分 (Ultra 3.0)

    综合评估一场比赛的可预测性, 用于:
      1. 调整置信度星级
      2. 决定是否推荐(低可预测性 → 谨慎推荐)
      3. 置信度分层与复盘分析(高可预测性 → 更高星级参考)

    评分维度:
      1. 概率差距 (30%): top1-top2 概率差越大越可预测
      2. 模型一致性 (25%): 市场方向 vs 模型方向一致 → 高分
      3. 数据质量 (25%): 数据越完整越可靠
      4. 方向集中度 (20%): 概率越集中(非均匀)越可预测

    返回: 0-100 分数, 100=最可预测
    """
    # F9 防护: 概率输入不足 (len<2 无法计算 top1-top2 差距) → 0 分 + 诊断
    if not had_probs or len(had_probs) < 2:
        if notes is not None:
            notes.append('[难度] 概率输入不足(<2), 按最低可预测性0分计')
        return 0.0
    # 1. 概率差距 (0-100)
    sorted_probs = sorted(had_probs, reverse=True)
    prob_gap = sorted_probs[0] - sorted_probs[1]
    gap_score = min(100, prob_gap * 300)  # 0.33差距 → 100分

    # 2. 模型一致性 (0-100)
    consistency_score = agreement * 100

    # 3. 数据质量 (0-100)
    # 缺失不取中值兜底: 按最低档 0 计 (低质量), 并在诊断中显式记录缺失
    if isinstance(data_quality, (int, float)):
        dq_score = data_quality
    else:
        dq_score = 0
        if notes is not None:
            notes.append("[难度] 数据质量缺失, 按最低档0计入难度评分 (不取50中值)")

    # 4. 方向集中度: 熵的逆指标 (0-100)
    # 熵越低 → 概率越集中 → 越可预测
    entropy = 0
    for p in had_probs:
        if p > 0.001:
            entropy -= p * math.log2(p)
    max_entropy = math.log2(3)  # 均匀分布的熵 ≈ 1.585
    concentration_score = (1 - entropy / max_entropy) * 100

    # 加权综合
    total = (gap_score * DIFFICULTY_WEIGHTS['gap'] +
             consistency_score * DIFFICULTY_WEIGHTS['consistency'] +
             dq_score * DIFFICULTY_WEIGHTS['dq'] +
             concentration_score * DIFFICULTY_WEIGHTS['concentration'])

    return round(total, 1)

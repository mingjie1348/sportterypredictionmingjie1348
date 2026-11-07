"""engine.calibration — 概率校准纯函数（自适应 Logit 平局校准）

从 v215_e2e.py 迁入，行为完全一致。
运行时依赖（联赛平局率标定、杯赛判定、平局偏差在线反馈）通过参数注入。
"""
from __future__ import annotations

import math
import re

from .odds import odds_bin as _default_odds_bin

# 联赛平局率先验 (Ultra 7.1: 按 3099 场全量库重算; 会被 _CALIBRATION 覆盖,
# 因是可变 dict, 调用方在同一对象上写入即可生效)
LEAGUE_DRAW_RATE = {
    '韩职': 0.30, '韩K': 0.30,
    '日职': 0.26, '日乙': 0.29,
    '芬超': 0.25, '瑞超': 0.24, '挪超': 0.19, '丹超': 0.26,
    '美职': 0.22, '美职联': 0.22, '巴甲': 0.30,
    '英超': 0.26, '西甲': 0.31, '德甲': 0.27,
    '意甲': 0.21, '法甲': 0.26, '英冠': 0.29,
    # Ultra 11.3: 杯赛平局先验上调
    '欧冠': 0.22, '欧冠资格赛': 0.24, '欧冠附': 0.24,
    '欧罗巴': 0.22, '欧联': 0.22, '欧联杯': 0.22, '欧联资格赛': 0.24,
    '欧协联': 0.22, '欧协联资格赛': 0.24,
    '中超': 0.26, '亚冠': 0.25,
    'default': 0.25,
}

# 杯赛平局先验 (回测定参 2026-08): 仅作兜底, 主要依赖标定值
CUP_DRAW_BASE = 0.20


def _default_is_cup_league(name):
    """默认杯赛判定 — 从 cup_leg_penalty 复用, 失败时保守返回 False"""
    try:
        from cup_leg_penalty import is_cup_competition
        return is_cup_competition(name)
    except Exception:
        return False


def calibrate_probabilities(probs, source='poisson', lam_total=None, lam_h=None, lam_a=None,
                            league=None, draw_odds=None,
                            league_draw_rate=None, cup_draw_base=None,
                            is_cup_league_fn=None, draw_bias=0.0):
    """概率校准 — 自适应 Logit 校准 (Ultra 5.0 → 6.3 平局增强)

    原理: 泊松/负二项模型系统性地低估平局概率, 用 Logit 空间平移修正:
      logit(P_cal) = logit(P_raw) + shift

    参数:
      probs: [P_win, P_draw, P_lose] 原始概率 (和为 1)
      source: 'poisson' 或 'market'
      lam_total: 总进球期望 λ (用于自适应平局目标)
      lam_h / lam_a: 主客进球期望 λ (用于 λ 接近检测)
      league_draw_rate: 联赛平局率标定 dict (默认模块级 LEAGUE_DRAW_RATE)
      cup_draw_base: 杯赛平局先验 (默认模块级 CUP_DRAW_BASE)
      is_cup_league_fn: 杯赛判定函数 (默认 cup_leg_penalty.is_cup_competition)
      draw_bias: 平局偏差在线反馈修正量 (默认 0.0, 由调用方查库获得)
    返回:
      [P_win_cal, P_draw_cal, P_lose_cal] 校准后概率 (归一化)
    """
    if league_draw_rate is None:
        league_draw_rate = LEAGUE_DRAW_RATE
    if cup_draw_base is None:
        cup_draw_base = CUP_DRAW_BASE
    if is_cup_league_fn is None:
        is_cup_league_fn = _default_is_cup_league

    p_w, p_d, p_l = probs

    # Ultra 5.0: 自适应平局目标 (λ=1.5→0.32, λ=2.5→0.27, λ=3.5→0.22)
    if lam_total is not None:
        target_draw = max(0.20, min(0.35, 0.27 - (lam_total - 2.5) * 0.05))
    else:
        target_draw = 0.27

    # Ultra 6.4: 联赛平局率先验 (杯赛不走此块, 见下方 CUP_DRAW_BASE)
    if league and not is_cup_league_fn(league):
        league_rate = league_draw_rate.get(league, league_draw_rate.get('default'))
        if league_rate:
            target_draw = 0.7 * target_draw + 0.3 * league_rate

    # Ultra 11.3 / 12.0: 杯赛平局先验 (固定兜底 + 势均力敌微调)
    _is_cup = is_cup_league_fn(league) if league else False
    if _is_cup:
        _cup_rate = league_draw_rate.get(league) or cup_draw_base
        target_draw = 0.5 * target_draw + 0.5 * _cup_rate
        if lam_h is not None and lam_a is not None and abs(lam_h - lam_a) < 0.40:
            target_draw += 0.01

    # 平赔信号: <3.4 → +2pp, >4.0 → -1pp
    if draw_odds and draw_odds > 1.5:
        if draw_odds < 3.4:
            target_draw += 0.02
        elif draw_odds > 4.0:
            target_draw -= 0.01

    # Ultra 6.5: 平局偏差在线反馈 (有界 ±0.03, 由调用方提供)
    target_draw += draw_bias

    # 回测定参: 杯赛上限 0.28 (杯赛实际平局率低, 0.36/0.40 会严重高估)
    _cap = 0.28 if _is_cup else 0.36
    target_draw = max(0.18, min(_cap, target_draw))

    def _logit(p):
        p = max(0.001, min(0.999, p))
        return math.log(p / (1 - p))

    def _sigmoid(x):
        return 1.0 / (1.0 + math.exp(-max(-20, min(20, x))))

    # 平局校准: shift 量与低估程度成正比
    draw_gap = max(0, target_draw - p_d)

    if source == 'poisson':
        shift = min(0.65, draw_gap * 2.5)
    elif source == 'market':
        # Ultra 6.2: 市场源赔率本身压平局, 需更强校准
        shift = min(0.65, draw_gap * 3.0)
    else:
        shift = min(0.55, draw_gap * 2.5)

    # Ultra 6.3: 两队 λ 接近时额外平局加成
    if lam_h is not None and lam_a is not None:
        lam_diff = abs(lam_h - lam_a)
        if lam_diff < 0.15:
            shift = min(0.65, shift + 0.25)
        elif lam_diff < 0.30:
            shift = min(0.60, shift + 0.15)

    logit_w = _logit(p_w)
    logit_d = _logit(p_d) + shift
    logit_l = _logit(p_l)

    p_w_new = _sigmoid(logit_w)
    p_d_new = _sigmoid(logit_d)
    p_l_new = _sigmoid(logit_l)

    # Ultra 6.3: 最低平局概率保底
    p_d_new = max(0.18, p_d_new)
    p_w_new = max(0.01, p_w_new)
    p_l_new = max(0.01, p_l_new)
    total = p_w_new + p_d_new + p_l_new
    return [p_w_new / total, p_d_new / total, p_l_new / total]


def post_fusion_draw_calibration(probs, had, league, calibration=None,
                                 league_param_fn=None, odds_bin_fn=None):
    """融合后平局校准 — 双信号(主赔+平赔)数据驱动修正

    参数:
      probs: [pw, pd, pl] 融合后概率
      had: 体彩HAD赔率dict {'h':, 'd':, 'a':}
      league: 联赛名
      calibration: 历史标定数据 dict (_CALIBRATION), None 时直接返回原概率
      league_param_fn: (league, key, default) -> value
      odds_bin_fn: 赔率分箱函数, 默认 engine.odds.odds_bin

    返回: [pw, pd, pl] 校准后概率
    """
    if not calibration or not had or 'h' not in had:
        return probs
    if odds_bin_fn is None:
        odds_bin_fn = _default_odds_bin

    pw, pd, pl = probs
    home_odds = had.get('h', 0)
    draw_odds = had.get('d', 0)
    away_odds = had.get('a', 0)

    if home_odds <= 1:
        return probs

    # --- 1. 主赔区间历史平局率 ---
    h_label = odds_bin_fn(home_odds)
    h_draw_cal = calibration.get('draw_by_odds_range', {}).get(h_label) if h_label else None

    # --- 2. 平赔区间历史平局率 (主信号, 相关性最强) ---
    d_label = None
    for lo, hi, lbl in [(2.5, 3.0, '2.5-3.0'), (3.0, 3.3, '3.0-3.3'),
                         (3.3, 3.5, '3.3-3.5'), (3.5, 4.0, '3.5-4.0'), (4.0, 99, '4.0+')]:
        if draw_odds > 1 and lo <= draw_odds < hi:
            d_label = lbl
            break
    d_draw_cal = calibration.get('draw_by_d_odds_range', {}).get(d_label) if d_label else None

    # --- 3. 综合目标平局率 ---
    # Ultra 6.9: 主赔信号40% (反映竞技平衡), 平赔信号30%, 联赛先验30%
    # (6.8原始版平赔权重50%过高, 会压制主赔信号导致过度下调)
    targets = []
    weights = []

    h_draw_rate = None
    if h_draw_cal and h_draw_cal.get('sample', 0) >= 20:
        h_draw_rate = h_draw_cal['actual_draw_rate']
        targets.append(h_draw_rate)
        weights.append(0.40)

    if d_draw_cal and d_draw_cal.get('sample', 0) >= 15:
        targets.append(d_draw_cal['actual_draw_rate'])
        weights.append(0.30)

    league_draw_rate = league_param_fn(league, 'd_rate', None) if league_param_fn else None
    if league_draw_rate:
        lg_val = league_draw_rate / 100.0 if league_draw_rate > 1 else league_draw_rate
        targets.append(lg_val)
        weights.append(0.30)

    if not targets:
        return probs

    # 加权平均
    total_w = sum(weights)
    target_draw = sum(t * w for t, w in zip(targets, weights)) / total_w

    # 主赔信号下限保护: 如果主赔信号高于加权目标, 取两者平均
    # (防止平赔/联赛先验拉低主赔识别出的高平局率比赛)
    if h_draw_rate and h_draw_rate > target_draw:
        target_draw = (target_draw + h_draw_rate) / 2.0

    # --- 4. 势均力敌加成 ---
    # 主客赔接近时(|h-a|<0.3), 平局概率更高
    is_close = abs(home_odds - away_odds) < 0.3 if away_odds > 1 else False
    if is_close:
        target_draw = min(0.40, target_draw + 0.03)

    # Ultra 8.0: 联赛专项平局修正 (29场回归: 瑞超HAD 0%, 历史平局率高)
    if league in ('瑞超', '韩职'):
        target_draw = min(0.42, target_draw + 0.05)

    # --- 5. 计算偏差gap ---
    gap = target_draw - pd

    # 势均力敌接近比赛额外加成: 当top-2概率差<8pp且在平局高发区间时
    # Ultra 8.0: 阈值从0.06放宽至0.08 (29场回归: 平局召回率仅9%, 需扩大触发范围)
    sorted_probs = sorted([pw, pd, pl], reverse=True)
    top2_gap = sorted_probs[0] - sorted_probs[1]
    is_competitive = 2.0 <= home_odds <= 3.5 and top2_gap < 0.08

    # 双向校准: gap > 0.01 上调, gap < -0.02 下调
    # 势均力敌接近比赛: 即使gap小也做修正 (因为历史偏差大)
    if abs(gap) < 0.01 and not is_competitive:
        return probs

    # --- 6. 有界修正 ---
    # Ultra 8.0: 上调修正比例70%→80%, 上限12pp→15pp (29场回归: 平局低估仍严重)
    if gap > 0 or (is_competitive and gap >= -0.02):
        # 势均力敌接近比赛: 最小修正3pp (确保平局得到足够权重)
        # 修复: 原 `gap > 0 or is_competitive` 在 gap<-0.02(模型已高估平局)时仍强制+3pp,
        # 加剧高估; 改为仅当 gap 未显著为负时才施加最小上调
        base_correction = gap * 0.80 if gap > 0 else 0
        correction = min(0.15, base_correction)
        if is_competitive:
            correction = max(correction, 0.03)  # 最小3pp上调
            correction = min(0.15, correction)
        # 平赔偏差大时额外增强
        d_bias = d_draw_cal.get('draw_bias', 0) if d_draw_cal else 0
        h_bias = h_draw_cal.get('draw_bias', 0) if h_draw_cal else 0
        if (d_bias > 0.05 or h_bias > 0.04) and not is_close:
            correction = min(0.17, correction + 0.02)
    else:
        correction = max(-0.08, gap * 0.50)

    # --- 7. 应用修正 ---
    pd_new = pd + correction

    # 从pw和pl中按比例分配/回收
    total_non_draw = pw + pl
    if total_non_draw > 0:
        pw_share = pw / total_non_draw
        pl_share = pl / total_non_draw
        pw_new = pw - correction * pw_share
        pl_new = pl - correction * pl_share
    else:
        pw_new = pw - correction * 0.5
        pl_new = pl - correction * 0.5

    # --- 8. 平局概率下限: 不低于目标的85% (Ultra 8.0: 80%→85%) ---
    draw_floor = target_draw * 0.85
    if pd_new < draw_floor:
        deficit = draw_floor - pd_new
        pd_new = draw_floor
        non_draw = pw_new + pl_new
        if non_draw > 0:
            pw_new -= deficit * (pw_new / non_draw)
            pl_new -= deficit * (pl_new / non_draw)
        else:
            pw_new -= deficit * 0.5
            pl_new -= deficit * 0.5

    # --- 9. 平局概率上限: 不超过45% (防止过度修正) ---
    if pd_new > 0.45:
        excess = pd_new - 0.45
        pd_new = 0.45
        pw_new += excess * 0.5
        pl_new += excess * 0.5

    # --- 10. 边界保护 + 归一化 ---
    pw_new = max(0.05, min(0.85, pw_new))
    pd_new = max(0.08, min(0.50, pd_new))
    pl_new = max(0.05, min(0.85, pl_new))

    s = pw_new + pd_new + pl_new
    if s > 0:
        pw_new, pd_new, pl_new = pw_new / s, pd_new / s, pl_new / s

    return [pw_new, pd_new, pl_new]


def post_fusion_hhad_draw_calibration(probs, had, hhad, handicap, league,
                                      calibration=None, hhad_calib=None):
    """融合后让球平局校准 — 针对-1/-2/+1/+2盘口的让平率修正

    参数:
      probs: [pw, pd, pl] 融合后HHAD概率 (让胜/让平/让负)
      had: 体彩HAD赔率dict {'h':, 'd':, 'a':}
      hhad: 体彩HHAD赔率dict {'h':, 'd':, 'a':}
      handicap: 让球数 (负数表示主队让球, 如-1表示主队让1球)
      league: 联赛名
      calibration: 历史标定数据 (_CALIBRATION), None 时直接返回原概率
      hhad_calib: HHAD 专项标定 (_HHAD_CALIB), None 时跳过 Step 10

    返回: [pw, pd, pl] 校准后概率
    """
    # 支持的盘口: -1, -2, +1, +2
    # handicap为整数, 标定数据key带符号前缀(如'+1', '-1')
    if handicap is None:
        return probs
    hcap_key = str(handicap) if handicap < 0 else f'+{handicap}'
    if not calibration or hcap_key not in ('-1', '-2', '+1', '+2'):
        return probs

    if not had or 'h' not in had:
        return probs

    pw, pd, pl = probs
    home_odds = had.get('h', 0)
    if home_odds <= 1:
        return probs

    # 获取该盘口的标定数据
    hcap_data = calibration.get('hcap_calibration', {}).get(hcap_key, {})
    if not hcap_data:
        return probs

    # --- 1. 按HAD主赔区间获取历史让平率 ---
    h_label = None
    for lo, hi, lbl in [(1.0, 1.3, '1.0-1.3'), (1.3, 1.5, '1.3-1.5'),
                         (1.5, 1.8, '1.5-1.8'), (1.8, 2.0, '1.8-2.0'),
                         (2.0, 2.5, '2.0-2.5'), (2.5, 99, '2.5+')]:
        if lo <= home_odds < hi:
            h_label = lbl
            break

    hcap_cal = hcap_data.get('by_range', {}).get(h_label) if h_label else None

    # --- 2. 按联赛获取让平率 ---
    # 标定数据中联赛名不含赛季后缀(如'挪超'), 而引擎传入含后缀(如'挪超_2026')
    # 先精确匹配, 再尝试去后缀匹配
    lg_hcap = hcap_data.get('by_league', {}).get(league)
    if not lg_hcap and league:
        lg_short = re.sub(r'_\d{4}(-\d{2})?$', '', league)
        if lg_short != league:
            lg_hcap = hcap_data.get('by_league', {}).get(lg_short)

    # --- 3. 综合目标让平率 ---
    # 赔率区间信号55% (直接反映该赔率档的让平频率), 联赛信号45%
    targets = []
    weights = []

    if hcap_cal and hcap_cal.get('sample', 0) >= 10:
        targets.append(hcap_cal['actual_draw_rate'])
        weights.append(0.55)

    if lg_hcap and lg_hcap.get('sample', 0) >= 10:
        targets.append(lg_hcap['draw_rate'])
        weights.append(0.45)

    if not targets:
        return probs

    total_w = sum(weights)
    target_draw = sum(t * w for t, w in zip(targets, weights)) / total_w

    # --- 4. 计算偏差 ---
    gap = target_draw - pd

    # 双向校准: gap > 0.01 上调(模型低估), gap < -0.02 下调(模型高估)
    # -1/-2球: 历史显示系统性低估(正偏差为主)
    # +1球: 历史显示系统性高估(负偏差, 2.5-3.5区间-3.8pp)
    if abs(gap) < 0.01:
        return probs

    # --- 5. 有界修正 ---
    draw_bias = hcap_cal.get('draw_bias', 0) if hcap_cal else 0

    if gap > 0:
        # 上调: 65% of gap, cap 10pp
        correction = min(0.10, gap * 0.65)
        # 赔率偏差大时额外增强
        if draw_bias > 0.04:
            correction = min(0.12, correction + 0.015)
    else:
        # 下调: 50% of gap (更保守), cap 8pp
        correction = max(-0.08, gap * 0.50)

    # --- 6. 应用修正 ---
    pd_new = pd + correction

    # 从pw和pl中按比例分配
    total_non_draw = pw + pl
    if total_non_draw > 0:
        pw_share = pw / total_non_draw
        pl_share = pl / total_non_draw
        pw_new = pw - correction * pw_share
        pl_new = pl - correction * pl_share
    else:
        pw_new = pw - correction * 0.5
        pl_new = pl - correction * 0.5

    # --- 7. 让平概率下限: 不低于目标的75% ---
    draw_floor = target_draw * 0.75
    if pd_new < draw_floor:
        deficit = draw_floor - pd_new
        pd_new = draw_floor
        non_draw = pw_new + pl_new
        if non_draw > 0:
            pw_new -= deficit * (pw_new / non_draw)
            pl_new -= deficit * (pl_new / non_draw)
        else:
            pw_new -= deficit * 0.5
            pl_new -= deficit * 0.5

    # --- 8. 让平概率上限: 不超过40% (让平概率天然低于HAD平局) ---
    if pd_new > 0.40:
        excess = pd_new - 0.40
        pd_new = 0.40
        pw_new += excess * 0.5
        pl_new += excess * 0.5

    # --- 9. 边界保护 + 归一化 ---
    pw_new = max(0.05, min(0.85, pw_new))
    pd_new = max(0.08, min(0.45, pd_new))
    pl_new = max(0.05, min(0.85, pl_new))

    s = pw_new + pd_new + pl_new
    if s > 0:
        pw_new, pd_new, pl_new = pw_new / s, pd_new / s, pl_new / s

    # ===== Step 10: HHAD穿盘/输盘规律二次校准 (Ultra 10.4) =====
    # 基于4412场历史数据: Skellam分布系统性高估走水概率(偏差-9.2pp)
    # 同时按盘口和联赛做更精细校准, 与上层_CALIBRATION校准叠加
    if hhad_calib:
        hhad_analysis = hhad_calib.get('hhad_analysis', {})
        implied_vs_actual = hhad_analysis.get('implied_vs_actual', {})

        # 1. 整体隐含偏差: Skellam高估走水
        push_bias_pp = implied_vs_actual.get('push', {}).get('bias_pp', 0)

        # 2. 按盘口区间 (handicap为整数, 转为HHAD浮点key)
        hhad_gl_key = f'{float(handicap):.1f}'
        gl_data = hhad_analysis.get('by_goal_line', {}).get(hhad_gl_key, {})

        # 3. 按联赛
        lg_hhad = hhad_analysis.get('by_league', {}).get(league)
        if not lg_hhad and league:
            lg_short = re.sub(r'_\d{4}(-\d{2})?$', '', league)
            if lg_short != league:
                lg_hhad = hhad_analysis.get('by_league', {}).get(lg_short)

        # 构建二次校准目标
        hhad_targets = []
        hhad_weights = []

        # 整体偏差信号(权重30%): bias -9.2pp → 实际走水率更低
        if push_bias_pp < -3:
            adjusted_push = pd_new + push_bias_pp / 100.0 * 0.5  # 保守50%
            hhad_targets.append(adjusted_push)
            hhad_weights.append(0.30)

        # 盘口区间信号(权重40%)
        gl_push = gl_data.get('push', {}) if gl_data else {}
        if gl_push and gl_push.get('n', 0) >= 50:
            actual_push_rate = gl_push.get('pct', 0)
            if actual_push_rate > 0:
                hhad_targets.append(actual_push_rate)
                hhad_weights.append(0.40)

        # 联赛信号(权重30%)
        if lg_hhad and lg_hhad.get('n', 0) >= 20:
            lg_push_rate = lg_hhad.get('push_rate', 0)
            if lg_push_rate > 0:
                hhad_targets.append(lg_push_rate)
                hhad_weights.append(0.30)

        if hhad_targets:
            total_hw = sum(hhad_weights)
            hhad_target_draw = sum(t * w for t, w in zip(hhad_targets, hhad_weights)) / total_hw

            # 二次校准偏差
            gap2 = hhad_target_draw - pd_new
            if abs(gap2) >= 0.01:
                # 保守修正: 40% of gap, cap 5pp
                correction2 = max(-0.05, min(0.05, gap2 * 0.40))
                pd_new += correction2
                # 从pw和pl按比例分配
                total_non_draw = pw_new + pl_new
                if total_non_draw > 0:
                    pw_share = pw_new / total_non_draw
                    pl_share = pl_new / total_non_draw
                    pw_new -= correction2 * pw_share
                    pl_new -= correction2 * pl_share
                else:
                    pw_new -= correction2 * 0.5
                    pl_new -= correction2 * 0.5

                # 重新边界保护 + 归一化
                pw_new = max(0.05, min(0.85, pw_new))
                pd_new = max(0.08, min(0.45, pd_new))
                pl_new = max(0.05, min(0.85, pl_new))
                s2 = pw_new + pd_new + pl_new
                if s2 > 0:
                    pw_new, pd_new, pl_new = pw_new / s2, pd_new / s2, pl_new / s2

    # ===== Step 11: 让平概率虚高下修 (Ultra 11.4, 专项回归 2026-08-06) =====
    # 回归发现(51场HHAD): 模型平均让平概率27.1% vs 实际让平率15.7%, 让平概率虚高超11pp
    # 且让平零判别度(实际让平场26.1% vs 总体27.1%, 无差异)
    # 修正: 让平概率向实测让平率上沿(~20%)收敛, 差额等比分配给让胜/让负
    # 效果: 不改变方向选择(让平从未为argmax), 但修正让胜/让负概率欠自信偏差
    #       提升方向概率准确性 → 改善EV/置信度标定
    # 说明: 与其他Step的"上调让平"逻辑不同, 本步专门处理让平虚高的回归发现
    HHAD_DRAW_DEFLATE_TARGET = 0.20   # 实测让平率15.7%, 取上沿20%作为目标
    HHAD_DRAW_DEFLATE_STRENGTH = 0.5  # 修正强度: 只修正50%偏差, 保守
    if pd_new > HHAD_DRAW_DEFLATE_TARGET:
        _excess = pd_new - HHAD_DRAW_DEFLATE_TARGET
        _corr = _excess * HHAD_DRAW_DEFLATE_STRENGTH
        pd_new -= _corr
        _dd_tot = pw_new + pl_new
        if _dd_tot > 0:
            pw_new += _corr * (pw_new / _dd_tot)
            pl_new += _corr * (pl_new / _dd_tot)
        else:
            pw_new += _corr * 0.5
            pl_new += _corr * 0.5
        # 边界保护 + 归一化
        pw_new = max(0.05, min(0.85, pw_new))
        pd_new = max(0.08, min(0.45, pd_new))
        pl_new = max(0.05, min(0.85, pl_new))
        _dd_s = pw_new + pd_new + pl_new
        if _dd_s > 0:
            pw_new, pd_new, pl_new = pw_new / _dd_s, pd_new / _dd_s, pl_new / _dd_s

    # ===== Step 12: 方向概率欠自信上调 (Ultra 11.5, 专项回归 2026-08-06) =====
    # 回归发现(51场HHAD): 方向概率整体欠自信, 实测定向概率(P)系统性低于实际命中率
    # 校准曲线: 实际命中率在多个P档均>预测P(欠自信), 低档P<40%实际命中53% vs 预测31%
    # 修正: 概率尺度校准 f(p)=p^r (r<1增强高概率, 压缩低概率), 等比归一化
    # 效果: 单调变换保持方向排序不变 → 不改变方向命中率, 但提升概率校准(Brier/ECE)
    #       及EV/置信度标定精度
    # 说明: 幂变换是单调的, 不会翻转argmax; 方向命中率由特征排序决定, 非概率尺度
    HHAD_UC_POWER = 0.85   # 幂指数 r<1 = 欠自信上调 (增强高概率方向)
    pw_new = pw_new ** HHAD_UC_POWER
    pd_new = pd_new ** HHAD_UC_POWER
    pl_new = pl_new ** HHAD_UC_POWER
    _uc_s = pw_new + pd_new + pl_new
    if _uc_s > 0:
        pw_new, pd_new, pl_new = pw_new / _uc_s, pd_new / _uc_s, pl_new / _uc_s

    return [pw_new, pd_new, pl_new]

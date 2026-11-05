"""engine.calibration — 概率校准纯函数（自适应 Logit 平局校准）

从 v215_e2e.py 迁入，行为完全一致。
运行时依赖（联赛平局率标定、杯赛判定、平局偏差在线反馈）通过参数注入。
"""
from __future__ import annotations

import math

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

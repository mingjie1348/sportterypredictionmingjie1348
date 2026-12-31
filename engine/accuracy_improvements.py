"""engine.accuracy_improvements — 依据 verify_history 准确度评估的 6 项生产改进门控。

全部为纯函数与显式阈值，按 2026-12-30 评估报告 predictions/model_accuracy_eval.json 定参：
  1. 恢复平局通道（p_d>=30% 且平赔有支撑时允许/扶正平局主推）
  2. 收紧高置信上界（对称封顶 68%，客队强队 65%，实测 0.7-0.8 档命中仅 57.4%）
  3. 总进球 4/5/7+ 尾部候选门控（只改主推档位，不改概率分布）
  4. 比分 Top1 去集中（1-1 收缩 0.90，历史 Top1 命中 8.42%→8.66%，1-1 占比 46.5%→17.1%）
  5. 联赛分层风险封顶 + 平局风险难度折扣
  6. 市场锚基线收敛与统计显著偏离门槛

回滚点：predictions/backups/accuracy_v2_20261230/。
"""
from __future__ import annotations

# --- 1. 平局通道 ---
DRAW_CHANNEL_MIN_P = 0.30
DRAW_CHANNEL_D_ODDS_MIN = 2.50
DRAW_CHANNEL_D_ODDS_MAX = 3.80
DRAW_CHANNEL_MAX_GAP = 0.08      # p_d 与最高胜/负概率之差上限
DRAW_CHANNEL_ALIGN_EPS = 0.005   # 扶正为 argmax 的最小领先量

# --- 2. 高置信上界 (历史扫描 0.65/0.68 全局 Brier 0.5835 < 0.70 的 0.5839) ---
HAD_SIDE_CAP = 0.68
AWAY_FAV_CAP = 0.65
AWAY_FAV_P_MIN = 0.60
AWAY_FAV_ODDS_MAX = 2.00
AWAY_FAV_STAR_CAP = 4.0

# --- 3. 总进球尾部门控 ---
TTG_TAIL_MIN_MASS = 0.52
TTG_TAIL_MIN_LAM = 3.0
TTG_TAIL_MAX_GAP = 0.02

# --- 4. 比分 Top1 去集中 ---
CRS_TOP1_KEY = '1-1'
CRS_TOP1_SHRINK = 0.90
CRS_TOP1_MIN_P = 0.125

# --- 5. 联赛分层与难度 ---
LEAGUE_RISK_CAP_STRICT = {'英冠', '法甲', '日职', '美职', '巴甲'}  # 3.5★
LEAGUE_RISK_CAP_MODERATE = {'英超', '西甲', '欧罗巴', '荷甲'}       # 4.0★
DRAW_DIFFICULTY_DISCOUNT = 0.35

# --- 6. 市场锚基线 ---
ANCHOR_MODEL_WEIGHT_CAP = 0.45
DEVIATION_MIN_EDGE = 0.15
DEVIATION_MIN_AGREEMENT = 0.60
DEVIATION_MIN_DQ = 70
DEVIATION_MIN_PICK_P = 0.35


def _valid_positive(v):
    try:
        return float(v) > 0
    except (TypeError, ValueError):
        return False


def draw_odds_supported(had):
    """平赔是否构成平局通道的支撑信号。"""
    if not had or not _valid_positive(had.get('d')):
        return False
    return DRAW_CHANNEL_D_ODDS_MIN <= float(had['d']) <= DRAW_CHANNEL_D_ODDS_MAX


def cap_extreme_probabilities(probs, had=None):
    """对称收紧主客极端概率，溢出质量主要回补平局。

    返回 (new_probs, applied)。仅对胜/负单项生效，不改变三者次序。
    """
    pw, pd, pl = [float(x) for x in probs]
    cap = HAD_SIDE_CAP
    away_odds = (had or {}).get('a')
    if (pl > AWAY_FAV_P_MIN and _valid_positive(away_odds)
            and float(away_odds) < AWAY_FAV_ODDS_MAX):
        cap = AWAY_FAV_CAP
    changed = False
    for side, val in ((0, pw), (2, pl)):
        if val <= cap:
            continue
        excess = val - cap
        if side == 0:
            pw = cap
            pd += excess * 0.65
            pl += excess * 0.35
        else:
            pl = cap
            pd += excess * 0.65
            pw += excess * 0.35
        changed = True
    s = pw + pd + pl
    if s <= 0:
        return list(probs), False
    return [pw / s, pd / s, pl / s], changed


def apply_draw_channel(probs, had):
    """恢复平局主推通道。

    条件：p_d>=30% 且平赔有支撑，且 p_d 与最高胜/负概率差 <=8pp。
    满足时把平局扶正为唯一 argmax（不超过 8.5pp 质量守恒重分配），
    使主推方向与概率分布保持一致。返回 (new_probs, triggered, reason)。
    """
    pw, pd, pl = [float(x) for x in probs]
    if not draw_odds_supported(had) or pd < DRAW_CHANNEL_MIN_P:
        return list(probs), False, ''
    other_max = max(pw, pl)
    original_gap = max(0.0, other_max - pd)  # 诊断文本用触发前 gap, 避免负差/变异后自证
    if other_max - pd > DRAW_CHANNEL_MAX_GAP:
        return list(probs), False, ''
    if pd < other_max + DRAW_CHANNEL_ALIGN_EPS:
        delta = other_max + DRAW_CHANNEL_ALIGN_EPS - pd
        other_total = pw + pl
        if other_total > 0:
            pw -= delta * (pw / other_total)
            pl -= delta * (pl / other_total)
        else:
            pw -= delta * 0.5
            pl -= delta * 0.5
        pd += delta
        pw, pd, pl = max(0.01, pw), max(0.01, pd), max(0.01, pl)
        s = pw + pd + pl
        pw, pd, pl = pw / s, pd / s, pl / s
    reason = (f'平局通道: p_d={pd:.1%}>=30% 且平赔{float(had["d"]):.2f}有支撑, '
              f'与最高胜/负差{original_gap:.1%}<=8pp→主推平')
    return [pw, pd, pl], True, reason


def draw_channel_exempt(probs, had):
    """平局风险豁免：p_d>=30% 且平赔有支撑时，不被回跟热门/低置信护栏强行改写。"""
    pw, pd, pl = [float(x) for x in probs]
    return bool(draw_odds_supported(had) and pd >= DRAW_CHANNEL_MIN_P)


def apply_ttg_tail_gate(goals_probs, lam_total):
    """总进球 4/5/7+ 尾部候选门控（只改 main 档位，不改概率分布）。

    返回 (main_key, gate_info)；未触发时 gate_info['applied']=False。
    """
    keys = ['0球', '1球', '2球', '3球', '4球', '5球', '6球', '7+球']
    vals = [float(goals_probs.get(k, 0.0)) for k in keys]
    base_main = max(range(8), key=lambda i: vals[i])
    tail = vals[4:]
    tail_mass = sum(tail)
    tail_idx = 4 + max(range(4), key=lambda i: tail[i])
    info = {'applied': False, 'tail_mass': round(tail_mass, 4), 'baseline': keys[base_main]}
    if (float(lam_total) >= TTG_TAIL_MIN_LAM
            and tail_mass >= TTG_TAIL_MIN_MASS
            and tail[tail_idx - 4] >= vals[base_main] - TTG_TAIL_MAX_GAP):
        if tail_idx != base_main:
            info['applied'] = True
            info['reason'] = (f'尾部合计{tail_mass:.1%}>=52% 且最强尾部档'
                              f'{keys[tail_idx]}距主档<={TTG_TAIL_MAX_GAP * 100:.0f}pp')
        return keys[tail_idx], info
    return keys[base_main], info


def diversify_score_top1(scores):
    """降低比分 Top1 的 1-1 集中度（CRS 专有网格，质量守恒）。

    仅当 1-1 为 Top1 且 p>12.5% 时收缩至 0.90；差额按全比分矩阵其余比分原比例
    回填，再按新分布重排 top3_filtered / high_top3 / top5_raw。
    scores['all_probs'] 在 CRS 链路上是「展示网格」(已融合比分盘)，本函数会
    原地改写它；HAD/HHAD/TTG/HAFU 的共享矩阵与 poisson_wdl/hhad_wdl 不受影响。
    """
    if not isinstance(scores, dict):
        return scores, False
    grid = scores.get('all_probs')
    if not isinstance(grid, dict) or CRS_TOP1_KEY not in grid:
        return scores, False
    p11 = float(grid[CRS_TOP1_KEY])
    if p11 <= CRS_TOP1_MIN_P:
        return scores, False
    top = sorted(grid.items(), key=lambda kv: kv[1], reverse=True)
    if top[0][0] != CRS_TOP1_KEY:
        return scores, False
    new_p11 = p11 * CRS_TOP1_SHRINK
    delta = p11 - new_p11
    rest_total = sum(p for s, p in grid.items() if s != CRS_TOP1_KEY)
    if rest_total <= 0:
        return scores, False
    new_grid = dict(grid)
    new_grid[CRS_TOP1_KEY] = new_p11
    for s, p in grid.items():
        if s != CRS_TOP1_KEY:
            new_grid[s] = p + delta * (p / rest_total)
    scores['all_probs'] = new_grid
    ordered = sorted(new_grid.items(), key=lambda kv: kv[1], reverse=True)
    for field, n in (('top3_filtered', 3), ('high_top3', 3), ('top5_raw', 5)):
        if field in scores:
            scores[field] = [[s, round(p * 100, 1)] for s, p in ordered[:n]]
    scores['score_top1_diversified'] = True
    return scores, True


def league_risk_cap(league, current_score):
    """负 ROI 聚集联赛的星级风险封顶。"""
    if league in LEAGUE_RISK_CAP_STRICT:
        return min(current_score, 3.5), league in LEAGUE_RISK_CAP_STRICT and current_score > 3.5
    if league in LEAGUE_RISK_CAP_MODERATE:
        return min(current_score, 4.0), league in LEAGUE_RISK_CAP_MODERATE and current_score > 4.0
    return current_score, False


def draw_difficulty_discount(difficulty, had_probs):
    """高平局概率场下调可预测性评分，使星级封顶更贴合真实命中。"""
    try:
        pd = float(had_probs[1])
    except (TypeError, ValueError, IndexError):
        return difficulty
    return round(float(difficulty) * (1.0 - DRAW_DIFFICULTY_DISCOUNT * pd), 1)


def anchor_deviation_significant(edge, model_agreement, dq_score, pick_prob):
    """偏离市场锚热门是否具备统计显著支撑（其余情形回跟市场锚）。"""
    try:
        return bool(edge >= DEVIATION_MIN_EDGE
                    and float(model_agreement or 0) >= DEVIATION_MIN_AGREEMENT
                    and float(dq_score or 0) >= DEVIATION_MIN_DQ
                    and float(pick_prob or 0) >= DEVIATION_MIN_PICK_P)
    except (TypeError, ValueError):
        return False

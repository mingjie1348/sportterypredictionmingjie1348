#!/usr/bin/env python3
"""SWOT融合脚本 v3 - 将SWOT数据融合到预测结果中

对于有SWOT数据的场次: 进行完整融合
对于无SWOT数据的场次: 标记为"无SWOT数据", 不调整置信度
"""

import json
import os
import re
from datetime import datetime

from engine.confidence import calibrate_hit_rate
from engine.cross_market import refresh_cross_market_after_swot
from engine.formatting import format_stars, stars_to_score
from engine.math import kelly_criterion

# Ultra-Opt: 通用路径 — 优先 SPORTTERY_WORKSPACE 环境变量, 缺省脚本所在目录
# (旧版硬编码 '/workspace/predictions' 为Linux路径, Windows上找不到文件)
_WORKSPACE = os.environ.get('SPORTTERY_WORKSPACE') or os.path.dirname(os.path.abspath(__file__))
PREDICTIONS_DIR = os.path.join(_WORKSPACE, 'predictions')
SWOT_DATA_FILE = os.path.join(PREDICTIONS_DIR, 'swot_data_refreshed.json')

# ===== SWOT概率调整参数 (Ultra 6.4) =====
# SWOT不再只调置信度, 而是直接在胜/负之间迁移概率质量, 平局不受影响
# (本系统平局本就系统性低估, 不能让SWOT调整再侵蚀平局概率)
SWOT_SHIFT_PER_POINT = 0.0025  # 每评分点 → 概率迁移0.25pp (2026-11-11 二次离线标定: verify_history
                               # +archive 132样本回放 log-loss 0.9302(不迁移)/0.9277(仅平局提升)/
                               # 0.9321(0.0025)/0.9383(0.005)/0.9593(0.01); 5个日期中4个不迁移更优,
                               # Δll(不迁移-0.005)=-0.0105 但95%CI[-0.0248,+0.0025]不显著;
                               # 强主信号diff>=6(n=21)迁移有效(-0.0284), 强客信号(n=11)反效, 样本不足以做
                               # 方向非对称, 故取0.0025: 保留方向信号同时把可测损失压到噪声级)
SWOT_MAX_SHIFT = 0.20         # 迁移上限 ±20pp (联赛状态波动大, 12pp仍偏保守; 一蹶不振/触底反弹幅度大)
SWOT_MIN_DIFF = 2.0           # 评分差低于此值不调整 (噪音区)

# Ultra 13.3 (方向翻转 2026-08-14): SWOT作为最实时信息, 强信号时可翻转模型方向
# xG/排名等是常规判断(滞后/统计性), SWOT(伤停/状态/走势)是当下最直接的信号
# 当SWOT评分差足够大且方向与模型相反时, 直接翻转方向 — "该翻转时就翻转"
SWOT_FLIP_DIFF = 6.0     # 评分差≥6 视为强信号, 允许方向翻转 (约10%场次)
SWOT_FLIP_MARGIN = 0.05  # 翻转后反超安全余量 5pp
SWOT_FLIP_MAX = 0.35     # 翻转迁移上限 35pp (防止过度极端)

# SWOT升级 (2026-11-10): 方向3 来源分级
# stats 来源(统计数据兜底生成的"伪情报", 与模型自身统计输入重叠)降权:
# 评分×0.5 且禁止触发方向翻转; leisu(真实情报)/manual(人工)全权
SWOT_STATS_WEIGHT = 0.5

# SWOT升级 (2026-11-10): 方向4 市场一致性护栏
# 常规迁移方向与市场热门方向相反时, 迁移幅度收敛一半
# (翻转分支已由 Ultra 13.16 市场优先护栏整体拦截, 此处只处理非翻转移)
SWOT_MARKET_DAMP = 0.5


def _parse_pct(v):
    """健壮解析百分比字符串(如 '33%' / '33.5%'), 失败返回0"""
    try:
        return int(float(str(v).replace('%', '').strip()))
    except (ValueError, TypeError):
        return 0


# ===== SWOT升级 (2026-11-10): 方向1 子句级语义评分 / 方向3 来源分级 =====
# 伤停/停赛等利空词在同句伴随恢复类表述时, 语义反转为利好 ("伤愈复出"≠"伤缺")
_SWOT_RE_RECOVERY = re.compile(
    r'伤愈|复出|康复|痊愈|解禁|恢复(训练|合练|出战|比赛)|回归|重返|重新进入|进入.*大名单|'
    r'有望(出战|出场|重新)|可以(出战|出场)|止住|终结?.*(连败|不胜|颓势)|走出(低迷|颓势)|反弹')
# 利空关键词 (伤停/停赛/患病)
_SWOT_RE_ABSENCE = re.compile(r'伤|缺阵|缺席|停赛|无法出战|无法出场|患病|染病|休战|骨折|手术|转会|流失')
# 否定伤病 ("无伤病困扰"≠利空)
_SWOT_RE_NO_INJURY = re.compile(r'无伤病|无伤员|无新增|没有.{0,4}伤|阵容齐整|全员健康|无人缺阵|伤员清零')
# 不确定性降权 (出战成疑 ≠ 确认缺阵)
_SWOT_RE_DOUBT = re.compile(r'出战成疑|存疑|能否.{0,4}(出场|出战|上场|登场)|尚未确认|存在伤情疑问')
# 主体程度: 主力/队长/核心加重, 轮换/替补减轻
_SWOT_RE_KEY_PLAYER = re.compile(r'主力|队长|核心|头号|绝对主力|一门|当家')
_SWOT_RE_ROTATION = re.compile(r'轮换|替补|年轻|小将|边缘')
# 多人缺阵加重
_SWOT_RE_MULTI = re.compile(r'两名|三人|双双|多名|多人|\d+人|均因|同时')
# 状态词
_SWOT_RE_FORM_HOT = re.compile(r'出色|回升|不败|连胜|火热|回暖|神勇|大胜|完胜')
_SWOT_RE_FORM_COLD = re.compile(r'低迷|下滑|一胜难求|连败|不胜|颓势|萎靡|惨败|落败')
# 排名/进防守门员级信号 (保留原规则)
_SWOT_RE_RANK_TOP = re.compile(r'排名联赛第[12](?!\d)')


def _swot_clause_score(item):
    """单条情报的子句级内容分 (方向1 语义升级)

    返回 (score, matched): score 为内容分; matched=False 表示无关键词命中,
    调用方应回退列表基础分 (strengths +1.0 / weaknesses -0.8)。

    规则:
      1. 按 ，。；、 切子句, 逐句判定极性, 避免长句中"伤"字误伤整句
      2. 同句 利空词+恢复类词 → 利好 +1.0 ("伤愈复出"/"止住颓势")
      3. 否定伤病 ("无伤病"/"阵容齐整") → 利好 +0.5, 不判罚
      4. 确认缺阵: 主力/队长 -2.5, 普通 -2.0, 轮换/替补 -1.2, 出战成疑 -0.8,
         多人缺阵 ×1.3
      5. 状态火热 +1.5 / 状态低迷 -1.5 (伴随恢复类词时反转)
      6. 排名联赛第1/2 +2.0; 进失球极端值 ±1.5; 交锋占优 +1.5 / 下风 -1.0
      幅度控制: 同向多子句不叠加 — 取最利/最害各一条相加 (贴近旧版单条目单触发量级)
    """
    if not item or not isinstance(item, str):
        return 0.0, False
    clauses = re.split(r'[，。；、；,.]', item)
    pos_best = 0.0   # 最利好子句分
    neg_best = 0.0   # 最利空子句分 (负值)
    matched = False
    for idx, cl in enumerate(clauses):
        if not cl:
            continue
        has_abs = bool(_SWOT_RE_ABSENCE.search(cl))
        has_rec = bool(_SWOT_RE_RECOVERY.search(cl))
        has_doubt = bool(_SWOT_RE_DOUBT.search(cl))
        # 跨子句上下文: 利空句的紧随子句常带恢复/存疑表述
        # ("因停赛无法指挥, 本场解禁复出" / "主力受伤, 本场出战成疑")
        nxt = clauses[idx + 1] if idx + 1 < len(clauses) else ''
        if not has_rec and has_abs and nxt and _SWOT_RE_RECOVERY.search(nxt):
            has_rec = True
        if not has_doubt and has_abs and nxt and _SWOT_RE_DOUBT.search(nxt):
            has_doubt = True
        c = 0.0
        if _SWOT_RE_NO_INJURY.search(cl):
            c = 0.5                     # 否定伤病: 明确利好
            matched = True
        elif has_abs and has_rec:
            c = 1.0                     # 伤愈复出/解禁复出/康复回归
            matched = True
        elif has_abs:
            matched = True
            if has_doubt:
                c = -0.8                # 出战成疑/存疑: 不确定, 降权
            else:
                c = -2.0
                if _SWOT_RE_KEY_PLAYER.search(cl):
                    c = -2.5            # 主力/队长/核心缺阵
                elif _SWOT_RE_ROTATION.search(cl):
                    c = -1.2            # 轮换/替补缺阵
                if _SWOT_RE_MULTI.search(cl):
                    c *= 1.3            # 多人缺阵
        elif has_doubt and ('出' in cl or '伤' in item):
            c = -0.8                    # 纯"出战成疑"句
            matched = True
        elif has_rec:
            c = 0.8                     # 纯恢复/转折句
            matched = True
        elif _SWOT_RE_FORM_COLD.search(cl):
            c = -1.5
            matched = True
        elif _SWOT_RE_FORM_HOT.search(cl):
            c = 1.5
            matched = True
        if c > pos_best:
            pos_best = c
        if c < neg_best:
            neg_best = c
    score = pos_best + neg_best
    # 排名/进失球/交锋: 全句级 (保留原检查逻辑, 与子句分叠加)
    if _SWOT_RE_RANK_TOP.search(item):
        score += 2.0
        matched = True
    if '进球数第1多' in item or '进球数第2多' in item:
        score += 1.5
        matched = True
    elif '失球数第1少' in item or '失球数第2少' in item:
        score += 1.5
        matched = True
    elif '进球数第1少' in item or '失球数第1多' in item:
        score -= 1.5
        matched = True
    if ('交锋' in item or '面对' in item):
        # 先查下风/劣势: "1胜2平3负处于下风"尾部常带"优势/不败"等字样的转折描述
        if '下风' in item or '劣势' in item:
            score -= 1.0
            matched = True
        elif '占优' in item or '优势' in item or '不败' in item:
            score += 1.5
            matched = True
    return score, matched


def determine_swot_lean_v3(swot_data):
    """v3: 优化SWOT倾向判断

    改进点:
    1. 加权评分: 优势条目数量+质量(关键情报权重更高)
    2. 走势数据作为强信号(>15%差异直接定向)
    3. 交锋记录作为关键因素
    4. 伤停信息作为重要权重
    5. (2026-11-10 升级) 条目内容分: 子句级极性/否定恢复/程度分级,
       命中关键词的条目用内容分替代列表基础分, 避免"伤愈复出"误判为利空
    """
    home_s = swot_data.get('home_strengths', [])
    home_w = swot_data.get('home_weaknesses', [])
    away_s = swot_data.get('away_strengths', [])
    away_w = swot_data.get('away_weaknesses', [])
    # 历史交锋 (原字段名 trend, 向后兼容: 优先读新字段 h2h, 再回退旧字段)
    trend = swot_data.get('h2h') or swot_data.get('trend') or {}

    home_pct = _parse_pct(trend.get('home_win_pct', '0%')) if trend else 0
    away_pct = _parse_pct(trend.get('away_win_pct', '0%')) if trend else 0

    def _list_score(items, base):
        """列表基础分 + 内容分替代: 命中关键词的条目用内容分, 否则用基础分"""
        total = 0.0
        for it in items:
            cs, hit = _swot_clause_score(it)
            total += cs if hit else base
        return total

    # 1. 条目评分: 有利情报基础+1.0/条, 不利情报基础-0.8/条; 内容分命中则替代
    home_score = _list_score(home_s, 1.0) + _list_score(home_w, -0.8)
    away_score = _list_score(away_s, 1.0) + _list_score(away_w, -0.8)

    # 2. 走势数据 (强信号)
    trend_diff = home_pct - away_pct
    if abs(trend_diff) > 15:
        if trend_diff > 0:
            home_score += 2.0
        else:
            away_score += 2.0
    elif abs(trend_diff) > 8:
        if trend_diff > 0:
            home_score += 1.0
        else:
            away_score += 1.0
    
    # 4. 最终判断
    diff = home_score - away_score
    
    # 修复: 阈值与 apply_swot_prob_shift 的 draw-boost (abs<SWOT_MIN_DIFF=2.0) 对齐,
    # 否则 1<|diff|<2 时显示"略占优"却把概率往平局调, 自相矛盾
    if diff > 3:
        lean = '主队占优'
    elif diff > 2:
        lean = '主队略占优'
    elif diff < -3:
        lean = '客队占优'
    elif diff < -2:
        lean = '客队略占优'
    else:
        lean = '势均力敌'
    
    return lean, home_score, away_score


def _shorten(text, max_len=25):
    """截断文本"""
    short = text.split('。')[0].split('，')[0]
    return short[:max_len]


# ============================================================
# Ultra 6.4: SWOT概率调整 (logit空间, 通用实现)
# ============================================================

def _parse_wdl_str(p_str):
    """解析 '32%/29%/38%' → [0.32, 0.29, 0.38], 失败返回None"""
    if not p_str or not isinstance(p_str, str):
        return None
    m = re.findall(r'([\d.]+)\s*%', p_str)
    if len(m) != 3:
        return None
    vals = [float(x) / 100 for x in m]
    if any(v <= 0 for v in vals):
        return None
    return vals


def apply_swot_prob_shift(wdl, home_score, away_score, allow_flip=True, market_fav=None):
    """SWOT评分差 → HAD概率迁移 (Ultra 13.3: 支持方向翻转)

    原理:
      - 评分差大(>=MIN_DIFF): 胜/负之间直接转移概率质量 s, 平局概率固定不变
      - 评分差极大(>=FLIP_DIFF)且方向相反: 翻转方向 — SWOT作为最实时信息
        直接覆盖常规模型(xG/排名)的方向判断, "该翻转时就翻转"
      - 评分差小(<MIN_DIFF): SWOT指向平局, 从胜/负各抽一半概率给平局
      - 有界(常规±20pp/翻转±35pp)、方向恒正确、概率和恒为1

    参数: wdl = [p_win, p_draw, p_lose]
          allow_flip: 是否允许翻转分支 (方向3: stats来源禁翻转)
          market_fav: 市场热门方向 '胜'/'负'/None (方向4: 逆市场迁移幅度减半)
    返回: (new_wdl, shift, applied, damped)
        applied=False 表示评分差不足未调整, new_wdl原样返回
        damped=True 表示迁移被市场护栏减半
    """
    diff = home_score - away_score
    if abs(diff) < SWOT_MIN_DIFF:
        # Ultra 9.1: 评分差小 → SWOT指向平局, 微幅提升平局概率
        # 从胜/负各抽最多1.5pp给平局, 相当于平局置信度上调
        w, d, l = wdl
        DRAW_BOOST = 0.015  # 平局上调幅度上限 1.5pp
        max_from_w = max(0.0, w - 0.02)
        max_from_l = max(0.0, l - 0.02)
        boost = min(DRAW_BOOST, max_from_w, max_from_l)
        if boost >= 0.005:
            return [w - boost, d + 2 * boost, l - boost], boost, True, False
        return list(wdl), 0.0, False, False

    w, d, l = wdl

    # Ultra 13.3: 强信号方向翻转 (评分差≥FLIP_DIFF 且 SWOT方向与当前主导相反)
    # 方向3: stats来源禁止翻转 (伪情报不得推翻模型方向)
    if allow_flip and abs(diff) >= SWOT_FLIP_DIFF:
        cur_dir = _wdl_dir(wdl)
        swot_dir = '胜' if diff > 0 else '负'
        if cur_dir != swot_dir:
            # 从非SWOT方向的胜/负侧迁移, 使SWOT方向反超当前最大方向
            # 平局概率d保持不变 (系统平局系统性低估, 翻转不侵蚀平局)
            cur_max = max(w, d, l)
            if swot_dir == '胜':
                need = cur_max - w + SWOT_FLIP_MARGIN
                shift = min(need, SWOT_FLIP_MAX, max(0.0, l - 0.02))
            else:
                need = cur_max - l + SWOT_FLIP_MARGIN
                shift = min(need, SWOT_FLIP_MAX, max(0.0, w - 0.02))
            if shift >= 0.005:
                if swot_dir == '胜':
                    return [w + shift, d, l - shift], shift, True, False
                else:
                    return [w - shift, d, l + shift], -shift, True, False
            return list(wdl), 0.0, False, False

    # 常规迁移 (评分差在 MIN_DIFF~FLIP_DIFF 之间, 或方向一致时)
    shift = max(-SWOT_MAX_SHIFT, min(SWOT_MAX_SHIFT, diff * SWOT_SHIFT_PER_POINT))
    # 方向4: 市场一致性护栏 — 迁移方向与市场热门相反时幅度减半
    # shift>0 = 往胜迁移; shift<0 = 往负迁移
    damped = False
    if market_fav in ('胜', '负') and abs(shift) >= 0.005:
        if (shift > 0 and market_fav == '负') or (shift < 0 and market_fav == '胜'):
            shift *= SWOT_MARKET_DAMP
            damped = True
    # 边界保护: 任一侧概率不低于2%
    # 注意: max(0.0, ...) 防止 w/l 已低于2% 时 -(w-0.02) 为正导致方向翻转 (M19)
    if shift > 0:
        # 上迁移: 从负(lose)侧取概率, 负侧概率不低于2%
        max_shift_up = max(0.0, l - 0.02)
        shift = min(shift, max_shift_up)
        if abs(shift) < 0.005:
            return list(wdl), 0.0, False, False
    else:
        # 下迁移: 从胜(win)侧取概率, 胜侧概率不低于2%
        max_shift_down = max(0.0, w - 0.02)
        shift = max(shift, -max_shift_down)
        if abs(shift) < 0.005:
            return list(wdl), 0.0, False, False
    return [w + shift, d, l - shift], shift, True, damped


def _fmt_wdl(wdl):
    return f"{wdl[0]*100:.0f}%/{wdl[1]*100:.0f}%/{wdl[2]*100:.0f}%"


def _wdl_dir(wdl):
    m = max(wdl)
    return '胜' if m == wdl[0] else ('平' if m == wdl[1] else '负')


def _conf_to_score(conf_str):
    """'★★★½' → 3.5; 非法或缺失返回 None。"""
    return stars_to_score(conf_str)


def _score_to_conf(score):
    """3.5 → '★★★½'。"""
    return format_stars(score)


# P1-5: 词表化星级增量 (替代脆弱的 conf_adjust 字符串替换解析)
_SWOT_CONF_DELTA = {'+1★': 1.0, '+0.5★': 0.5, '-0.5★': -0.5, '无调整': 0.0}


def apply_swot_conf_adjust(had, conf_adjust, result=None):
    """SWOT 星级调整统一入口 (P1-5 护栏)

    - 仅接受词表化档位; 星级文本经 stars_to_score 严格解析 (支持 ½)
    - conf_old 只在首次融合时保存, 二次融合不覆盖原始 pre_swot 星级
    - 与 engine.confidence 同向的低赔热度封顶与顶档 ★★★★½ 护栏
      (模型-市场分歧护栏需模型概率, 由生产引擎在 pre_swot 阶段已执行)
    """
    if conf_adjust not in _SWOT_CONF_DELTA or not isinstance(had, dict):
        return [], False
    conf_score = _conf_to_score(had.get('conf'))
    if conf_score is None:
        return [], False
    notes = []
    new_score = max(0.5, min(5.0, conf_score + _SWOT_CONF_DELTA[conf_adjust]))
    odds = had.get('odds')
    if new_score >= 4.0 and odds and odds < 1.8:
        new_score = min(new_score, 2.5)
        notes.append('低赔热量陷阱封顶★★½')
    elif new_score >= 3.5 and odds and odds <= 2.0:
        new_score = min(new_score, 3.0)
        notes.append('低赔热门热度封顶★★★')
    if new_score >= 4.5:
        dq = (result or {}).get('data_quality') or {}
        dq_score = dq.get('score') if isinstance(dq, dict) else None
        if not (odds and 1.0 < odds <= 2.20 and dq_score is not None and dq_score >= 80):
            new_score = 4.0
            notes.append('顶档护栏封顶★★★★')
    if abs(new_score - conf_score) < 1e-9:
        return notes, False
    if had.get('conf_old') is None:
        had['conf_old'] = had.get('conf')
    had['conf'] = _score_to_conf(new_score)
    return notes, True


def _sync_had_after_swot(result, probs, direction, refresh_cross_market=True):
    had = result.get('HAD')
    if not isinstance(had, dict):
        return
    indices = {'胜': 0, '平': 1, '负': 2}
    idx = indices.get(direction)
    if idx is None or len(probs) != 3:
        return
    argmax = max(range(3), key=lambda i: probs[i])
    labels = ('胜', '平', '负')
    had['conf_hit_rate'] = (round(calibrate_hit_rate(probs[idx]) * 100, 1)
                            if had.get('had_open') else None)
    had['prob_argmax_dir'] = labels[argmax] if had.get('had_open') else None
    had['prob_argmax_prob'] = round(probs[argmax] * 100, 1) if had.get('had_open') else None
    had['dir_matches_prob_argmax'] = (idx == argmax) if had.get('had_open') else None
    if had.get('had_open') and idx != argmax:
        policies = [str(x) for x in ((had.get('market_first') or {}).get('policies') or [])
                    if x and not str(x).startswith('市场锚')]
        had['dir_reason'] = '；'.join(policies + ['SWOT融合后主推仍与概率argmax不一致'])
    else:
        had['dir_reason'] = None

    kelly = result.get('kelly')
    had_kelly = None
    if isinstance(kelly, dict) and 'HAD' in kelly:
        previous = kelly.get('HAD') if isinstance(kelly.get('HAD'), dict) else {}
        margin = previous.get('pool_margin')
        odds = had.get('odds')
        try:
            valid_odds = odds is not None and float(odds) > 1.0
        except (TypeError, ValueError):
            valid_odds = False
        if had.get('had_open') and valid_odds and margin is not None:
            had_kelly = dict(
                kelly_criterion(probs[idx], float(odds), float(margin)),
                pool_margin=margin,
            )
        else:
            had_kelly = {
                'stake_pct': None, 'ev': None, 'value': None,
                'pool_margin': margin,
                'note': 'SWOT后缺少同步赔率或市场margin, 不沿用旧Kelly',
            }
        kelly['HAD'] = had_kelly

    cross_market = result.get('cross_market')
    primary = cross_market.get('primary_bet') if isinstance(cross_market, dict) else None
    if isinstance(primary, dict) and primary.get('market') == 'HAD':
        primary.setdefault('swot_pre', {
            key: primary.get(key) for key in ('option', 'prob', 'odds', 'ev_pct')
        })
        primary['option'] = f'HAD{direction}'
        primary['prob'] = round(probs[idx] * 100, 1)
        primary['odds'] = had.get('odds')
        primary['coverage'] = direction
        primary['swot_synced'] = True
        try:
            valid_odds = primary['odds'] is not None and float(primary['odds']) > 1.0
        except (TypeError, ValueError):
            valid_odds = False
        if had.get('had_open') and valid_odds:
            primary['ev_pct'] = round((probs[idx] * float(primary['odds']) - 1.0) * 100, 1)
            primary['kelly_pct'] = had_kelly.get('stake_pct') if had_kelly else None
            primary['value'] = had_kelly.get('value') if had_kelly else None
            primary.pop('odds_note', None)
        else:
            primary['ev_pct'] = None
            primary['kelly_pct'] = None
            primary['value'] = None
            primary['odds_note'] = had.get('odds_note') or 'SWOT后赔率不可用, 不沿用旧赔率'

    if refresh_cross_market:
        # 仅在实际应用 SWOT 概率迁移的调用点开启; 无数据兜底同步不重排, 避免无谓漂移。
        refresh_cross_market_after_swot(result, probs, direction)


def fuse_swot_into_predictions(pred_file):
    """将SWOT数据融合到预测文件中"""
    if not os.path.exists(pred_file):
        print(f"  ❌ 预测文件不存在: {pred_file}")
        return
    
    # 加载预测文件
    with open(pred_file, 'r', encoding='utf-8') as f:
        pred_data = json.load(f)
    
    results = pred_data.get('results', {})
    meta = pred_data.get('meta', {})
    
    # 加载SWOT数据
    swot_all = {}
    if os.path.exists(SWOT_DATA_FILE):
        with open(SWOT_DATA_FILE, 'r', encoding='utf-8') as f:
            swot_raw = json.load(f)
        swot_all = swot_raw.get('matches', {})
    
    now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    fused_count = 0
    no_swot_count = 0
    
    for key, result in results.items():
        m = meta.get(key, {})
        home = m.get('home', '')
        away = m.get('away', '')
        
        # 尝试匹配SWOT数据
        swot_data = swot_all.get(key, None)
        
        # 如果key没匹配到, 尝试用球队名匹配 (多信号融合)
        if not swot_data:
            try:
                from match_utils import MatchFingerprint, find_best_match
                sp_fp = MatchFingerprint(home=home, away=away)
                candidates = []
                candidate_keys = []
                for swot_key, swot_val in swot_all.items():
                    candidates.append(MatchFingerprint(
                        home=swot_val.get('home_name', ''),
                        away=swot_val.get('away_name', ''),
                    ))
                    candidate_keys.append(swot_key)
                if candidates:
                    best_idx, score = find_best_match(sp_fp, candidates, threshold=0.55)
                    if best_idx is not None:
                        swot_data = swot_all[candidate_keys[best_idx]]
            except ImportError:
                # 回退到旧逻辑: 子串包含
                for swot_key, swot_val in swot_all.items():
                    swot_home = swot_val.get('home_name', '')
                    swot_away = swot_val.get('away_name', '')
                    if (home and swot_home and (home in swot_home or swot_home in home)) and \
                       (away and swot_away and (away in swot_away or swot_away in away)):
                        swot_data = swot_val
                        break
        
        if not swot_data:
            # 无SWOT数据, 标记但不调整
            result['swot'] = {
                'swot_lean': '无SWOT数据',
                'swot_score': 'N/A',
                'consistency': 'N/A',
                'conf_adjust': '无调整',
                'fusion_advice': '⏸ 无SWOT数据, 置信度不调整',
                'source_url': '',
                'fused_at': now_str,
                'h2h': {},
                'h2h_label': '历史交锋',
                'trend': {},  # 兼容旧读取方(legacy alias)
            }
            no_swot_count += 1
            continue
        
        # 计算SWOT倾向
        lean, home_score, away_score = determine_swot_lean_v3(swot_data)

        # 方向3: 来源分级 — stats(统计数据兜底)降权且禁翻转; leisu/manual 全权
        _src = str(swot_data.get('source', 'leisu') or 'leisu')
        _is_stats = (_src == 'stats')
        if _is_stats:
            home_score *= SWOT_STATS_WEIGHT
            away_score *= SWOT_STATS_WEIGHT
        _allow_flip = not _is_stats

        # ===== Ultra 6.4: SWOT直接调整HAD概率 (logit空间) =====
        had = result.get('HAD', {})
        orig_model_dir = had.get('dir', '')  # 一致性判断必须对比调整前的原始方向
        prob_adjust = None
        wdl = _parse_wdl_str(had.get('p', ''))
        if wdl:
            # 方向4: 市场热门方向 (market_first启用时) 传入迁移护栏
            _mf0 = had.get('market_first') or {}
            _market_fav = _mf0.get('fav_dir') if _mf0.get('enabled') else None
            new_wdl, delta, applied, damped = apply_swot_prob_shift(
                wdl, home_score, away_score,
                allow_flip=_allow_flip, market_fav=_market_fav)
            # ===== Ultra 13.16 (2026-08-16): 市场优先护栏 — SWOT写回不得推翻四策主推 =====
            # 45场官方核对实证: 与热门分歧且模型领先<15pp时命中仅20%(同场热门40%)。
            # 四策可能把主推拉回热门(偏离门槛/禁平), 而融合P的argmax仍在原方向;
            # SWOT写回时按P argmax重推dir会把主推重新翻离热门, 复活"低门槛偏离"失败模式。
            # 规则: SWOT迁移后的argmax方向 ≠ 当前主推dir 时:
            #   market_first启用 且 该方向≠热门 → 整体弃用(保留原P与dir), 标注拦截
            #   否则(该方向=热门 或 无市场锚) → 照常写回
            if applied:
                _cur_dir = had.get('dir', '')
                _new_d = _wdl_dir(new_wdl)
                if _new_d != _cur_dir:
                    _mf = had.get('market_first') or {}
                    if _mf.get('enabled') and _new_d != _mf.get('fav_dir'):
                        applied = False
                        had['swot_flip_blocked'] = (
                            f"SWOT后P_argmax={_new_d}≠主推{_cur_dir}且非热门{_mf.get('fav_dir')}"
                            f"(λ={_mf.get('lambda_model')}), 按市场优先四策保留主推与原P")
                        result.setdefault('v611_flags', {})['swot_flip_gated'] = True
            if applied:
                old_dir = _wdl_dir(wdl)
                new_dir = _wdl_dir(new_wdl)
                prob_adjust = {
                    'delta': round(delta, 3),
                    'old_p': _fmt_wdl(wdl),
                    'new_p': _fmt_wdl(new_wdl),
                    'old_dir': old_dir,
                    'new_dir': new_dir,
                    'flipped': old_dir != new_dir,
                    'market_damped': damped,   # 方向4: 逆市场迁移已减半
                }
                # 写回HAD概率与方向
                had['p'] = _fmt_wdl(new_wdl)
                had['dir'] = new_dir
                if prob_adjust['flipped']:
                    # 修复(P1-4, Ultra 13.10): 原用 m.get('HAD') 取分项赔率是死代码 (meta 无 'HAD' 键,
                    # 且 HAD 结构只有主推 odds 无 h/d/a 分项), 导致翻转后 odds 仍为旧方向赔率。
                    # 旧方案置 0 → 全部展示层渲染成"胜@0"像坏数据;
                    # 现改为 None + odds_note 说明, 展示层统一渲染"以当前盘口为准"
                    had['odds'] = None
                    had['odds_note'] = 'SWOT翻转方向, 赔率未同步, 以体彩当前盘口为准'
                # 同步调整比分矩阵的wdl汇总 (保持顶层一致)
                sc = result.get('score', {})
                if isinstance(sc, dict) and sc.get('wdl'):
                    nums = re.findall(r'([\d.]+)', str(sc['wdl']))
                    if len(nums) == 3:
                        sc_vals = [float(x) / 100 for x in nums]
                        if all(v > 0 for v in sc_vals):
                            new_sc, _, _, _ = apply_swot_prob_shift(
                                sc_vals, home_score, away_score,
                                allow_flip=_allow_flip, market_fav=_market_fav)
                            sc['wdl'] = f"{new_sc[0]*100:.1f}/{new_sc[1]*100:.1f}/{new_sc[2]*100:.1f}"
                _sync_had_after_swot(result, new_wdl, new_dir)
        
        # 当前模型方向 (概率调整后)
        model_dir = had.get('dir', '')
        
        # SWOT方向
        if '主队' in lean and '占优' in lean:
            swot_dir = '胜'
        elif '客队' in lean and '占优' in lean:
            swot_dir = '负'
        elif '主队' in lean:
            swot_dir = '胜'
        elif '客队' in lean:
            swot_dir = '负'
        else:
            swot_dir = '平'
        
        # 一致性判断 (对比调整前的原始模型方向, 避免"自己跟自己比")
        # Ultra 13.3: 仅当评分差达到翻转阈值且方向翻转, 才标记"SWOT翻转"
        # (平局提升分支也可能让方向微变, 但那是评分差小<FLIP_DIFF, 不算强信号翻转)
        if (prob_adjust and prob_adjust.get('flipped')
                and abs(home_score - away_score) >= SWOT_FLIP_DIFF):
            consistency = 'SWOT翻转'
            conf_adjust = '+1★'
            fusion_advice = f'🔄 SWOT强信号翻转方向: 模型判{orig_model_dir}→SWOT判{swot_dir}, 置信度上调+1★'
        elif swot_dir == orig_model_dir:
            consistency = '一致'
            # 信号强度
            diff = abs(home_score - away_score)
            if diff > 10:
                conf_adjust = '+1★'
                fusion_advice = '✅ SWOT与模型方向一致(信号强), 置信度上调+1★'
            else:
                conf_adjust = '+0.5★'
                fusion_advice = '✅ SWOT与模型方向一致, 置信度上调+0.5★'
        elif orig_model_dir == '平' or swot_dir == '平':
            # Ultra 7.7: 部分一致(含平局)也降级 — SWOT判断平局意味着方向不确定
            # 实证案例: 波兹南SWOT判"势均力敌", 模型判"胜", 实际0-3惨败
            consistency = '部分一致'
            conf_adjust = '-0.5★'
            fusion_advice = '◐ SWOT与模型方向部分一致(含平局分歧), 置信度降低-0.5★'
        else:
            consistency = '不一致'
            conf_adjust = '-0.5★'
            fusion_advice = '⚠️ SWOT与模型方向不一致, 置信度降低-0.5★'
        
        # Ultra 6.4 + P1-5: 置信度调整走统一护栏入口
        _guard_notes, _ = apply_swot_conf_adjust(had, conf_adjust, result)
        if _guard_notes:
            fusion_advice += ' [' + ' / '.join(_guard_notes) + ']'

        # Ultra 7.4: 杯赛首回合大比分惩罚 — SWOT融合后仍需遵守置信度封顶
        cup_penalty = result.get('cup_leg_penalty')
        if cup_penalty and cup_penalty.get('applied'):
            conf_cap = cup_penalty.get('conf_cap', 4.0)
            post_conf_score = _conf_to_score(had.get('conf'))
            if post_conf_score is not None and post_conf_score > conf_cap:
                if _conf_to_score(had.get('conf_old')) is None:
                    had['conf_old'] = had.get('conf')
                had['conf'] = _score_to_conf(conf_cap)
                fusion_advice += f' [杯赛惩罚封顶{format_stars(conf_cap)}]'
        
        # 生成关键因素
        # 历史交锋 (原字段名 trend, 向后兼容: 优先读新字段 h2h, 再回退旧字段)
        trend = swot_data.get('h2h') or swot_data.get('trend') or {}
        trend_str = ''
        if trend:
            trend_str = f"历史交锋{trend.get('total',0)}次主胜{trend.get('home_win_pct','0%')}/客胜{trend.get('away_win_pct','0%')}"
        
        home_key = _shorten(swot_data.get('home_weaknesses', [''])[0]) if swot_data.get('home_weaknesses') else ''
        away_key = _shorten(swot_data.get('away_weaknesses', [''])[0]) if swot_data.get('away_weaknesses') else ''
        
        key_factor = f"{home}{home_key}，{away}{away_key}，{trend_str}"

        # 优化② (Ultra 13.11, 2026-08-16): SWOT小样本标注 — 球队xG样本n<3时,
        # 对该队SWOT条目中的统计性表述(场均/失球/进球/xG)追加"(小样本n=X)"
        # 260816实证: 026马里迪莫"防守稳固: 场均仅失0.0球"来自仅1场数据,
        # 读者会误以为是赛季稳定属性; 标注后信息透明, 由用户自行权衡
        def _annotate_small_sample(items, n_games):
            """给样本敏感条目追加小样本标注, 返回(新列表, 标注数)"""
            if not items or not isinstance(n_games, int) or n_games >= 3:
                return items, 0
            _kw = ('场均', '失球', '进球', 'xG', 'XG')
            out, cnt = [], 0
            for it in items:
                if isinstance(it, str) and any(k in it for k in _kw) and '小样本' not in it:
                    out.append(f"{it}(小样本n={n_games})")
                    cnt += 1
                else:
                    out.append(it)
            return out, cnt

        _xg_res = result.get('xg_data') or {}
        _n_h = (_xg_res.get('home') or {}).get('n_games', 99)
        _n_a = (_xg_res.get('away') or {}).get('n_games', 99)
        _swot_out = {
            'home_strengths': swot_data.get('home_strengths', []),
            'home_weaknesses': swot_data.get('home_weaknesses', []),
            'away_strengths': swot_data.get('away_strengths', []),
            'away_weaknesses': swot_data.get('away_weaknesses', []),
        }
        _annotated = 0
        if isinstance(_n_h, int) and _n_h < 3:
            _swot_out['home_strengths'], _c1 = _annotate_small_sample(_swot_out['home_strengths'], _n_h)
            _swot_out['home_weaknesses'], _c2 = _annotate_small_sample(_swot_out['home_weaknesses'], _n_h)
            _annotated += _c1 + _c2
        if isinstance(_n_a, int) and _n_a < 3:
            _swot_out['away_strengths'], _c3 = _annotate_small_sample(_swot_out['away_strengths'], _n_a)
            _swot_out['away_weaknesses'], _c4 = _annotate_small_sample(_swot_out['away_weaknesses'], _n_a)
            _annotated += _c3 + _c4
        sample_warning = None
        if _annotated > 0:
            _ss_teams = []
            if isinstance(_n_h, int) and _n_h < 3:
                _ss_teams.append(f"{home}(n={_n_h})")
            if isinstance(_n_a, int) and _n_a < 3:
                _ss_teams.append(f"{away}(n={_n_a})")
            sample_warning = (f"⚠️ 小样本警示: {'、'.join(_ss_teams)} xG样本不足3场, "
                              f"其统计性优劣势已标注(共{_annotated}条), 参考价值有限")

        result['swot'] = {
            'home_strengths': _swot_out['home_strengths'],
            'home_weaknesses': _swot_out['home_weaknesses'],
            'away_strengths': _swot_out['away_strengths'],
            'away_weaknesses': _swot_out['away_weaknesses'],
            'swot_lean': lean,
            'swot_score': f'主{home_score:.1f}/客{away_score:.1f}',
            'key_factor': key_factor,
            'swot_dir': swot_dir,
            'model_dir': model_dir,
            'model_dir_orig': orig_model_dir,
            'prob_adjust': prob_adjust,
            'consistency': consistency,
            'conf_adjust': conf_adjust,
            'fusion_advice': fusion_advice + (
                f' [来源:统计数据生成, 评分×{SWOT_STATS_WEIGHT}且禁翻转]' if _is_stats else ''),
            'source': _src,  # 方向3: 来源分级标注 (leisu/stats/manual*)
            'source_url': swot_data.get('swot_url', ''),
            'fused_at': now_str,
            'h2h': trend,
            'h2h_label': '历史交锋',
            'trend': trend,  # 兼容旧读取方(legacy alias)
            'sample_warning': sample_warning,  # 优化②: 小样本警示(None=样本充足)
        }
        fused_count += 1

    for result in results.values():
        had = result.get('HAD') or {}
        probs = _parse_wdl_str(had.get('p', ''))
        if probs and had.get('dir') in ('胜', '平', '负'):
            _sync_had_after_swot(result, probs, had['dir'], refresh_cross_market=False)

    # 保存
    pred_data['results'] = results
    pred_data['swot_fused_at'] = now_str
    
    with open(pred_file, 'w', encoding='utf-8') as f:
        json.dump(pred_data, f, ensure_ascii=False, indent=1)
    
    print(f"  ✅ SWOT融合完成: {fused_count}场有SWOT数据, {no_swot_count}场无SWOT数据")
    return fused_count, no_swot_count


if __name__ == '__main__':
    import sys
    # 用法: python swot_fusion_v3.py [pred文件路径]
    pred_file = sys.argv[1] if len(sys.argv) > 1 else os.path.join(PREDICTIONS_DIR, 'pred_20260725_周六.json')
    print(f"SWOT融合: {pred_file}")
    fuse_swot_into_predictions(pred_file)

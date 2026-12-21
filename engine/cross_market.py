"""engine.cross_market — 跨玩法价值分析（HAD/HHAD 单选/双选、主推、保险方案、洞察）

从 v215_e2e.py 迁入，行为完全一致。
运行时依赖（模型实例与升级参数）通过 mu / upgrades / upg_params 参数注入。
"""

import re
from math import isfinite

from .formatting import normalize_odds
from .math import pool_margin, kelly_criterion
from .matrix import compute_dc_matrix

# 平局盲区触发判定: 胜率误差带 (单位: 概率百分点)
HYBRID_PROB_TOLERANCE = 3.0

# 双选达标池阈值: 双选概率≥此值即满足命中率第一底线, 达标池内按赔率最高选
DOUBLE_QUALIFY_PROB = 75.0


def _triple_ok(d):
    """h/d/a 三项均为有效赔率才参与 EV/双选计算; 缺失字段保留 None, 不补 0"""
    try:
        return bool(d) and all(float(d.get(k)) > 0 for k in ('h', 'd', 'a'))
    except (TypeError, ValueError):
        return False


def _prob_vec(probs):
    """返回合法三向概率向量; 缺失/非法值返回 None, 不补 0。"""
    if not isinstance(probs, (list, tuple)) or len(probs) != 3:
        return None
    try:
        vals = [float(p) for p in probs]
    except (TypeError, ValueError, OverflowError):
        return None
    if any(not isfinite(p) or p < 0 or p > 1 for p in vals) or sum(vals) <= 0:
        return None
    return vals


def _odds_vec(d):
    """按 h/d/a 顺序读取赔率; 缺失或非法字段保持 None。"""
    d = d if isinstance(d, dict) else {}
    return [normalize_odds(d.get(k)) for k in ('h', 'd', 'a')]


def _pct_vec(raw):
    """解析 '45%/30%/25%' 展示串; 失败返回 None。"""
    if not isinstance(raw, str):
        return None
    vals = re.findall(r'([\d.]+)\s*%', raw)
    return _prob_vec([float(v) / 100 for v in vals]) if len(vals) == 3 else None


def _pct_to_prob(value):
    """百分比快照转概率; 缺失/非法值返回 None。"""
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return value / 100 if isfinite(value) and value >= 0 else None


def _canonical_hhad_option(option):
    """把受让盘展示词还原为内部让球选项名。"""
    if not isinstance(option, str):
        return ''
    for src, dst in (('受让胜', '让胜'), ('受让平', '让平'), ('受让负', '让负')):
        option = option.replace(src, dst)
    return option


def _hhad_option_idx(option):
    option = _canonical_hhad_option(option)
    for idx, label in enumerate(('HHAD让胜', 'HHAD让平', 'HHAD让负')):
        if option.startswith(label):
            return idx
    return None


def _best_odds_option(options):
    """赔率优先选项; 全缺赔率时退回概率优先, 不把 None 当 0。"""
    with_odds = [o for o in options if o.get('odds') is not None]
    pool = with_odds or options
    return sorted(pool, key=lambda x: x['odds'] if x.get('odds') is not None else x['prob'],
                  reverse=True)[0]


def _hhad_display_label(option, handicap):
    """HHAD选项/洞察文案术语规范化 (Ultra 11.10 铁律, 与 gen_pred_pdf._hhad_option_label 一致)

    - 负盘(≤-1)=让球: 让胜/让负/让平 不变
    - 正盘(≥+1)=受让: 让胜→受让胜, 让负→受让负, 让平→受让平
    - 0=平盘: 保持让X不变
    只处理含 '让胜'/'让负'/'让平' 的文本, 其余原样返回。
    """
    if not option:
        return option
    try:
        hcap = float(handicap)
    except (TypeError, ValueError):
        return option
    if hcap <= 0:
        return option  # 让球盘或平盘, 术语不变
    # 幂等替换 (ERR-20260809-001): 用负向后瞻 (?<!受) 避免对已含"受让X"的文本二次替换成"受受让X"
    # 例如传入"HHAD受让胜"时, "让胜"前已有"受", 不再替换 → 不会变成"HHAD受受让胜"
    for src, dst in [('让胜', '受让胜'), ('让负', '受让负'), ('让平', '受让平')]:
        option = re.sub(r'(?<!受)' + src, dst, option)
    return option


# 实测陷阱统计: 由 scripts/rolling_trap_stats.py --write 生成, 入口层加载后注入。
# 引擎本身不读文件, 未注入时只给"样本待补"的定性提示, 不回退写死数字。
_TRAP_STATS = None


def configure_trap_stats(stats):
    """注入实测陷阱统计 (dict 或 None)。不改任何概率, 只影响提示文案。"""
    global _TRAP_STATS
    _TRAP_STATS = stats if isinstance(stats, dict) else None


def _trap_entry(key):
    """返回达到 min_n 门槛的统计项, 否则 None。"""
    st = (_TRAP_STATS or {}).get(key) or {}
    try:
        n = int(st.get('n') or 0)
        min_n = int((_TRAP_STATS or {}).get('min_n') or 100)
    except (TypeError, ValueError):
        return None
    return st if n >= min_n else None


def _deep_core(h):
    st = _trap_entry('deep')
    if st and st.get('cover') is not None:
        return (f"深盘(让{h:+.1f})历史穿盘率{float(st['cover']) * 100:.1f}%"
                f"(n={int(st['n'])})")
    return f"深盘(让{h:+.1f})历史样本待补"


def _side_core(key):
    st = _trap_entry(key)
    if st and st.get('ev') is not None:
        return f"历史该侧EV{float(st['ev']) * 100:+.1f}%(n={int(st['n'])})"
    return '历史该侧EV待补测'


def _hhad_trap_note(option, handicap):
    """HHAD 陷阱护栏

    判定沿用历史回测: "需净胜2+球的一侧"和"深盘(|让球|>=2)"是陷阱高发区。
    数字来自 trap_stats.json 的滚动实测, 样本不足时只给定性提示。
    返回陷阱提示文字, 非陷阱返回 None。
    """
    if not option or handicap is None:
        return None
    try:
        h = float(handicap)
    except (TypeError, ValueError):
        return None
    if abs(h) >= 2:
        return _deep_core(h) + ",让球侧陷阱风险高"
    if '让胜' in option and h <= -1:
        return f"让{h:+.1f}需净胜2+球,{_side_core('let_win')},陷阱风险"
    if '让负' in option and h >= 1:
        return f"受让{h:+.1f}需净负2+球,{_side_core('let_lose')},陷阱风险"
    return None


def compute_cross_market_value(
        had_probs, had_dict, hhad_probs, hhad_dict, handicap, lam_h, lam_a,
        mode='prob', difficulty=None, mu=None, upgrades=None, upg_params=None,
        hhad_primary_idx=None, had_open=True, primary_market=None,
        had_primary_idx=None, allow_partial_odds=False, market_margins=None,
        risk_snapshot=None,
):
    """跨玩法价值分析 — 命中率优先, EV仅作参考

    三模式推荐系统:
        mode='prob' (默认, 命中率优先): 纯概率排序, 概率最高即主推, EV不参与排序
        mode='ev'   (EV优先):          主推=EV最高, 概率为辅
        mode='hybrid'(混合):           score = 0.6×prob + 0.4×ev_norm

    Ultra 11.11: 新增 difficulty 参数 — 用于让平/平局盲区补偿的"中等难度"触发判定
    (深度因子分析 LRN-20260809-002: 受让盘让平率36% vs 让球盘23%; 中等难度45-65让平率44%)
    had_open=False (HAD 未开盘, had_probs 仅为缺省锚展示值): 平局关注/平局窗口/
    HAD 平局双选一律不触发, 避免缺省锚驱动可见输出。

    primary_market/had_primary_idx: 可选的既有主推锚。用于概率已更新但不得改变
    原市场/方向策略的刷新场景; 不传时仍按单选概率排序。
    allow_partial_odds: 刷新旧结果时允许只带部分赔率, 缺失赔率及派生 EV/Kelly 为 None。
    market_margins: 可复用既有 {'HAD': margin, 'HHAD': margin}, 避免从缺失赔率反推水位。
    risk_snapshot: 可复用既有 {'pass_risk': ..., 'margin_dist': ...}, 不重跑 λ/Skellam 模型。

    Returns:
        all_ranked: 全部选项按主模式排序
        all_ev: 全部选项按EV降序(辅助参考)
        prob_ranked: 全部选项按概率降序(辅助参考)
        value_bets: 正EV投注列表
        primary_bet: 主推投注(按mode决定)
        primary_mode: 使用的推荐模式
        pass_risk: 穿盘风险分析
        margin_dist: 净胜球概率分布
        risk_assessment: 风险评估文字
        insight: 综合洞察文字
        let_draw_hotspot: 让平高发窗口标记 (Ultra 11.11)
    """
    all_options = []
    had_labels = ['HAD胜', 'HAD平', 'HAD负']
    hhad_labels = ['HHAD让胜', 'HHAD让平', 'HHAD让负']
    had_probs = _prob_vec(had_probs)
    hhad_probs = _prob_vec(hhad_probs) if hhad_probs else None
    had_odds_list = _odds_vec(had_dict)
    hhad_odds_list = _odds_vec(hhad_dict)
    had_odds_ok = _triple_ok(had_dict)
    hhad_odds_ok = _triple_ok(hhad_dict)
    margins = market_margins if isinstance(market_margins, dict) else {}
    had_margin = normalize_odds(margins.get('HAD')) or (pool_margin(had_odds_list) if had_odds_ok else None)
    hhad_margin = normalize_odds(margins.get('HHAD')) or (pool_margin(hhad_odds_list) if hhad_odds_ok else None)

    # ===== 本质分析: 真单选 vs 伪单选 (Pro 3.9) =====
    # HHAD让球在整数盘口下, 某些方向实际覆盖两个结果(伪单选)
    #   主队+1受让: 让胜=胜+平(伪), 让负=仅输2+(真), 让平=仅输1球(真)
    #   主队-1让球: 让负=平+负(伪), 让胜=仅赢2+(真), 让平=仅赢1球(真)
    # 半球盘口(±0.5)无让平, 所有方向都是真单选
    # HAD胜/平/负 永远是真单选
    is_integer_handicap = (handicap is not None and float(handicap) == int(handicap))
    
    def get_selection_type(market, option_idx, handicap):
        """返回 (selection_type, coverage_desc, cost_advantage)"""
        if market == 'HAD':
            return ('真单选', ['胜','平','负'][option_idx], None)
        # HHAD
        if not is_integer_handicap:
            return ('真单选', f'让{["胜","平","负"][option_idx]}', None)
        # 整数盘口
        if handicap > 0:  # 主队受让
            if option_idx == 0:  # 让胜 = 胜+平
                return ('伪单选', '胜+平', '2元覆盖HAD胜平双选(4元), 省一半成本')
            else:
                return ('真单选', f'让{["胜","平","负"][option_idx]}', None)
        else:  # 主队让球
            if option_idx == 2:  # 让负 = 平+负
                return ('伪单选', '平+负', '2元覆盖HAD平负双选(4元), 省一半成本')
            else:
                return ('真单选', f'让{["胜","平","负"][option_idx]}', None)

    # HAD选项EV
    # 体彩规则: 每注2元, 单选=1注=2元, 赔率含义=每元含本金回报
    # 单注中奖 = 2元 × 赔率, 净赚 = 2×赔率 - 2
    # ROI = P×赔率 - 1 (每元投入的期望收益率)
    if had_probs and (had_odds_ok or allow_partial_odds):
        for i in range(3):
            odds = had_odds_list[i]
            ev = had_probs[i] * odds - 1 if odds is not None else None
            kelly = (kelly_criterion(had_probs[i], odds, had_margin)
                     if odds is not None and had_margin is not None
                     else {'stake_pct': None, 'value': None})
            sel_type, coverage, _ = get_selection_type('HAD', i, handicap)
            all_options.append({
                'market': 'HAD',
                'option': had_labels[i],
                'prob': round(had_probs[i] * 100, 1),
                'odds': odds,
                'bets': 1,
                'cost': 2,
                'ev_pct': round(ev * 100, 1) if ev is not None else None,
                'kelly_pct': kelly['stake_pct'],
                'value': kelly['value'],
                'selection_type': sel_type,
                'coverage': coverage,
                'cost_advantage': None,
            })

    # HHAD选项EV
    if hhad_probs and (hhad_odds_ok or allow_partial_odds):
        for i in range(3):
            odds = hhad_odds_list[i]
            ev = hhad_probs[i] * odds - 1 if odds is not None else None
            kelly = (kelly_criterion(hhad_probs[i], odds, hhad_margin)
                     if odds is not None and hhad_margin is not None
                     else {'stake_pct': None, 'value': None})
            sel_type, coverage, cost_adv = get_selection_type('HHAD', i, handicap)
            all_options.append({
                'market': 'HHAD',
                'option': hhad_labels[i],
                'prob': round(hhad_probs[i] * 100, 1),
                'odds': odds,
                'bets': 1,
                'cost': 2,
                'ev_pct': round(ev * 100, 1) if ev is not None else None,
                'kelly_pct': kelly['stake_pct'],
                'value': kelly['value'],
                'selection_type': sel_type,
                'coverage': coverage,
                'cost_advantage': cost_adv,
            })

    # HAD双选选项EV (Pro 3.3: 跨玩法双选对比)
    # 体彩规则: 双选=复式投注=2注=4元, 每注独立计算
    #   注1: 押选项A, 成本2元, 命中则奖金=2×odds_A
    #   注2: 押选项B, 成本2元, 命中则奖金=2×odds_B
    #   总成本=4元, P(A)与P(B)互斥
    #   EV金额 = P1×2×odds1 + P2×2×odds2 - 4 = 2×(P1×odds1 + P2×odds2 - 2)
    #   ROI% = EV金额/4×100 = (P1×odds1 + P2×odds2 - 2)/2 × 100
    #   与单选ROI%可直接比较 (均为每元投入的期望收益率)
    if had_probs and (had_odds_ok or allow_partial_odds):
        had_double_configs = [
            ('HAD胜平双选', 0, 1, '主队不败'),
            ('HAD胜负双选', 0, 2, '分胜负'),
            ('HAD平负双选', 1, 2, '客队不败'),
        ]
        for label, idx1, idx2, direction in had_double_configs:
            p1 = had_probs[idx1]
            p2 = had_probs[idx2]
            odds1 = had_odds_list[idx1]
            odds2 = had_odds_list[idx2]
            combined_prob = p1 + p2
            odds_available = odds1 is not None and odds2 is not None
            # 加权平均赔率 (条件期望, 命中时的平均赔率); 缺任一赔率不可反推。
            avg_odds = (round((p1 * odds1 + p2 * odds2) / combined_prob, 2)
                        if odds_available and combined_prob > 0 else None)
            # 双选ROI% = (P1×odds1 + P2×odds2 - 2) / 2 × 100
            roi = (p1 * odds1 + p2 * odds2 - 2) / 2 if odds_available else None
            ev_pct = roi * 100 if roi is not None else None
            # Kelly: 有效赔率 = avg_odds / 成本注数, 因为b=odds-1是每元净赔率
            effective_odds = avg_odds / 2 if avg_odds is not None and avg_odds > 0 else None
            kelly = (kelly_criterion(combined_prob, effective_odds, had_margin)
                     if effective_odds is not None and effective_odds > 1 and had_margin is not None
                     else {'stake_pct': None})
            # Bugfix: 双选value判定应与单选一致, 使用margin感知阈值
            double_value = (roi > 0 and (roi * 100) >= had_margin / 2
                            if roi is not None and had_margin is not None else None)
            all_options.append({
                'market': 'HAD双选',
                'option': label,
                'prob': round(combined_prob * 100, 1),
                'odds': avg_odds,
                'odds_detail': f'{odds1}/{odds2}' if odds_available else '赔率缺失',
                'bets': 2,
                'cost': 4,
                'ev_pct': round(ev_pct, 1) if ev_pct is not None else None,
                'kelly_pct': kelly['stake_pct'],
                'value': double_value,
                'direction': direction,
            })

    # HHAD双选选项EV (Ultra 11.22: 让球双选纳入候选 — 用户要求)
    # 体彩规则同HAD双选: 2注=4元, ROI% = (P1×odds1 + P2×odds2 - 2)/2 × 100
    # 让球三结果: 让胜/让平/让负 (受让+1时依次=主不败/恰输1/输2+; 让球-1时=赢2+/恰赢1/平+负)
    # 作用: 让HHAD双选与HAD双选同台竞争, 主推在让球盘有价值时(double_recommend选型)可选让球双选
    if hhad_probs and (hhad_odds_ok or allow_partial_odds):
        hhad_double_configs = [
            ('HHAD让胜让平双选', 0, 1),
            ('HHAD让胜让负双选', 0, 2),
            ('HHAD让平让负双选', 1, 2),
        ]
        for label, idx1, idx2 in hhad_double_configs:
            p1 = hhad_probs[idx1]
            p2 = hhad_probs[idx2]
            odds1 = hhad_odds_list[idx1]
            odds2 = hhad_odds_list[idx2]
            combined_prob = p1 + p2
            odds_available = odds1 is not None and odds2 is not None
            avg_odds = (round((p1 * odds1 + p2 * odds2) / combined_prob, 2)
                        if odds_available and combined_prob > 0 else None)
            roi = (p1 * odds1 + p2 * odds2 - 2) / 2 if odds_available else None
            ev_pct = roi * 100 if roi is not None else None
            effective_odds = avg_odds / 2 if avg_odds is not None and avg_odds > 0 else None
            kelly = (kelly_criterion(combined_prob, effective_odds, hhad_margin)
                     if effective_odds is not None and effective_odds > 1 and hhad_margin is not None
                     else {'stake_pct': None})
            double_value = (roi > 0 and (roi * 100) >= hhad_margin / 2
                            if roi is not None and hhad_margin is not None else None)
            all_options.append({
                'market': 'HHAD双选',
                'option': label,
                'prob': round(combined_prob * 100, 1),
                'odds': avg_odds,
                'odds_detail': f'{odds1}/{odds2}' if odds_available else '赔率缺失',
                'bets': 2,
                'cost': 4,
                'ev_pct': round(ev_pct, 1) if ev_pct is not None else None,
                'kelly_pct': kelly['stake_pct'],
                'value': double_value,
            })

    # Ultra 3.0: 移除all_ev和value_bets计算 (prob模式下不需要, 节省计算+token)
    # EV信息已包含在all_options每项的ev_pct字段中, 可按需提取

    # ===== 主推选择 (只支持命中率优先 mode='prob'; ev/hybrid 已移除, 见 Ultra 11.33) =====
    # 理由: 用户铁律 "命中率第一优先, EV仅作展示参考"。足球每场独立, EV是重复投注概念,
    #       对单场预测意义有限。旧 ev/hybrid 分支含 EV 硬过滤(EV>=-10%才推平局、
    #       EV作决胜排序), 违背该原则, 已整体移除。EV仍计算并随 all_options 展示, 不参与选推。
    # Pro 3.8: 主推只从单选中选, 双选是3选2概率天然高, 不代表方向判断。
    primary_bet = None
    risk_assessment = ''
    all_ranked = sorted(all_options, key=lambda x: x['prob'], reverse=True)
    single_options = [o for o in all_options if o['market'] in ('HAD', 'HHAD')]
    single_ranked = sorted(single_options, key=lambda x: x['prob'], reverse=True)
    hhad_options = [o for o in single_options if o['market'] == 'HHAD']

    def _option_at(options, idx):
        try:
            idx = int(idx)
        except (TypeError, ValueError, OverflowError):
            return None
        return dict(options[idx]) if 0 <= idx < len(options) else None

    if primary_market == 'HAD':
        primary_bet = _option_at([o for o in single_options if o['market'] == 'HAD'], had_primary_idx)
    elif primary_market == 'HHAD':
        primary_bet = _option_at(hhad_options, hhad_primary_idx)
    if primary_bet is None:
        primary_bet = single_ranked[0] if single_ranked else None

    # ===== HHAD独立主推 (Pro 3.5) =====
    # 问题: HAD双选概率天然高于HHAD单选, 概率优先模式下HHAD永远无法成为主推
    # 解决: 额外输出HHAD主推, 从3个HHAD单选按概率选最优
    hhad_primary_bet = None
    if hhad_options:
        # 上游已定位 HHAD 主推 (含让平覆盖规则) 时直接采用, 不再按概率重排,
        # 避免"HHAD 行=让平、跨玩法 HHAD主推=让负"的自相矛盾。
        hhad_primary_bet = _option_at(hhad_options, hhad_primary_idx)
        if hhad_primary_bet is None:
            hhad_ranked = sorted(hhad_options, key=lambda x: x['prob'], reverse=True)
            hhad_primary_bet = hhad_ranked[0]
        # D: HHAD 陷阱护栏 — 深盘/净胜2+球侧标记 trap_risk (回测: 该侧EV -17%~-44%)
        _hhad_trap = _hhad_trap_note(hhad_primary_bet.get('option', ''), handicap)
        if _hhad_trap:
            hhad_primary_bet = dict(hhad_primary_bet)
            hhad_primary_bet['trap_risk'] = True
            hhad_primary_bet['trap_note'] = _hhad_trap

    # ===== 双选保险方案 (Pro 3.8) =====
    # 双选是3选2, 概率天然高, 不作为主推(主推代表方向判断)
    # 但作为保险方案独立输出, 供用户在方向不够明确时参考
    #
    # Ultra 11.23 (用户纠正): 双选择优改为命中率(prob)第一优先, EV仅作展示参考
    # Ultra 9.4: 双选必须与主推方向一致 (ERR-20260804-003)
    # 之前: 双选可能与主推方向完全相反(主推胜+双选平负覆盖全部结果), 推荐失去意义
    # 修复: 先过滤出包含主推方向的双选, 再在其中按命中率取最高
    # Ultra 11.22: 双选不再只限HAD, HHAD双选纳入候选 (用户要求)
    # HAD双选: 胜平/胜负/平负 (主玩法保险); HHAD双选: 让胜让平/让胜让负/让平让负 (让球盘保险)
    # 主推为HHAD方向时, HHAD双选(含主推让方向)与HAD双选同台择优;
    # 平局盲区补偿仅对HAD双选生效(平是HAD概念, 让球无直接平), 但HHAD双选命中率更高可覆盖
    # Ultra 11.23: 双选择优改为命中率(prob)第一优先, EV仅作展示参考 (用户纠正)
    #   用户铁律: "推荐的命中率为第一优先而不是看EV! 足球不是抛硬币, 每场几乎都是独立!"
    #   与 mode='prob' 主推定位一致(命中率优先, EV不参与排序), 双选同为推荐, 必须同口径
    had_double_options = [o for o in all_options if o['market'] == 'HAD双选']
    hhad_double_options = [o for o in all_options if o['market'] == 'HHAD双选']
    all_doubles = had_double_options + hhad_double_options
    double_recommend = None
    # Ultra 11.9: 双选并列输出 — 平局盲区补偿触发时, 双选作为"并列主推"输出
    # 回归: 260806周四002 平局概率进前二, 双选"胜平"覆盖实际平局, 是三条校准中唯一挽回命中的
    # 效果: 平局盲区补偿不只在保险位, 而是并列主推, 提高用户实际落地率
    double_parallel_output = False
    if all_doubles:
        # 主推方向 → 双选必须包含主推结果
        # HAD胜/平/负 以 胜/平/负 结尾; HHAD让胜/让平/让负 以 让X 表达
        primary_dir = (primary_bet or {}).get('option', '')
        primary_mkt = (primary_bet or {}).get('market', '')
        if primary_dir:
            pref_result = primary_dir[-1]  # 胜/平/负
            pref_hhad = primary_dir[4:] if primary_mkt == 'HHAD' else ''  # 让胜/让平/让负
            dbl_coverage = {
                'HAD胜平双选': {'胜', '平'},
                'HAD胜负双选': {'胜', '负'},
                'HAD平负双选': {'平', '负'},
            }
            hhad_dbl_cov = {
                'HHAD让胜让平双选': {'让胜', '让平'},
                'HHAD让胜让负双选': {'让胜', '让负'},
                'HHAD让平让负双选': {'让平', '让负'},
            }
            # 与主推方向一致的双选 (必须包含主推结果)
            aligned = []
            # Ultra 12.1: HHAD双选始终纳入候选 — 原逻辑仅主推为HHAD方向时才纳入,
            #   导致主推为HAD时让球双选被排除在池外(003让胜让平76%@2.41被漏)。
            #   纳入后由达标池按概率+赔率竞争, 与主推不兼容的HHAD双选概率天然低,
            #   进不了DOUBLE_QUALIFY_PROB达标池, 不会污染推荐。
            if pref_hhad:
                aligned += [o for o in hhad_double_options
                            if pref_hhad in hhad_dbl_cov.get(o.get('option', ''), set())]
            else:
                aligned += hhad_double_options
            # HAD双选: 始终按末字(胜/平/负)对齐, 作为跨市场保险基准
            aligned += [o for o in had_double_options
                        if pref_result in dbl_coverage.get(o.get('option', ''), set())]
            # Ultra 12.1: 剔除押注主推对立面的双选 — 达标池按赔率选时,
            #   方向矛盾的组合(如主推胜却含"负"的HAD胜负=分胜负)可能因赔率高被误选。
            #   003: HAD胜负75%@2.53(含客赢10%)赔率>让胜让平76%@2.41, 但方向矛盾,
            #   剔除对立面后让胜让平才正确胜出。对立面映射: 胜↔负/让负, 负↔胜/让胜。
            _opp_map = {'胜': {'负', '让负'}, '负': {'胜', '让胜'},
                        '平': {'胜', '负', '让胜', '让负'}}
            _opp = _opp_map.get(pref_result, set())
            if _opp:
                def _dbl_covers(o):
                    return (dbl_coverage.get(o.get('option', '')) or
                            hhad_dbl_cov.get(o.get('option', ''), set()))
                aligned = [o for o in aligned if not (_dbl_covers(o) & _opp)]
            # Ultra 11.8: 平局盲区低估补偿 (HAD专项回归 2026-08-06)
            # 回归发现(51场): 预测平局仅4场(7.8%), 实际平局13场(25.5%), 11场平局被完全漏掉
            # 根因: 模型平均平局概率27.8%标定良好, 但平局概率从未成为argmax(方向选择)
            # 修正: 当平局概率进入前二且接近胜/负(top2差<容差)时, 双选优先覆盖平局
            #       即 主推胜→胜平双选, 主推负→平负双选, 避免"硬砍平局"漏判
            # 效果: 不改变主推方向(平局仍非argmax), 但双选保险覆盖平局盲区
            #
            # Ultra 11.11: 平局盲区触发条件增强 (深度因子分析 LRN-20260809-002)
            # 因子发现(83场): 预测胜/负但实际平局23%误判率, "平"方向F1=0.00
            # 原逻辑要求 top2差<容差(3pp) 才触发, 但平局漏判代价=0命中
            # 增强: 平局概率≥25%(普通)或 top2差<容差(势均) 即触发, 放宽覆盖平局的门槛
            if had_open and aligned and len(had_probs) >= 3:
                _draw_idx = 1  # HAD 平局索引
                _sp0, _sp1, _sp2 = sorted(had_probs, reverse=True)
                _top2_gap = _sp0 - _sp1
                _draw_prob = had_probs[_draw_idx]
                _draw_in_top2 = (_sp1 == _draw_prob or _sp2 == _draw_prob)  # 平局进前二或前三
                # 触发: 平局概率≥25% 或 (平局进前二 且 top2差<容差)
                _draw_trigger = (_draw_prob >= 0.25) or (_draw_in_top2 and _top2_gap < HYBRID_PROB_TOLERANCE / 100.0)
                if _draw_trigger:
                    # Ultra 12.1: 平局盲区不再强制裁剪 aligned=[draw_base],
                    #   改为仅标记并列主推(parallel), 让达标池在完整候选中按赔率竞争。
                    #   原裁剪会让让胜让平等高赔率HHAD双选被draw_base(仅HAD胜平)顶替,
                    #   违背"命中率达标后赔率优先"。平局风险经parallel标记+insight保留提示。
                    #   注: 让胜让平等不覆盖平局的组合若达标且赔率更高会胜出(003场景),
                    #   此时平局靠"平局关注"提示而非双选兜底, 属用户确认的赔率优先取舍。
                    double_parallel_output = True
            if aligned:
                # Ultra 12.1: 双选达标池+赔率优先 (用户铁律: 命中率达标后兼顾盈利)
                # 概率≥DOUBLE_QUALIFY_PROB的双选均已满足"命中率第一"底线,
                # 池内改按赔率(avg_odds)最高选 — 同稳度下取更优赔率
                # 例003: HAD胜平90%@2.26 vs 让胜让平76%@2.41 → 均达标, 选赔率更高的让胜让平
                _qualified = [o for o in aligned if o['prob'] >= DOUBLE_QUALIFY_PROB]
                if _qualified:
                    double_recommend = _best_odds_option(_qualified)
                else:
                    double_recommend = sorted(aligned, key=lambda x: x['prob'], reverse=True)[0]
                # Ultra 11.9: 并列输出时, 双选为主推方向的并列保险(主推胜→胜平, 主推负→平负)
                if double_parallel_output:
                    double_recommend = dict(double_recommend)
                    double_recommend['parallel'] = True
        if double_recommend is None:
            # 无主推 或 无法对齐时, 回退: 达标池内赔率最高, 否则命中率最高
            _qualified = [o for o in all_doubles if o['prob'] >= DOUBLE_QUALIFY_PROB]
            if _qualified:
                double_recommend = _best_odds_option(_qualified)
            else:
                double_recommend = sorted(all_doubles, key=lambda x: x['prob'], reverse=True)[0]

    # D: HHAD 陷阱护栏 — 双选涉及深盘(让球>=2)时标记 trap_risk
    if double_recommend and 'HHAD' in str(double_recommend.get('option', '')):
        try:
            _dh = abs(float(handicap)) if handicap is not None else 0
        except (TypeError, ValueError):
            _dh = 0
        if _dh >= 2:
            double_recommend = dict(double_recommend)
            double_recommend['trap_risk'] = True
            double_recommend['trap_note'] = _deep_core(float(handicap)) + ",双选陷阱风险高"

    # ===== 纯方向判断 (Pro 3.9) =====
    # 从真单选中选概率最高的, 排除伪单选(打包两结果的)
    # 伪单选概率虚高(覆盖两个结果), 真单选才是纯方向判断
    real_singles = [o for o in single_options if o.get('selection_type') == '真单选']
    pure_direction_bet = sorted(real_singles, key=lambda x: x['prob'], reverse=True)[0] if real_singles else None

    # ===== 净胜球概率分布 (穿盘风险分析) — Ultra 4.0: 使用共享函数 =====
    if risk_snapshot is not None:
        # SWOT 只改 HAD 概率, λ/Skellam 风险快照不属于其派生链; 原样保留, 不重跑模型。
        margin_dist = dict(risk_snapshot.get('margin_dist') or {})
        pass_risk = dict(risk_snapshot.get('pass_risk') or {})
        p_win_1 = _pct_to_prob(margin_dist.get('win_1'))
        p_win_2plus = _pct_to_prob(margin_dist.get('win_2plus'))
    else:
        # Ultra 4.0: 复用compute_dc_matrix, 避免重复计算(原~15行→1行)
        dc_probs, margin_probs = compute_dc_matrix(lam_h, lam_a, use_negbin=True, use_dc=True, mu=mu, upgrades=upgrades)
        p_win_2plus = sum(v for k, v in margin_probs.items() if k >= 2)
        p_win_1 = margin_probs.get(1, 0)
        p_draw = margin_probs.get(0, 0)
        p_lose = sum(v for k, v in margin_probs.items() if k < 0)
        margin_dist = {
            'win_2plus': round(p_win_2plus * 100, 1),
            'win_1': round(p_win_1 * 100, 1),
            'draw': round(p_draw * 100, 1),
            'lose': round(p_lose * 100, 1),
        }

    # ===== Ultra 11.33: 胜平负双推荐 = 6单选概率Top2 (命中率第一优先) =====
    # 背景: 用户明确要求 "推荐只取6个选项中概率最高的两项" (胜平负列含had+hhad).
    #       旧实现(Ultra 11.30/11.32)把净胜球拆原子区间再映射选项, 但 win 被拆成
    #       win_2plus + win_1 两片, HAD胜(覆盖两片,P≈48%)被碎片化, 反被单个的
    #       lose/draw 区间比下去 → 出现 "主推HAD胜, 双推却推HAD负/平" 的主推矛盾,
    #       且可能把概率最低的HAD选项推进推荐 (违背"命中率第一优先"). (ERR-20260810-011)
    # 方案: 直接对6个单选(HAD胜/平/负 + HHAD让胜/让平/让负)按模型融合概率降序取Top2.
    #       - 主推必然在推荐首位 (主推=概率最高单选), 不再矛盾
    #       - 命中率第一, EV仅标注
    # 冗余规避: 若Top2为同一选项(受让盘/半球盘区间映射重合的旧病), 顺延取下一个不同选项.
    _singles_sorted = sorted(single_options, key=lambda x: x['prob'], reverse=True)
    wdl_picks = []
    for _o in _singles_sorted:
        if len(wdl_picks) >= 2:
            break
        _key = (_o['market'], _o['option'])
        if _key not in {(p['market'], p['option']) for p in wdl_picks}:
            wdl_picks.append({'market': _o['market'], 'option': _o['option'], 'prob': _o['prob']})
    # 兜底: 万一单选不足2个, 用主推+HHAD主推补齐
    if len(wdl_picks) < 2:
        for _o in (primary_bet, hhad_primary_bet):
            if _o and (_o.get('market'), _o.get('option')) not in {(p['market'], p['option']) for p in wdl_picks}:
                wdl_picks.append({'market': _o.get('market'), 'option': _o.get('option'), 'prob': _o.get('prob')})

    # 穿盘风险: P(赢恰好|handicap|球) = 让平命中概率
    pass_risk_prob = 0.0
    pass_risk_level = '低'
    pass_risk_desc = ''

    # Ultra 11.11: 让平高发窗口检测 (深度因子分析 LRN-20260809-002)
    # 因子发现(83场): 受让盘让平率36% vs 让球盘23%; 中等难度(45-65)让平率高达44%
    # 让平盲区根因: ①受让盘主队"恰好输1球"易被让平 ②中等难度双方无压倒性身位最易被让平咬住
    # Ultra 11.14: 触发条件回测放宽 (LRN-20260809-005)
    #   回测(19场让平): 原条件(恰1球>20%+中难度45-65)覆盖率仅63%(12/19);
    #   放宽(恰1球≥18%+难度40-70)覆盖率84%(16/19), 对照场双选命中率75%→80%不降反升
    #   因为让平覆盖双选覆盖"让平侧HAD方向+平"两个大类, 命中率高, 放宽触发反而更稳
    #   受让盘让平率36%>让球盘23%, 故受让盘不强制难度限制(恰1球≥18%即标记)
    # Ultra 11.15: 大规模回测修正触发信号 (LRN-20260809-006, historical_odds.db 4397场)
    #   大规模下受让盘让平率23.9% vs 让球盘24.9% 几乎无差(小样本36%>23%不成立);
    #   恰1球≥20%区分度弱; 真正有区分度的是 HHAD让平隐含概率:
    #   未去margin HHAD让平P≥0.30 → 让平率29.4% (843场) vs 基准24.6% (+4.8pp)
    #   是唯一统计显著的让平强信号, 双选命中85.8%
    # Ultra 11.16: 恰1球辅助收紧 (LRN-20260809-007, 4397场)
    #   原辅助"恰1球≥0.20"太宽泛: 触发率被拉到65%, 补充场让平率仅22.3%(低于基准),
    #   把主信号区分度(+4.8)稀释到几乎归零(+0.5); 辅助收紧到恰1球≥0.26
    #   (补充场让平率30.2% +5.6pp, 与主信号同向, 不稀释)
    #   最终: 主信号未去margin HHAD让平P≥0.30 OR 辅助恰1球≥0.26
    if risk_snapshot is None:
        let_draw_hotspot = False
    else:
        let_draw_hotspot = bool(pass_risk.get('let_draw_hotspot'))
    _shou_rang = (handicap is not None and handicap > 0)  # 受让盘
    # Ultra 11.15: HHAD让平隐含概率 (1/让平赔率) — 大规模验证的最强让平信号
    _hhad_draw_odds = normalize_odds(hhad_dict.get('d') if hhad_dict else None)
    _hhad_draw_impl = (1.0 / _hhad_draw_odds) if _hhad_draw_odds is not None and _hhad_draw_odds > 1.0 else None

    if risk_snapshot is None and handicap is not None and handicap < 0:  # 主队让球
        abs_h = abs(int(handicap))
        pass_risk_prob = margin_probs.get(abs_h, 0)
        if pass_risk_prob >= 0.25:
            pass_risk_level = '高'
            pass_risk_desc = f'主队赢恰好{abs_h}球概率{pass_risk_prob*100:.0f}%，穿盘风险高，让平值得考虑'
        elif pass_risk_prob >= 0.15:
            pass_risk_level = '中'
            pass_risk_desc = f'主队赢恰好{abs_h}球概率{pass_risk_prob*100:.0f}%，穿盘风险中等，让平有可能'
        else:
            pass_risk_level = '低'
            pass_risk_desc = f'主队赢恰好{abs_h}球概率{pass_risk_prob*100:.0f}%，穿盘风险低'
        # Ultra 11.16: 让球盘触发 = HHAD让平P≥0.30(主信号) OR 恰1球≥0.26(收紧辅助)
        if ((_hhad_draw_impl is not None and _hhad_draw_impl >= 0.30)
                or pass_risk_prob >= 0.26):
            let_draw_hotspot = True
    elif risk_snapshot is None and handicap is not None and handicap > 0:  # 主队受让
        abs_h = abs(int(handicap))
        pass_risk_prob = margin_probs.get(-abs_h, 0)
        if pass_risk_prob >= 0.25:
            pass_risk_level = '高'
            pass_risk_desc = f'主队输恰好{abs_h}球概率{pass_risk_prob*100:.0f}%，穿盘风险高，让平值得考虑'
        elif pass_risk_prob >= 0.15:
            pass_risk_level = '中'
            pass_risk_desc = f'主队输恰好{abs_h}球概率{pass_risk_prob*100:.0f}%，穿盘风险中等'
        else:
            pass_risk_level = '低'
            pass_risk_desc = f'主队输恰好{abs_h}球概率{pass_risk_prob*100:.0f}%，穿盘风险低'
        # Ultra 11.16: 受让盘触发 = HHAD让平P≥0.30(主信号) OR 恰1球≥0.26(收紧辅助)
        if ((_hhad_draw_impl is not None and _hhad_draw_impl >= 0.30)
                or pass_risk_prob >= 0.26):
            let_draw_hotspot = True
    elif risk_snapshot is None:
        pass_risk_desc = '无让球，无穿盘风险'

    if risk_snapshot is None:
        pass_risk = {
            'prob': round(pass_risk_prob * 100, 1),
            'level': pass_risk_level,
            'desc': pass_risk_desc,
            'let_draw_hotspot': let_draw_hotspot,  # Ultra 11.11: 让平高发窗口标记
        }
        # Ultra 11.11: 让平高发窗口 → 穿盘风险至少"中" (让平率高发=穿盘高发)
        # 让平高发窗口让平率44%(中等难度)远高于让球盘23%, 是穿盘风险的强信号
        if let_draw_hotspot and pass_risk_level == '低':
            pass_risk['level'] = '中'
            pass_risk['desc'] = (pass_risk_desc + ' | 让平高发窗口(受让/中难度), 注意让平覆盖').strip()
    else:
        pass_risk_level = pass_risk.get('level') if pass_risk.get('level') in ('低', '中', '高') else '低'
        pass_risk_desc = pass_risk.get('desc') or '穿盘风险不可用'

    # ===== 风险评估 (命中率优先, EV仅作参考) =====
    if primary_bet:
        # Ultra 3.0: 按需计算EV最高选项 (EV不参与选推, 仅作对比提示)
        ev_options = [o for o in all_options if o.get('ev_pct') is not None]
        ev_best = max(ev_options, key=lambda x: x['ev_pct']) if ev_options else None
        if ev_best and ev_best != primary_bet and primary_bet.get('ev_pct') is not None:
            ev_gap = ev_best['ev_pct'] - primary_bet['ev_pct']
            if ev_gap > 10:
                risk_assessment += (
                    f"EV参考: {ev_best['option']}(EV={ev_best['ev_pct']}%)"
                    f"比主推高{ev_gap:.0f}%, 命中率优先选概率最高"
                )

        # 低赔率薄利提示
        if primary_bet['odds'] is not None and primary_bet['odds'] < 1.60:
            if not risk_assessment:
                risk_assessment = ''
            risk_assessment += (
                f"。主推赔率{primary_bet['odds']}偏低, 建议小注"
            )

    # ===== 综合洞察生成 (Ultra 1.0: 精简, 降低token) =====
    insight_parts = []
    mode_label = '命中优先'

    def fmt_bet(bet, prefix='', extra=''):
        if not bet:
            return ''
        odds_s = f"@{bet['odds']}" if bet.get('odds') is not None else '@—(赔率缺失)'
        prob_s = f"{bet['prob']}%" if bet.get('prob') is not None else '—'
        ev_s = f"{bet['ev_pct']}%" if bet.get('ev_pct') is not None else '—'
        extra_s = f',{extra}' if extra else ''
        return f"{prefix}{bet['option']}{odds_s}(P={prob_s},EV={ev_s}{extra_s})"

    if primary_bet:
        insight_parts.append(f"[{mode_label}]主推{fmt_bet(primary_bet)}")
    if hhad_primary_bet:
        insight_parts.append(f"HHAD主推{fmt_bet(hhad_primary_bet)}")
    if pure_direction_bet and pure_direction_bet['option'] != (primary_bet['option'] if primary_bet else ''):
        insight_parts.append(f"纯方向{fmt_bet(pure_direction_bet)}")
    if double_recommend:
        if double_recommend.get('parallel'):
            insight_parts.append(fmt_bet(double_recommend, '双选并列主推', '平局盲区覆盖'))
        else:
            insight_parts.append(fmt_bet(double_recommend, '双选保险'))
        if double_recommend.get('trap_risk'):
            insight_parts.append(f"⚠️ 让球陷阱: {double_recommend.get('trap_note', '深盘陷阱风险')}")
    if hhad_primary_bet and hhad_primary_bet.get('trap_risk'):
        insight_parts.append(f"⚠️ HHAD陷阱: {hhad_primary_bet.get('trap_note', '让球陷阱风险')}")
    if risk_assessment:
        insight_parts.append(risk_assessment.lstrip('。'))
    if pass_risk_level in ('高', '中'):
        insight_parts.append(pass_risk_desc)

    # 让平价值提示 (仅在有正EV或高穿盘风险时)
    # Ultra 2.0: 修复 opt_map 在定义前使用的bug
    opt_map = {o['option']: o for o in all_options}  # 提前定义
    let_draw_opt = opt_map.get('HHAD让平')
    # Ultra 11.11: 让平高发窗口消费 (深度因子分析 LRN-20260809-002)
    # 因子发现(83场): 受让盘让平率36% vs 让球盘23%; 中等难度45-65让平率44%
    # 让平高发窗口 = 受让/让球盘 + 恰好1球差>20% + 中等难度
    # 此时即使让平EV不为正, 也主动提示让平作为高发方向的覆盖选项
    if let_draw_opt:
        if let_draw_opt['value']:
            insight_parts.append(f"让平正EV({let_draw_opt['ev_pct']}%)@{let_draw_opt['odds']},价值投注")
        elif pass_risk_level == '高':
            _ld_ev_s = f"{let_draw_opt['ev_pct']}%" if let_draw_opt['ev_pct'] is not None else '—'
            _ld_odds_s = f"@{let_draw_opt['odds']}" if let_draw_opt['odds'] is not None else '@—(赔率缺失)'
            insight_parts.append(f"让平EV={_ld_ev_s}{_ld_odds_s},穿盘高风险")
        if let_draw_hotspot:
            _ld_odds_s = f"@{let_draw_opt['odds']}" if let_draw_opt['odds'] is not None else '@—(赔率缺失)'
            insight_parts.append(f"让平高发窗口(让平率高达44%,受让/中难度),建议覆盖让平{_ld_odds_s}")

    # ===== Ultra 11.13: 让平覆盖双选 (LRN-20260809-004 深度因子/回归) =====
    # 背景: 用户被让平坑太多次, 要求"让平概率大时体现在胜平负(HAD)双选里, 不单推让平"
    # 回归(88场): 实际让平23场, 现状单选(让胜/让负)0/23全失(-100%);
    #   含让平双选 23/23覆盖让平; HAD双选"让平侧+平"能兜住让平+HAD平局
    # 因子: xG差NOT让平信号(让平|ΔxG|0.19 vs 非0.13, 让平反而xG差更大);
    #   中等难度(45-65)才是让平最强信号(让平64% vs 非让平25%, 3倍区分度)
    # 关键映射: 让平在HAD里的对应结果 —
    #   让球盘(主让-1..): 让平=主队恰好赢1球 = HAD"胜"
    #   受让盘(主受+1..): 让平=主队恰好输1球 = HAD"负"
    # 设计: 让平高发窗口(let_draw_hotspot)触发时, 强制HAD双选落在"让平侧+平",
    #   即 让球盘→HAD胜平双选, 受让盘→HAD平负双选 (让平侧+平, 兜住让平+平局)
    #   不改变主推方向(让胜/让负仍是概率最高), 双选作为并列保险输出
    let_draw_double = None
    if let_draw_hotspot and _triple_ok(had_dict):
        _ld_odds_list = [had_dict['h'], had_dict['d'], had_dict['a']]
        # 让平对应的HAD侧 + 平, 构成覆盖双选
        if handicap is not None and handicap < 0:  # 让球盘: 让平=HAD胜 → 胜平双选
            _ld_cover_idx = 0  # HAD胜
            _ld_cover_label = 'HAD胜平双选'
            _ld_cover_desc = '主队让球,让平=主队恰好赢1球=HAD胜,胜平双选兜住让平+平局'
        else:  # 受让/平盘: 让平=HAD负 → 平负双选
            _ld_cover_idx = 2  # HAD负
            _ld_cover_label = 'HAD平负双选'
            _ld_cover_desc = '主队受让,让平=主队恰好输1球=HAD负,平负双选兜住让平+平局'
        _p_side = had_probs[_ld_cover_idx]  # 让平侧的HAD概率(胜或负)
        _p_draw = had_probs[1]              # 平
        _o_side = _ld_odds_list[_ld_cover_idx]
        _o_draw = _ld_odds_list[1]
        _combined = _p_side + _p_draw
        if _combined > 0:
            _ld_avg_odds = (_p_side * _o_side + _p_draw * _o_draw) / _combined
            _ld_roi = (_p_side * _o_side + _p_draw * _o_draw - 2) / 2
            let_draw_double = {
                'market': 'HAD双选',
                'option': _ld_cover_label,
                'prob': round(_combined * 100, 1),
                'odds': round(_ld_avg_odds, 2),
                'odds_detail': f'{_o_side}/{_o_draw}',
                'bets': 2,
                'cost': 4,
                'ev_pct': round(_ld_roi * 100, 1),
                'kelly_pct': kelly_criterion(_combined, _ld_avg_odds / 2, had_margin)['stake_pct'],
                'let_draw_cover': True,
                'direction': '胜平' if _ld_cover_idx == 0 else '平负',
                'desc': _ld_cover_desc,
            }
            # 让平覆盖双选作为"并列双选"输出 (覆盖原双选, 不改变主推)
            if pass_risk_level in ('高', '中'):
                double_recommend = dict(let_draw_double)
                double_parallel_output = True
                insight_parts.append(
                    f"让平覆盖双选{_ld_cover_label}@{_ld_avg_odds:.2f}"
                    f"(P={_combined*100:.0f}%,ROI={_ld_roi*100:+.0f}%,{_ld_cover_desc})"
                )

    # ===== Ultra 11.17: 让平直推 (LRN-20260809-005) =====
    # 背景: 用户要求预测报告直接看到"让平"推荐。历史实际让平率≈25%(近1/4),
    #   但让平概率(23-31%)从未成为HHAD argmax(让胜/让负更高), 导致报告从不直接推让平,
    #   让平只作为HAD双选(让平侧+平)兜底出现, 用户无法直观看到单推让平。
    # 依据: 模型自检验证(843场)显示 未去margin HHAD让平P≥0.30 → 让平实际率29.4%(+4.8pp),
    #   是唯一统计显著的让平强信号; 让球/受让盘基准让平率≈24.6%。
    # 设计: 让平作为独立直推信号输出, 不再只藏在覆盖双选里。触发条件(满足任一):
    #   Ultra 11.32: 去掉条件②的"EV>0"硬门槛 — EV仅参考, 不参与推荐触发 (ERR-20260810-008)
    #   ① HHAD让平概率≥0.28 (接近模型最强信号0.30, 显著高于基准24.6%)
    #   ② HHAD让平概率≥0.25 且 让平高发窗口(let_draw_hotspot)触发
    #   若让平已是HHAD主推(hhad_primary_bet), 不重复输出(主推卡已展示)。
    let_draw_rec = None
    if let_draw_opt:
        _ldr_prob = let_draw_opt.get('prob')   # 已为百分比(如26.1)
        _ldr_ev = let_draw_opt.get('ev_pct')   # 已为百分比(如+9.6)
        _ldr_odds = normalize_odds(let_draw_opt.get('odds'))
        _ldr_already_primary = (hhad_primary_bet or {}).get('option') == 'HHAD让平'
        _ldr_trigger = (_ldr_prob is not None and
                        ((_ldr_prob >= 28) or (_ldr_prob >= 25 and let_draw_hotspot)))
        if _ldr_trigger and not _ldr_already_primary:
            let_draw_rec = {
                'market': 'HHAD',
                'option': 'HHAD让平',
                'prob': round(_ldr_prob, 1),
                'odds': _ldr_odds,
                'odds_detail': str(_ldr_odds) if _ldr_odds is not None else '赔率缺失',
                'ev_pct': _ldr_ev,
                'let_draw_direct': True,
                'direction': '让平',
                'desc': '让平直推: 模型对让平(恰好1球差)给出独立推荐',
            }
            _ldr_reason = []
            if _ldr_prob >= 28:
                _ldr_reason.append(f"P={_ldr_prob:.0f}%≥28%强信号")
            if let_draw_hotspot:
                _ldr_reason.append("让平高发窗口")
            _ldr_odds_s = f'@{_ldr_odds}' if _ldr_odds is not None else '赔率缺失'
            _ldr_ev_s = f'{_ldr_ev:+.0f}%' if _ldr_ev is not None else '—'
            insight_parts.append(
                f"让平直推{_ldr_odds_s}(P={_ldr_prob:.0f}%,EV={_ldr_ev_s},"
                f"历史让平率≈25%{(';'+';'.join(_ldr_reason)) if _ldr_reason else ''})"
            )

    # ===== Ultra 11.18: 平局关注 (LRN-20260809-008) =====
    # 背景: 用户质疑"足球胜平负只有三种结果, 却从不见主推平"。
    #   实证(4484场历史): 全局真实平局率24.7%, 但市场隐含平局概率均值仅24.5%,
    #   主胜43.7%/客胜31.8%均显著更高; 平局隐含概率成为HAD三选项最高的场次仅0.2%。
    #   且主推常被HHAD让方向(伪单选, 覆盖两结果)抢走, 故平局只作为双选兜底出现。
    # 设计: 当融合后平局概率显著高于基准(≥30%)且平局不是整体主推时,
    #   输出平局关注标记, 与让平直推一样以醒目一行文字提示, 而非只藏双选。
    # 触发: 平局概率≥30% (历史实证: 平局隐含30-34%时实际平局率36.6%, +12pp显著)
    # 未开盘 HAD: had_probs 只是缺省锚推出来的展示值, 不代表市场, 不驱动平局关注。
    draw_attention = None
    if had_open and had_probs and len(had_probs) >= 3:
        _dar_p = had_probs[1]  # HAD平局融合概率
        # 平赔缺失保留 None (不补 0), 缺失时展示 "—" 且 EV 不计算
        _dar_odds = had_dict.get('d') if had_dict else None
        if _dar_odds is not None:
            try:
                _dar_odds = float(_dar_odds) if float(_dar_odds) > 0 else None
            except (TypeError, ValueError):
                _dar_odds = None
        _primary_is_draw = (primary_bet or {}).get('option') == 'HAD平'
        # 回测定参 (2026-08, 4449场): 平局≥30% 强信号; ≥26% 且 top2差≤10pp 为"平局价值单"
        # (26-30%区间平局率33%, 虽低于argmax但EV优于热门方向, 值得并列提示而非藏进双选)
        _dar_gap = max(had_probs[0], had_probs[2]) - _dar_p
        _dar_trigger = _dar_p >= 0.30 or (_dar_p >= 0.26 and _dar_gap <= 0.10)
        if _dar_trigger and not _primary_is_draw:
            _dar_ev = (_dar_p * _dar_odds - 1) if _dar_odds is not None else None
            _dar_strong = _dar_p >= 0.30
            draw_attention = {
                'market': 'HAD',
                'option': 'HAD平',
                'prob': round(_dar_p * 100, 1),
                'odds': _dar_odds,
                'odds_detail': f'{_dar_odds}' if _dar_odds is not None else '—',
                'ev_pct': round(_dar_ev * 100, 1) if _dar_ev is not None else None,
                'draw_attention': True,
                'draw_value': _dar_strong,  # 强信号 vs 价值单
                'direction': '平',
                'desc': ('平局关注: 平局概率显著高于基准(24.7%), 注意平局'
                         if _dar_strong else
                         '平局价值单: P平≥26%且差≤10pp, 平局与热门方向接近, EV优于热门'),
            }
            _dar_odds_s = f"@{_dar_odds}" if _dar_odds is not None else "@—(平赔缺失)"
            _dar_ev_s = f"EV={_dar_ev*100:+.0f}%" if _dar_ev is not None else "EV=—"
            insight_parts.append(
                f"平局{'关注' if _dar_strong else '价值单'}{_dar_odds_s}(P={_dar_p*100:.0f}%,"
                f"{_dar_ev_s},差{_dar_gap*100:.0f}pp"
                f"{'平局概率显著偏高高发' if _dar_strong else '平局与热门接近值得并列考虑'})"
            )

    # ===== Ultra 11.19: 平局窗口HHAD优先 (LRN-20260809-009) =====
    # 背景: 260809周日001-011因子分析发现 平局场次 HAD 0/3(0%) vs HHAD 2/3(67%)
    #   平局是当前最大漏点(全库101场实际平局27场, 仅预测6场, 漏判20场)。
    #   根因: HAD单选制下平局概率再高(26-32%)也排不进胜/负之前成为argmax,
    #   平局概率标定良好却永远选不中 → HAD对平局结构性失效。
    # 关键洞察: 平局场次的判别力在让球盘(HHAD)而非胜平负(HAD)。
    #   让球盘把强弱拉到接近, 让平(平局)窗口天然更高, 且HHAD方向不受
    #   "平局概率排不进前二"的约束(让胜/让负概率更分散, 让平更接近主导)。
    # 设计: 当HAD平局概率≥30%(平局关注触发)时, 标记此场为"平局窗口",
    #   提示用户 HHAD 优先参考(让球方向判别力更强), 而非只看HAD主胜/主负。
    #   不改变HAD主推方向(平局仍非argmax), 不改变HHAD概率(模型已标定),
    #   仅新增一个"平局场次让球盘优先"的消费侧标记, 供PDF/JSON醒目展示。
    draw_window_hhad_priority = False
    # 升级9: 平局窗口 logistic 概率化 — 硬阈值(平P≥30%)一刀切,
    # 模型用 [P平, top2差] 输出HHAD判别力优于HAD的概率,
    # 回归库样本充足时按概率触发(P≥0.6), 缺参时自动回退下方硬规则。
    _dw_model_p = None
    if had_open and mu and (upgrades or {}).get('draw_window_model') and (upg_params or {}).get('draw_window'):
        try:
            _dwm = mu.DrawWindowModel()
            _dwm.w = upg_params['draw_window']['w']
            _sp_sorted = sorted(had_probs, reverse=True)
            # 修复 train/serve 错位: 特征维数与训练一致 (仅 [P平, top2差])
            _dw_x = [had_probs[1], _sp_sorted[0] - _sp_sorted[1]]
            _dw_model_p = _dwm.predict(_dw_x)
        except Exception:
            _dw_model_p = None
    if draw_attention is not None:
        draw_window_hhad_priority = True
        _hhad_dir_val = (hhad_primary_bet or {}).get('option', '')
        _hhad_odds_val2 = (hhad_primary_bet or {}).get('odds')
        # Ultra 11.19: HHAD主推缺失(未开盘)时, 给出通用让球盘优先提示, 避免"参考@0"
        if _hhad_dir_val and _hhad_odds_val2 and _hhad_odds_val2 > 0:
            _dw_ref = f"HHAD参考{_hhad_dir_val}@{_hhad_odds_val2}"
        else:
            _hhad_h = (hhad_dict or {}).get('h')
            _dw_ref = ("让球盘方向优先参考HHAD"
                       if isinstance(_hhad_h, (int, float)) and _hhad_h > 0
                       else "让球盘未开盘, 平局概率偏高注意提防")
        insight_parts.append(
            f"平局窗口HHAD优先: HAD平局P={_dar_p*100:.0f}%(差{_dar_gap*100:.0f}pp),让球盘判别力更稳"
            f",{_dw_ref}"
        )
    elif had_open and _dw_model_p is not None and _dw_model_p >= 0.6:
        # 模型触发(硬规则未触发时): 平局概率未达30%但特征组合指向HHAD更稳
        draw_window_hhad_priority = True
        insight_parts.append(
            f"平局窗口HHAD优先(模型P={_dw_model_p:.0%}≥60%): 让球盘判别力更稳"
        )

    # 净胜球分布提示 (刷新时若快照缺失则不猜概率)
    if p_win_1 is not None and p_win_2plus is not None and p_win_1 > p_win_2plus:
        insight_parts.append(f"赢1球({p_win_1*100:.0f}%)>赢2+球({p_win_2plus*100:.0f}%),小胜概率大")

    # HHAD单选 vs HAD双选对比
    double_compare = []
    dir_pairs = [
        ('HHAD让负', 'HAD平负双选', '客队不败'),
        ('HHAD让胜', 'HAD胜平双选', '主队不败'),
    ]
    # opt_map 已在上方定义
    for hhad_label, had_label, direction in dir_pairs:
        hhad_opt = opt_map.get(hhad_label)
        had_opt = opt_map.get(had_label)
        if hhad_opt and had_opt:
            prob_diff = had_opt['prob'] - hhad_opt['prob']
            if abs(prob_diff) > 0:
                winner = had_label if prob_diff > 0 else hhad_label
                double_compare.append(f"{direction}:{winner}高{abs(prob_diff):.0f}%")
    if double_compare:
        insight_parts.append(' '.join(double_compare))

    insight = '。'.join(insight_parts) if insight_parts else '无明显信号'
    # 受让盘(+1等)洞察文案统一术语: HHAD让胜/让平/让负 → 受让胜/受让平/受让负
    insight = _hhad_display_label(insight, handicap)

    # Ultra 3.0: 精简返回结构, 降低token消耗 ~40%
    # 移除: value_bets (可从all_ranked派生), risk_assessment/double_compare (已折叠进insight)
    # 精简: all_ranked 仅保留top5 + 每项仅保留核心字段
    def slim_option(o):
        """精简单个选项的字段, 保留核心信息"""
        slim = {
            'opt': o['option'],
            'mkt': o['market'],
            'prob': o['prob'],
            'odds': o['odds'],
            'ev': o['ev_pct'],
        }
        if o.get('selection_type'):
            slim['type'] = o['selection_type']
        return slim

    # Ultra 11.10 铁律: 预测报告须正确标注让/受让 — 受让盘输出副本统一术语
    # (ERR-20260811-002: cross_market 各 HHAD 输出项此前未过 _hhad_display_label,
    #  JSON摘要"HHAD主推: HHAD让胜@..." 与 insight(已整体转换)矛盾;
    #  仅转换输出副本, 原对象保留"让X"供内部逻辑比较(如 _ldr_already_primary=='HHAD让平'))
    def _hhad_out(o):
        if not o or not isinstance(o, dict):
            return o  # 布尔标记(double_parallel_output)等非 dict 原样返回
        cp = dict(o)
        # slim dict 用 'mkt', 完整 dict 用 'market' — 两者都检查
        if str(cp.get('market') or cp.get('mkt') or '').startswith('HHAD'):
            for _f in ('option', 'opt'):
                if _f in cp:
                    cp[_f] = _hhad_display_label(cp[_f], handicap)
        return cp

    all_ranked_slim = [_hhad_out(slim_option(o)) for o in all_ranked[:3]]  # 仅top3

    return {
        # 输入快照只用于后续概率刷新, 不参与展示排序; 避免旧 JSON 从 ev 文案反解赔率。
        'market_inputs': {
            'had_odds': had_odds_list,
            'hhad_odds': hhad_odds_list,
            'hhad_probs': hhad_probs,
            'margins': {'HAD': had_margin, 'HHAD': hhad_margin},
            'had_open': had_open,
        },
        'top3': all_ranked_slim,  # Ultra 6.0: 精简为top3
        'primary_bet': _hhad_out(primary_bet),
        'hhad_primary_bet': _hhad_out(hhad_primary_bet),
        'wdl_picks': [_hhad_out(p) for p in wdl_picks],  # Ultra 11.30: 胜平负共斥双推(净胜球互斥Top2)
        'let_draw_rec': _hhad_out(let_draw_rec),  # Ultra 11.17: 让平直推
        'draw_attention': draw_attention,  # Ultra 11.18: 平局关注
        'draw_window_hhad_priority': draw_window_hhad_priority,  # Ultra 11.19: 平局窗口HHAD优先
        'double_recommend': _hhad_out(double_recommend),
        'double_parallel_output': _hhad_out(double_parallel_output),
        'pure_direction_bet': _hhad_out(pure_direction_bet),
        'primary_mode': mode,
        'pass_risk': pass_risk,
        'margin_dist': margin_dist,
        'insight': insight,
    }


def _odds_vec_or_none(raw):
    if not isinstance(raw, (list, tuple)) or len(raw) != 3:
        return None
    return [normalize_odds(v) for v in raw]


def _collect_summary_odds(cross):
    """从既有摘要回收已公开的单注赔率; 只用于缺少 market_inputs 的旧 JSON。"""
    had_odds = [None, None, None]
    hhad_odds = [None, None, None]

    def put_single(option, market, odds):
        odds = normalize_odds(odds)
        if odds is None:
            return
        option = _canonical_hhad_option(option)
        if '双选' in option:
            return
        if market == 'HAD' or option.startswith('HAD'):
            for idx, label in enumerate(('HAD胜', 'HAD平', 'HAD负')):
                if option.startswith(label):
                    had_odds[idx] = odds
        elif market == 'HHAD' or option.startswith('HHAD'):
            idx = _hhad_option_idx(option)
            if idx is not None:
                hhad_odds[idx] = odds

    def put_double_detail(option, detail):
        if not isinstance(detail, str):
            return
        vals = re.findall(r'\d+(?:\.\d+)?', detail)
        if len(vals) != 2:
            return
        odds = [normalize_odds(v) for v in vals]
        option = _canonical_hhad_option(option)
        if option.startswith('HAD'):
            target = had_odds
            labels = ('胜', '平', '负')
        elif option.startswith('HHAD'):
            target = hhad_odds
            labels = ('让胜', '让平', '让负')
        else:
            return
        selected = [idx for idx, label in enumerate(labels) if label in option]
        if len(selected) == 2:
            for pos, idx in enumerate(selected):
                target[idx] = odds[pos]

    for slim in cross.get('top3') or []:
        if not isinstance(slim, dict):
            continue
        option = slim.get('opt') or slim.get('option') or ''
        market = slim.get('mkt') or slim.get('market') or ''
        put_single(option, market, slim.get('odds'))
    for key in ('primary_bet', 'hhad_primary_bet', 'pure_direction_bet',
                'double_recommend', 'let_draw_rec', 'draw_attention'):
        item = cross.get(key)
        if not isinstance(item, dict):
            continue
        option = item.get('option') or ''
        put_single(option, item.get('market') or '', item.get('odds'))
        put_double_detail(option, item.get('odds_detail'))
    return had_odds, hhad_odds


def _hhad_final_idx(hhad, cross):
    """取让平覆盖后的实际方向; 仅在明确未覆盖时才允许使用 argmax。"""
    direction = hhad.get('dir')
    direction_map = {'让胜': 0, '受让胜': 0, '让平': 1, '受让平': 1, '让负': 2, '受让负': 2}
    if direction in direction_map:
        return direction_map[direction]
    idx = _hhad_option_idx((cross.get('hhad_primary_bet') or {}).get('option'))
    if idx is not None:
        return idx
    if hhad.get('draw_coverage') is True:
        return 1
    if hhad.get('draw_coverage') is False:
        idx = _hhad_option_idx(hhad.get('argmax_dir'))
        if idx is not None:
            return idx
        try:
            idx = int(hhad.get('argmax_idx'))
            return idx if 0 <= idx < 3 else None
        except (TypeError, ValueError, OverflowError):
            return None
    return None


def refresh_cross_market_after_swot(result, had_probs, direction):
    """用 SWOT 后的 HAD 概率刷新跨玩法派生摘要, 不读取 prob_state、不重跑模型。

    返回 False 表示旧结果缺少必要的 HHAD 概率/λ 风险输入, 调用方仍可只同步 HAD 主推。
    """
    if not isinstance(result, dict) or not isinstance(result.get('cross_market'), dict):
        return False
    cross = result['cross_market']
    had = result.get('HAD') if isinstance(result.get('HAD'), dict) else {}
    hhad = result.get('HHAD') if isinstance(result.get('HHAD'), dict) else {}
    had_probs = _prob_vec(had_probs)
    had_idx = {'胜': 0, '平': 1, '负': 2}.get(direction)
    if had_probs is None or had_idx is None:
        return False

    old_primary = cross.get('primary_bet') if isinstance(cross.get('primary_bet'), dict) else {}
    primary_market = old_primary.get('market')
    if primary_market not in ('HAD', 'HHAD'):
        old_option = old_primary.get('option') or ''
        primary_market = 'HHAD' if old_option.startswith('HHAD') else ('HAD' if old_option.startswith('HAD') else None)

    inputs = cross.get('market_inputs') if isinstance(cross.get('market_inputs'), dict) else {}
    hhad_probs = _prob_vec(inputs.get('hhad_probs')) or _pct_vec(hhad.get('p'))
    hhad_idx = _hhad_final_idx(hhad, cross)
    if hhad_probs is not None and hhad_idx is None:
        return False
    if primary_market == 'HHAD' and hhad_probs is None:
        return False

    had_odds = _odds_vec_or_none(inputs.get('had_odds'))
    hhad_odds = _odds_vec_or_none(inputs.get('hhad_odds'))
    summary_had, summary_hhad = _collect_summary_odds(cross)
    if had_odds is None:
        had_odds = summary_had
    if hhad_odds is None:
        hhad_odds = summary_hhad
    for idx in range(3):
        if had_odds[idx] is None:
            had_odds[idx] = summary_had[idx]
        if hhad_odds[idx] is None:
            hhad_odds[idx] = summary_hhad[idx]
    # 顶层结构化字段是当前选中方向的权威状态; 翻盘后未同步的 odds=None 不得被快照复活。
    if 'odds' in had:
        had_odds[had_idx] = normalize_odds(had.get('odds'))
    if 'draw_odds' in had:
        had_odds[1] = normalize_odds(had.get('draw_odds'))
    if hhad_idx is not None and 'odds' in hhad:
        hhad_odds[hhad_idx] = normalize_odds(hhad.get('odds'))
    had_dict = dict(zip(('h', 'd', 'a'), had_odds))
    hhad_dict = dict(zip(('h', 'd', 'a'), hhad_odds))

    risk_snapshot = None
    if isinstance(cross.get('pass_risk'), dict) or isinstance(cross.get('margin_dist'), dict):
        risk_snapshot = {
            'pass_risk': cross.get('pass_risk') if isinstance(cross.get('pass_risk'), dict) else {},
            'margin_dist': cross.get('margin_dist') if isinstance(cross.get('margin_dist'), dict) else {},
        }
        lam_h = lam_a = None
    else:
        lam_parts = re.findall(r'\d+(?:\.\d+)?', str(result.get('lam') or ''))
        if len(lam_parts) != 2:
            return False
        try:
            lam_h, lam_a = (float(v) for v in lam_parts)
        except (TypeError, ValueError, OverflowError):
            return False
        if not all(isfinite(v) and v >= 0 for v in (lam_h, lam_a)):
            return False

    margins = dict(inputs.get('margins') or {})
    kelly = result.get('kelly') if isinstance(result.get('kelly'), dict) else {}
    for market in ('HAD', 'HHAD'):
        if margins.get(market) is None and isinstance(kelly.get(market), dict):
            margins[market] = kelly[market].get('pool_margin')

    try:
        handicap = float(hhad.get('handicap')) if hhad.get('handicap') is not None else None
    except (TypeError, ValueError, OverflowError):
        handicap = None
    if handicap is not None and not isfinite(handicap):
        handicap = None
    had_open = had.get('had_open', inputs.get('had_open', True))
    refreshed = compute_cross_market_value(
        had_probs, had_dict, hhad_probs, hhad_dict, handicap, lam_h, lam_a,
        mode=cross.get('primary_mode') or 'prob', hhad_primary_idx=hhad_idx,
        had_open=bool(had_open), primary_market=primary_market, had_primary_idx=had_idx,
        allow_partial_odds=True, market_margins=margins, risk_snapshot=risk_snapshot,
    )
    result['cross_market'] = refreshed
    new_primary = refreshed.get('primary_bet')
    if isinstance(new_primary, dict) and new_primary.get('market') == 'HAD':
        if old_primary.get('market') == 'HAD' and old_primary.get('swot_pre'):
            new_primary['swot_pre'] = old_primary['swot_pre']
        new_primary['swot_synced'] = True
        if new_primary.get('odds') is None:
            new_primary['odds_note'] = '翻盘后该方向赔率未同步, EV/Kelly 不可用'
    return True


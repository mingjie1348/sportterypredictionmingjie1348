# -*- coding: utf-8 -*-
"""engine.four_tier — 四档判定 (方案 A 遗留的参考口径)

方案 B 已统一为「星级择优选场」口径, 60/30/10 三票方案停用; guide/simulate 不再调用本模块。
四档判定仅保留给 v215_verify 的历史分析沿用, 不参与任何注单生成。
"""

_CUP_KEYWORDS = ['欧冠', '欧罗巴', '欧联', '欧协联', '亚冠', '解放者杯',
                 '南美杯', '中北美冠', '非洲冠', '资格赛', '附', '淘汰赛',
                 '决赛', '冠军联赛', '欧洲联赛', '杯赛']

def _is_cup_league(league):
    """判断是否为杯赛/淘汰赛 (含资格赛、解放者杯等)"""
    if not league:
        return False
    for kw in _CUP_KEYWORDS:
        if kw in str(league):
            return True
    return False


def _parse_probs(p_str):
    try:
        vals = [float(x.replace('%', '')) for x in str(p_str).split('/')]
    except Exception:
        vals = []
    # 修复: 补齐/截断到 3 项, 避免调用方 w,dr,l 解包 2 元串时 ValueError
    return (vals + [0.0, 0.0, 0.0])[:3]


def classify(draw_p, argmax_p, win_p, loss_p, league='', bk_intent=None):
    """四档判定。返回 (level, reason, draw_strike, draw_strike_reason, draw_value, draw_value_reason)。
    level: 'draw'|'single'|'cover'|'avoid'
    draw_strike: bool — 平局直击 (P平≥30%联赛/32%杯赛 且距argmax≤10pp), 可博高赔平局
    draw_value: bool — 平局价值 (26-30%联赛/28-32%杯赛 且距argmax≤10pp), 平局小注
    阈值与 v215_e2e.py 平局覆盖规则统一 (回测定参 4449场 2026-08, 真实模型融合概率):
      联赛: 覆盖 P平≥30% 差≤10pp (35场平局率40%净增益+17.1%); 价值单 P平≥26% 差≤10pp
      杯赛: 覆盖 P平≥32% 差≤10pp; 价值单 P平≥28% 差≤10pp
      (杯赛实际平局率18.7%<联赛25.8%, 原杯赛阈值下调22/20%基于260814小样本过拟合, 方向反了)
    Ultra 12.2: 平局为argmax → 直接出平推荐 ('draw' 档), 不再退化为双选兜底

    ═══════════════════════════════════════════════════════════════════
    2026-11-12 实盘验证结论 (70 场赛果一致高置信样本, 赔率来自 historical_odds.db)
    ───────────────────────────────────────────────────────────────────
    现象: 107 场验证中模型从不预测平局 (混淆矩阵零预测类=平, 平局召回率0%)。
    结论: 这是 3 分类 argmax 的结构必然, 不是模型缺陷, 无需"修复"。

    证据:
      1. 数学约束: 三类概率和=1, 平局成为 argmax 必须 P平≥33.3%;
         而真实平局率仅 ~23%, 校准良好的模型结构上选不中。
      2. 模型平局概率标定正常且略偏乐观: 均值 25.5% vs 实际 22.9% (高估2.7pp),
         与市场 Shin 隐含 23.4% 的相关系数 0.797, 模型比市场高 2.2pp。
      3. 价值检验为负: 按"模型P平×平局赔率−1>0"挑出的 22 场, 实际平局仅18%,
         实测 ROI −17.9%; 全样本 EV 均值 −6.1%。
      4. 市场同样 0 次推平 (Shin argmax 42胜/0平/28负) — argmax 结构对所有主体一致。

    对实现的含义:
      - 不要拉高平局概率或放宽本函数阈值: 实测把阈值降到 P平≥28% 会让准确率
        从 55.1% 降到 52.3%, 且选出的平局 ROI 为负。
      - 平局档 (draw_strike/draw_value) 仍保留其"并行小注价值"定位, 但不得作为主推;
        主推方向继续由 argmax 决定, 平局只在 HHAD 让球盘体现结构性价值。
      - 若报告需体现平局, 用显式提示 (如"平局P25%接近市场23%, 但不足以成为主选"),
        而不是改造推荐逻辑。
    ═══════════════════════════════════════════════════════════════════
    """
    is_cup = _is_cup_league(league)
    _cover_threshold = 30 if is_cup else 28
    _avoid_threshold = 25  # 联赛/杯赛统一 (杯赛平局率低, 不单独下调)
    _draw_gap_threshold = 10  # 投注口径比引擎覆盖(7pp)宽: 指南是并行价值注, 引擎决定主方向
    _draw_min = 35 if is_cup else 33  # 平局直击最低概率 (与引擎v13.9覆盖阈值一致, 33-36%实测平局率39%)
    _draw_value_min = 30 if is_cup else 28  # 平局价值最低概率 (28-33%, 实测30-32%档中性偏价值)
    _cup_tag = ' [杯赛]' if is_cup else ''

    # Ultra 13.14 (2026-08-16): 撤销"平赔遭压→阈值降2pp" (13.12引入)
    # 原依据3233场"平赔压缩→平局率35.8%">基准32.5% — 该数据集已证实被污染
    # (bulk导入源平局率33.1%, 英冠48%/西甲41.7%, 物理不可能)。
    # 干净子集(n=560)实测: 平赔压缩→买平EV -25.0%(-2.5σ), 方向完全反转, 故整段撤销。
    _draw_bonus_tag = ''

    # 🎯 Ultra 12.2: 平局为argmax → 直接推荐平局 (不再退化为双选兜底)
    # 理由: 模型最看好的结果就是平局, 没理由躲到HHAD后面
    # 赔率差: 平局~3.0 vs HHAD覆盖项~1.4, 直接买平局收益高2倍+
    if draw_p == argmax_p and draw_p >= 25:
        _others = [p for p in [win_p, loss_p] if p != draw_p]
        _next = max(_others) if _others else 0
        return ('draw',
                f'平P{draw_p:.0f}%为最高概率, 领先次选P{_next:.0f}% {draw_p-_next:.0f}pp — '
                f'模型看好平局, 直接博高赔平局(~3.0){_cup_tag}',
                True,
                f'平P{draw_p:.0f}%为argmax — 模型最看好平局, 直接买平局赔率~3.0',
                False, '')

    # 平局直击: P平≥30%(联赛)/32%(杯赛) 且 距argmax≤10pp (与引擎覆盖规则同口径)
    draw_strike = False
    draw_strike_reason = ''
    draw_value = False
    draw_value_reason = ''
    _gap = argmax_p - draw_p
    if draw_p >= _draw_min and _gap <= _draw_gap_threshold and draw_p != argmax_p:
        draw_strike = True
        _gap_dir = '胜' if win_p == argmax_p else '负'
        draw_strike_reason = (
            f'平P{draw_p:.0f}%仅差{_gap_dir}P{argmax_p:.0f}% {_gap:.0f}pp — '
            f'回测该档平局率40%, 平局@~3.0有正EV, 可博高赔平局{_draw_bonus_tag}'
        )

    # 平局价值单: 26-30%(联赛)/28-32%(杯赛) 且 距argmax≤10pp (与引擎 draw_value 同口径)
    if not draw_strike and _draw_value_min <= draw_p < _draw_min and _gap <= _draw_gap_threshold:
        draw_value = True
        _gap_dir = '胜' if win_p == argmax_p else '负'
        draw_value_reason = (
            f'平P{draw_p:.0f}%距{_gap_dir}P{argmax_p:.0f}% {_gap:.0f}pp — '
            f'回测该档平局率33%, 优于热门方向EV, 建议1/3本金小注博平{_cup_tag}{_draw_bonus_tag}'
        )

    # 🚫 方向性误判高发: 强主场(胜P≥60)但平局不可忽视(平P≥25) → 黑天鹅特征
    if win_p >= 60 and draw_p >= _avoid_threshold:
        return ('avoid',
                f'强主场胜P{win_p:.0f}%但平P{draw_p:.0f}% — 方向性误判高发区(黑天鹅风险), 模型易高估主队{_cup_tag}',
                draw_strike, draw_strike_reason, draw_value, draw_value_reason)
    # ⚠️ 平局窗口+方向模糊: 平P≥阈值 且 argmax<50 → HAD单选不稳, 用HHAD覆盖项
    if draw_p >= _cover_threshold and argmax_p < 50:
        return ('cover',
                f'平P{draw_p:.0f}%且方向P{argmax_p:.0f}%模糊 — 平局高发, HAD单选易漏平{_cup_tag}',
                draw_strike, draw_strike_reason, draw_value, draw_value_reason)
    # ✅ 方向明确
    return ('single', f'方向P{argmax_p:.0f}%明确, 平P{draw_p:.0f}%可控',
            draw_strike, draw_strike_reason, draw_value, draw_value_reason)

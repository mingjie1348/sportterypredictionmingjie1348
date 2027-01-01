"""engine.intent — 庄家意图分析纯函数（无 IO、无运行时状态）

从 v215_e2e.py 迁入，行为完全一致。
"""
from engine.thresholds import (INTENT_MARKET_DIVERGENCE_PP,
                               INTENT_MARKET_PENALTY_STAR)
from engine.math import implied_probs_devig


def analyze_bookmaker_intent(had_final, had_init, model_idx, had_dirs=('胜', '平', '负'),
                             had_probs=None):
    """庄家意图 + 市场概率一致性 (2026-11-12 校准)

    资金动量五档 (初赔→即时赔 × 模型方向), 置信度增量已按本仓 154 场验证数据校准:
      strong_confirm 强确认: 模型=热门=压赔方向 → 0★ (旧 +0.5★ 已撤销: 实证 54.7% 不优于无信号 63.0%)
      confirm       确认:    模型=压赔方向(非热门) → 0★
      neutral       中性:    三方向变动均<1% → 0★
      caution       警惕:    模型遭抬赔 或 资金压在别处 → -0.5★
      fade          弃赛:    模型=最大升赔方向 → -0.5★

    市场概率一致性 (只惩罚不加奖, 避免过度自信):
      用 HAD 即时赔反演市场隐含概率, 与模型主推方向概率比较:
        分歧 > 15pp → 额外 -0.5★
        分歧 ≤ 15pp → 0 (不加不减)

    返回: dict(tier, tier_label, conf_delta, tier_delta, market_div_pp, market_penalty,
               各方向/幅度/平局信号/note), 数据不足时 tier=neutral
    """
    _keys = ('h', 'd', 'a')

    def _valid(d):
        return bool(d) and all(isinstance(d.get(k), (int, float)) and d.get(k, 0) > 1.01 for k in _keys)

    out = {
        'tier': 'neutral', 'tier_label': '中性', 'conf_delta': 0, 'tier_delta': 0,
        'market_div_pp': None, 'market_penalty': 0,
        'model_dir': had_dirs[model_idx] if isinstance(model_idx, int) and 0 <= model_idx <= 2 else None,
        'fav_dir': None, 'drop_dir': None, 'rise_dir': None,
        'drop_rel_pct': 0.0, 'rise_rel_pct': 0.0, 'model_move_rel_pct': 0.0,
        'draw_compressed': False, 'draw_drop_pct': 0.0, 'note': '',
    }
    if not (_valid(had_final) and _valid(had_init)):
        out['note'] = '初赔/即时赔不完整, 意图分析跳过'
        return out

    # moves[i] > 0 = 降赔(庄家压缩该方向回报); < 0 = 升赔
    moves = [(had_init[k] - had_final[k]) / had_init[k] * 100 for k in _keys]
    drop_i = max(range(3), key=lambda i: moves[i])
    rise_i = min(range(3), key=lambda i: moves[i])
    fav_i = _keys.index(min(_keys, key=lambda k: had_final[k]))
    drop_sig = moves[drop_i] >= 1.0
    rise_sig = moves[rise_i] <= -1.0
    _m_ok = isinstance(model_idx, int) and 0 <= model_idx <= 2

    out.update({
        'fav_dir': had_dirs[fav_i],
        'drop_dir': had_dirs[drop_i] if drop_sig else None,
        'rise_dir': had_dirs[rise_i] if rise_sig else None,
        'drop_rel_pct': round(moves[drop_i], 1),
        'rise_rel_pct': round(moves[rise_i], 1),
        'model_move_rel_pct': round(moves[model_idx], 1) if _m_ok else 0.0,
        'draw_compressed': moves[1] >= 1.0,
        'draw_drop_pct': round(moves[1], 1),
    })

    # 市场概率一致性: 模型锚定前概率 vs 即时赔反演的市场隐含概率 (与资金动量信号独立计算)
    market_penalty = 0.0
    if (isinstance(model_idx, int) and 0 <= model_idx <= 2
            and isinstance(had_probs, (list, tuple)) and len(had_probs) == 3):
        try:
            # V4 统一口径 (2027-01-01): 改用公共 implied_probs_devig, 与星级
            # 顶档护栏/跨市场信号同源 (数学等价: 比例归一化去水)。
            _imp = implied_probs_devig([had_final[k] for k in _keys])
            if _imp is not None:
                model_p = float(had_probs[model_idx])
                div_pp = abs(model_p - _imp[model_idx]) * 100.0
                out['market_div_pp'] = round(div_pp, 1)
                if div_pp > INTENT_MARKET_DIVERGENCE_PP:
                    market_penalty = INTENT_MARKET_PENALTY_STAR
        except (TypeError, ValueError, ZeroDivisionError):
            pass
    out['market_penalty'] = market_penalty

    if not (drop_sig or rise_sig):
        out['note'] = '三方向变动均<1%, 无有效资金信号'
        out['conf_delta'] = round(market_penalty, 2)
        if market_penalty < 0:
            _mk_note = (f"市场分歧{out['market_div_pp']}pp>"
                        f"{INTENT_MARKET_DIVERGENCE_PP:g}pp, 置信度{market_penalty:+.1f}★")
            out['note'] = (out['note'] + '；' + _mk_note) if out['note'] else _mk_note
        return out

    model_drop = _m_ok and moves[model_idx] >= 1.0
    model_rise = _m_ok and moves[model_idx] <= -1.0
    if model_rise and model_idx == rise_i:
        tier = 'fade'
    elif model_rise:
        tier = 'caution'
    elif drop_sig and model_idx == drop_i and model_idx == fav_i:
        tier = 'strong_confirm'
    elif drop_sig and model_idx == drop_i:
        tier = 'confirm'
    elif drop_sig and model_idx != drop_i and not model_drop:
        tier = 'caution'
    else:
        tier = 'neutral'

    labels = {'strong_confirm': '强确认', 'confirm': '确认', 'neutral': '中性',
              'caution': '警惕', 'fade': '弃赛'}
    deltas = {'strong_confirm': 0.0, 'confirm': 0.0, 'neutral': 0.0, 'caution': -0.5, 'fade': -0.5}
    tier_delta = deltas[tier]
    out['tier'] = tier
    out['tier_label'] = labels[tier]
    out['tier_delta'] = tier_delta
    out['conf_delta'] = round(tier_delta + market_penalty, 2)

    # Ultra 13.15 (2026-08-16): 三档注解数字用官方核对全量数据(score_verified=1, n=4534)重算
    # 旧数字来自污染期小干净子集; 旧confirm注解的"42.3%"实为降赔方向合并口径(含热门54.1%),
    # 错标为confirm档专属 — 全量口径下confirm方向仅24.5%, 同场热门49.2%, 信号实为反向警示
    if tier == 'strong_confirm':
        out['note'] = (f"资金强确认: 模型方向{had_dirs[model_idx]}为临场热门且获压赔"
                       f"{moves[model_idx]:+.1f}% (官方核对实证54.1%命中 vs 基准52.4%, n=2170)")
    elif tier == 'confirm':
        out['note'] = (f"资金确认(弱): 模型方向{had_dirs[model_idx]}获压赔{moves[model_idx]:+.1f}%但非热门"
                       f" — 官方核对实证该方向仅24.5%命中, 同场热门49.2% (n=1708), 模型站冷门需自有依据")
    elif tier == 'fade':
        out['note'] = (f"资金相背: 模型方向{had_dirs[model_idx]}为最大升赔方向"
                       f"({moves[model_idx]:+.1f}%, 资金撤离), 官方核对实证仅30.4%命中(n=3927), 建议弃赛或极小注")
    elif tier == 'caution':
        if model_rise:
            out['note'] = (f"资金警惕: 模型方向{had_dirs[model_idx]}遭抬赔{moves[model_idx]:+.1f}%, "
                           f"未获资金确认")
        else:
            out['note'] = (f"资金警惕: 资金压在{had_dirs[drop_i]}({moves[drop_i]:+.1f}%), "
                           f"模型方向{had_dirs[model_idx]}未获确认")
    # Ultra 13.14: 撤销"平赔遭压→平局率35.8%>基准32.5%"注解 (13.12引入)
    # 依据的3233场数据集被污染(bulk源平局率33.1%), 干净子集(n=560)实测方向反转:
    # 平赔压缩→买平EV -25.0%(-2.5σ)。draw_compressed字段保留(事实观测), 不再附带方向性结论。
    if market_penalty < 0:
        _mk_note = (f"市场分歧{out['market_div_pp']}pp>"
                    f"{INTENT_MARKET_DIVERGENCE_PP:g}pp, 置信度{market_penalty:+.1f}★")
        out['note'] = (out['note'] + '；' + _mk_note) if out['note'] else _mk_note
    return out

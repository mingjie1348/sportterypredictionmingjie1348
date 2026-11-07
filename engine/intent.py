"""engine.intent — 庄家意图分析纯函数（无 IO、无运行时状态）

从 v215_e2e.py 迁入，行为完全一致。
"""


def analyze_bookmaker_intent(had_final, had_init, model_idx, had_dirs=('胜', '平', '负')):
    """Ultra 13.12 (2026-08-16): 庄家意图五档标签 — 初赔→即时赔资金动量 × 模型方向

    实证基础 (historical_odds.db 体彩HAD 3233场全量检验, 2026-08-16):
      降赔方向命中38.5% vs 升赔方向28.2% → 相对性成立(压赔方向优于抬赔方向)
      但绝对性不成立: 降幅≥2%命中36.9%, ≥6%仅34.0%, ≥12%仅26.8%
        (大幅降赔多发生在长赔冷门侧, favourite-longshot bias, 压得越狠越不能重仓)
      最优形态: 临场热门+自身被压 = 48.6%命中 (热门获资金确认)
      最差形态: 热门遭抬赔 = 44.2% (掉4.4pp); 模型方向=升赔方向 = 28.2% (资金黑洞)
      平赔被压 → 平局率35.8% vs 平赔被抬30.3% (基准32.5%)

    五档 (与置信度联动 ±0.5★):
      strong_confirm 强确认: 模型方向=临场热门=降赔方向 → +0.5★
      confirm       确认:    模型方向=降赔方向(非热门)   → 维持
      neutral       中性:    三方向变动均<1%             → 维持
      caution       警惕:    模型方向遭抬赔 或 资金压在别处 → -0.5★
      fade          弃赛:    模型方向=最大升赔方向(资金撤离) → -0.5★ + 红标
    返回: dict(tier, tier_label, conf_delta, 各方向/幅度/平局信号/note), 数据不足时tier=neutral
    """
    _keys = ('h', 'd', 'a')

    def _valid(d):
        return bool(d) and all(isinstance(d.get(k), (int, float)) and d.get(k, 0) > 1.01 for k in _keys)

    out = {
        'tier': 'neutral', 'tier_label': '中性', 'conf_delta': 0,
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

    if not (drop_sig or rise_sig):
        out['note'] = '三方向变动均<1%, 无有效资金信号'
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
    deltas = {'strong_confirm': 0.5, 'confirm': 0.0, 'neutral': 0.0, 'caution': -0.5, 'fade': -0.5}
    out['tier'] = tier
    out['tier_label'] = labels[tier]
    out['conf_delta'] = deltas[tier]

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
    return out

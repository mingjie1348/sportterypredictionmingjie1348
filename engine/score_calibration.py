"""engine.score_calibration — 比分概率校准 (0-0低估修正 + M1派生字段同步)

从 v215_e2e.py `predict_match` 迁入，行为完全一致。
当模型0-0概率低于市场隐含50%时，上调低进球区间概率，并同步更新
WDL/top3/over_*/main_dir/high_dir/top3_filtered/high_top3 等全部派生字段。
"""
from engine.scenario import detect_zero_zero_mispricing

# 低进球比分集合 (0-0校准上调区间)
_LOW_SCORES = ['0-0', '0-1', '1-0', '1-1']


def _total_goals(s_key):
    """比分key的总进球数, 如 '2-1' -> 3"""
    return int(s_key.split('-')[0]) + int(s_key.split('-')[1])


def _over_prob_for(sorted_probs, gl):
    """计算大于给定盘口的概率 (支持 0/0.25/0.5/0.75 盘口)

    sorted_probs: [(score_key, prob), ...] 已按概率降序排列
    """
    int_part = int(gl)
    frac = round(gl - int_part, 2)
    if frac in (0.5, 0.0):
        return sum(p for s, p in sorted_probs if _total_goals(s) >= int_part + 1)
    elif frac == 0.25:
        return (sum(p for s, p in sorted_probs if _total_goals(s) >= int_part + 1)
                + sum(p for s, p in sorted_probs if _total_goals(s) == int_part) * 0.5)
    elif frac == 0.75:
        return (sum(p for s, p in sorted_probs if _total_goals(s) >= int_part + 2)
                + sum(p for s, p in sorted_probs if _total_goals(s) == int_part + 1) * 0.5)
    return sum(p for s, p in sorted_probs if _total_goals(s) >= int_part + 1)


def apply_zero_zero_calibration(scores, sp, market_goal_line, *,
                                detect_fn=detect_zero_zero_mispricing):
    """0-0低估修正 + M1派生字段同步更新。

    直接修改 scores dict (in-place), 返回 (notes, flags)。
    """
    notes = []
    flags = {}

    _sb = sp.get('sporttery_bonus') or {}
    _sporttery_crs = _sb.get('crs', {}) if isinstance(_sb, dict) else {}
    _scores_probs = scores.get('all_probs', {})

    _00_mispriced, _00_adj, _model_00, _market_00 = detect_fn(_scores_probs, _sporttery_crs)
    if not _00_mispriced:
        return notes, flags

    # 上调0-0和1-0/0-1等低进球比分概率
    for s_key in _LOW_SCORES:
        if s_key in _scores_probs and _scores_probs[s_key] > 0:
            _scores_probs[s_key] *= (1.0 + _00_adj)
    # 重新归一化
    _total_p = sum(_scores_probs.values())
    if _total_p > 0:
        for k in _scores_probs:
            _scores_probs[k] /= _total_p
        scores['all_probs'] = _scores_probs
        # 更新WDL概率 (round 替代 int, 保持与 compute_scores 一致)
        w_new = sum(p for s, p in _scores_probs.items() if int(s[0]) > int(s[2]))
        d_new = sum(p for s, p in _scores_probs.items() if int(s[0]) == int(s[2]))
        l_new = sum(p for s, p in _scores_probs.items() if int(s[0]) < int(s[2]))
        scores['poisson_wdl'] = [round(w_new * 100, 1), round(d_new * 100, 1), round(l_new * 100, 1)]
        # 更新top3比分
        _sorted = sorted(_scores_probs.items(), key=lambda x: x[1], reverse=True)
        scores['top3'] = ' '.join(f'{s}:{p*100:.1f}' for s, p in _sorted[:3])
        # M1修复: 同步更新全部派生字段
        scores['top5_raw'] = [[s, round(p * 100, 1)] for s, p in _sorted[:5]]
        scores['top3_filtered'] = [[s, round(p * 100, 1)] for s, p in _sorted[:3]]
        scores['high_top3'] = [[s, round(p * 100, 1)] for s, p in _sorted[:3]]
        _gl_main = scores.get('market_gl', market_goal_line)
        if _gl_main is not None:
            scores['over_main'] = round(_over_prob_for(_sorted, _gl_main) * 100, 1)
            scores['over_low'] = round(_over_prob_for(_sorted, round(_gl_main - 0.5, 2)) * 100, 1)
            scores['over_ml'] = round(_over_prob_for(_sorted, round(_gl_main - 0.25, 2)) * 100, 1)
            scores['over_mh'] = round(_over_prob_for(_sorted, round(_gl_main + 0.25, 2)) * 100, 1)
            scores['over_high'] = round(_over_prob_for(_sorted, round(_gl_main + 0.5, 2)) * 100, 1)
            # Ultra 12.4: 比分预测 model-first, 盘口方向仅作大小球参考
            scores['main_dir'] = '大' if _over_prob_for(_sorted, _gl_main) > 0.5 else '小'
            scores['high_dir'] = '大' if _over_prob_for(_sorted, round(_gl_main + 0.5, 2)) > 0.5 else '小'

    notes.append(f"0-0低估修正(模型{_model_00:.1%}→市场{_market_00:.1%}), 低进球区间+{_00_adj:.0%}")
    flags['zero_zero_fix'] = True
    return notes, flags

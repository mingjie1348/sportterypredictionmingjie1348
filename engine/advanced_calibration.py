"""engine.advanced_calibration — 六大高级标定（半全场/休息/球队偏差/跨市场/状态/H2H）

从 v215_e2e.py 迁入，行为完全一致。
所有运行时依赖（标定参数、休息天数查询、联赛参数、近况评分、H2H 查询）通过参数注入。
"""
from __future__ import annotations

from .odds import odds_bin as _default_odds_bin


def apply_advanced_calibration(probs, sp, had, hhad,
                               adv_calib=None,
                               rest_days_fn=None,
                               league_param_fn=None,
                               form_score_fn=None,
                               h2h_fn=None,
                               model_calib=None,
                               odds_bin_fn=None):
    """应用6大高级标定 (在ensemble fusion之后调用)

    对融合概率做有界修正, 每个子模块独立修正, 总修正量有界。
    返回: (calibrated_probs, notes_list)

    Args:
        adv_calib: 高级标定参数 dict (6大模块), None 时直接返回原概率
        rest_days_fn: (home, away, date) -> (home_rest, away_rest), None 时跳过
        league_param_fn: (league, key, default) -> value, None 时跳过
        form_score_fn: (team, date, n) -> score|None, None 时跳过
        h2h_fn: (home, away) -> dict|None, None 时跳过
        model_calib: 模型校准偏差 dict, None 时跳过
        odds_bin_fn: 赔率分箱函数, 默认 engine.odds.odds_bin
    """
    if not adv_calib:
        return probs, []
    if odds_bin_fn is None:
        odds_bin_fn = _default_odds_bin

    league = sp.get('league', '')
    home_team = sp.get('home', '')
    away_team = sp.get('away', '')
    match_date = sp.get('date', '') or sp.get('matchDate', '')

    pw, pd, pl = probs
    notes = []

    # --- 1. 半场→全场转移: 平局粘性修正 ---
    ht_ft = adv_calib.get('ht_ft_transition', {}).get(league)
    if ht_ft:
        ht_d = ht_ft.get('D', {})
        if ht_d.get('sample', 0) >= 10:
            # HT=D → FT=D 的概率反映联赛"平局粘性"
            draw_stickiness = ht_d.get('D', 0.35)
            # 与全局均值比较, 15%权重修正
            draw_adj = (draw_stickiness - 0.35) * 0.15
            draw_adj = max(-0.04, min(0.04, draw_adj))
            if abs(draw_adj) > 0.008:
                pd += draw_adj
                pw -= draw_adj * 0.5
                pl -= draw_adj * 0.5
                notes.append(f'半全场转移: 平局粘性{draw_stickiness:.0%}→平{"↑" if draw_adj>0 else "↓"}{abs(draw_adj)*100:.1f}pp')

    # --- 2. 休息天数效应 ---
    if rest_days_fn is not None:
        home_rest, away_rest = rest_days_fn(home_team, away_team, match_date)
        if home_rest is not None and away_rest is not None:
            rest_diff_data = adv_calib.get('rest_days', {}).get('rest_diff', {}).get(league)
            if rest_diff_data:
                diff = home_rest - away_rest
                bucket = 'home_less' if diff <= -3 else ('home_more' if diff >= 3 else 'equal')
                bd = rest_diff_data.get(bucket)
                if bd and bd.get('sample', 0) >= 10:
                    lg_h_rate = league_param_fn(league, 'h_rate', 0.45) if league_param_fn else 0.45
                    h_adj = (bd['h_rate'] - lg_h_rate) * 0.20
                    h_adj = max(-0.05, min(0.05, h_adj))
                    if abs(h_adj) > 0.01:
                        pw += h_adj
                        pl -= h_adj * 0.7
                        pd -= h_adj * 0.3
                        notes.append(f'休息天数: 主{home_rest}d/客{away_rest}d→主{"↑" if h_adj>0 else "↓"}{abs(h_adj)*100:.1f}pp')

    # --- 3. 球队×赔率区间偏差 ---
    team_bias = adv_calib.get('team_odds_bias', {})
    if had and 'h' in had:
        home_odds = had.get('h', 0)
        away_odds = had.get('a', 0)

        # 主队偏差
        if home_odds > 1:
            h_label = odds_bin_fn(home_odds)
            h_bias_info = team_bias.get('home', {}).get(home_team, {}).get(h_label) if h_label else None
            if h_bias_info and h_bias_info.get('sample', 0) >= 5:
                bias = h_bias_info['bias']
                # 修复: 原 +0.30/-0.70/-0.30 概率质量不守恒(净-0.70b), 改为守恒
                pw += bias
                pl -= bias * 0.70
                pd -= bias * 0.30
                if abs(bias) > 0.05:
                    notes.append(f'球队偏差: {home_team}(主){h_label} {bias:+.0%}')

        # 客队偏差
        if away_odds > 1:
            a_label = odds_bin_fn(away_odds)
            a_bias_info = team_bias.get('away', {}).get(away_team, {}).get(a_label) if a_label else None
            if a_bias_info and a_bias_info.get('sample', 0) >= 5:
                bias = a_bias_info['bias']
                pl += bias
                pw -= bias * 0.70
                pd -= bias * 0.30
                if abs(bias) > 0.05:
                    notes.append(f'球队偏差: {away_team}(客){a_label} {bias:+.0%}')

    # --- 4. 跨市场一致性信号 ---
    cross_market_cal = adv_calib.get('cross_market', {})
    if had and 'h' in had and hhad and 'goalLine' in (hhad or {}):
        goal_line = hhad.get('goalLine', 0)
        home_odds = had.get('h', 0)
        if home_odds > 1 and goal_line:
            try:
                gl_val = int(goal_line)
                raw = [1/o if o and o > 0 else 0.0 for o in (had['h'], had['d'], had['a'])]
                s = sum(raw)
                implied_h = raw[0] / s
                home_fav_had = implied_h > 0.45
                home_fav_gl = gl_val < 0

                if home_fav_had != home_fav_gl:
                    disagree = cross_market_cal.get('disagree', {}).get(league)
                    agree = cross_market_cal.get('agree', {}).get(league)
                    if disagree and agree and disagree.get('sample', 0) >= 10:
                        h_shift = disagree['h_rate'] - agree['h_rate']
                        a_shift = disagree['a_rate'] - agree['a_rate']
                        pw += h_shift * 0.40
                        pl += a_shift * 0.40
                        pd -= (h_shift + a_shift) * 0.40
                        if abs(h_shift) > 0.03:
                            notes.append(f'跨市场矛盾: HAD与盘口不一致→主{h_shift*100:+.0f}pp')
            except (ValueError, TypeError, KeyError, ZeroDivisionError):
                pass

    # --- 5. 近期状态序列 ---
    if form_score_fn is not None:
        home_form = form_score_fn(home_team, match_date, n=5)
        away_form = form_score_fn(away_team, match_date, n=5)
        if home_form is not None and away_form is not None:
            form_diff = home_form - away_form
            form_data = adv_calib.get('form_effect', {}).get('form_diff', {}).get(league)
            if form_data:
                bucket = 'home_worse' if form_diff <= -1 else ('home_better' if form_diff >= 1 else 'similar')
                bd = form_data.get(bucket)
                similar = form_data.get('similar')
                if bd and similar and bd.get('sample', 0) >= 10:
                    h_shift = bd['h_rate'] - similar['h_rate']
                    pw += h_shift * 0.25
                    pl -= h_shift * 0.65
                    pd -= h_shift * 0.35
                    if abs(h_shift) > 0.05:
                        notes.append(f'状态差异: 主{home_form:.1f}/客{away_form:.1f}→主{h_shift*100:+.0f}pp')

    # --- 6. H2H历史交锋 ---
    h2h = None
    if h2h_fn is not None:
        h2h = h2h_fn(home_team, away_team)
        if h2h and h2h['total'] >= 2:
            total = h2h['total']
            h_rate = h2h['home_wins'] / total
            d_rate = h2h['draws'] / total
            a_rate = h2h['away_wins'] / total
            # H2H先验权重: 2场=6%, 5场=15%, 上限15%
            prior_w = min(0.15, total * 0.03)
            pw = pw * (1 - prior_w) + h_rate * prior_w
            pd = pd * (1 - prior_w) + d_rate * prior_w
            pl = pl * (1 - prior_w) + a_rate * prior_w
            if total >= 3:
                notes.append(f'H2H: {h2h["home_wins"]}-{h2h["draws"]}-{h2h["away_wins"]}(n={total})')

    # --- 6b. H2H 时间衰减 (Ultra 6.12: qiumiwu 增强) ---
    qe = sp.get('qiumiwu_enhancements')
    if qe:
        h2h_decayed = qe.get('h2h_decayed', {})
        if h2h_decayed.get('raw_total', 0) >= 2:
            # 使用时间衰减后的加权胜率作为贝叶斯先验
            # 与旧版 H2H 先验合并: 旧版占 60%, 时间衰减版占 40%
            decayed_total = h2h_decayed['weighted_total']
            if decayed_total > 0:
                d_h_rate = h2h_decayed['home_win_rate']
                d_d_rate = h2h_decayed['weighted_draws'] / decayed_total
                d_a_rate = h2h_decayed['weighted_away_wins'] / decayed_total
                # 衰减版先验权重: 与旧版相同公式, 但用时间衰减数据
                decayed_prior_w = min(0.15, decayed_total * 0.03)
                # 合并: 旧版先验(60%) + 时间衰减先验(40%)
                # 注意: 旧版 H2H 已经应用了一次先验, 这里做增量调整
                _h2h_old = h2h
                if _h2h_old and _h2h_old['total'] >= 2:
                    # 已有旧版 H2H 先验, 时间衰减版做增量微调
                    blend = 0.4  # 时间衰减版权重
                    pw = pw * (1 - decayed_prior_w * blend) + d_h_rate * decayed_prior_w * blend
                    pd = pd * (1 - decayed_prior_w * blend) + d_d_rate * decayed_prior_w * blend
                    pl = pl * (1 - decayed_prior_w * blend) + d_a_rate * decayed_prior_w * blend
                notes.append(
                    f'H2H(衰减): {h2h_decayed["weighted_home_wins"]:.1f}W-'
                    f'{h2h_decayed["weighted_draws"]:.1f}D-'
                    f'{h2h_decayed["weighted_away_wins"]:.1f}L'
                    f'(原始{h2h_decayed["raw_total"]}场, 主胜率{d_h_rate:.0%})'
                )

    # --- 7. 模型校准偏差修正 (Ultra 10.3) ---
    # 基于3290场历史数据的闭环验证:
    #   模型在所有置信度区间系统性高估概率 (偏差-4.5~-6.8pp)
    #   修正方式: 按置信度区间将预测概率向实际校准概率调整
    if model_calib:
        mc = model_calib.get('probability_correction', {})
        if mc:
            conf = max(pw, pd, pl)
            # 确定置信度区间
            bins = [(0.0, 0.25, '0-25%'), (0.25, 0.35, '25-35%'), (0.35, 0.45, '35-45%'),
                    (0.45, 0.55, '45-55%'), (0.55, 0.65, '55-65%'), (0.65, 0.75, '65-75%'),
                    (0.75, 0.85, '75-85%'), (0.85, 1.0, '85-100%')]
            bin_label = None
            for lo, hi, lbl in bins:
                if lo <= conf < hi:
                    bin_label = lbl
                    break
            if bin_label and bin_label in mc:
                entry = mc[bin_label]
                bias_pp = entry.get('bias_pp', 0)
                # Ultra 13.4: 门槛 50→8 (旧文件无n字段导致修正从未生效=死代码;
                # 漂移重标定基于150场验证数据, 8场以上区间的偏差已可信)
                if abs(bias_pp) > 2 and entry.get('n', 0) >= 8:
                    correction = bias_pp / 100.0 * 0.5
                    # 将最高概率向实际校准方向调整
                    if conf == pw:
                        pw += correction
                        pl -= correction * 0.6
                        pd -= correction * 0.4
                    elif conf == pd:
                        pd += correction
                        pw -= correction * 0.5
                        pl -= correction * 0.5
                    else:
                        pl += correction
                        pw -= correction * 0.6
                        pd -= correction * 0.4
                    notes.append(f'模型校准: {bin_label}偏差{bias_pp:+.1f}pp→{correction*100:+.1f}pp修正')

    # 归一化 + 边界保护
    s = pw + pd + pl
    if s > 0:
        pw, pd, pl = pw / s, pd / s, pl / s
    pw = max(0.05, min(0.90, pw))
    pd = max(0.05, min(0.60, pd))
    pl = max(0.05, min(0.90, pl))
    s = pw + pd + pl
    if s > 0:
        pw, pd, pl = pw / s, pd / s, pl / s

    return [pw, pd, pl], notes

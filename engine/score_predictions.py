"""engine.score_predictions — 比分/半全场/总进球预测构建

从 v215_e2e.py `predict_match` 迁入，行为完全一致。
包含: compute_half_full、compute_total_goals 调用，以及 goals 字段
(预期进球/近况/xG/关键洞察) 的装配。
"""
from engine.markets import compute_half_full, compute_total_goals
from engine.xg import classify_xg_source, xg_source_label


def build_score_predictions(ctx, *, half_full_fn=compute_half_full,
                            total_goals_fn=compute_total_goals,
                            mu=None, upgrades=None,
                            pools_calib=None,
                            league_patterns_calib=None, state=None):
    """构建半全场、总进球、进球预期分析。

    ctx 必须包含:
      lam_h, lam_a, p1_w, p1_d, p1_l, sp,
      _xg_data, _xg_home, _xg_away, home_stats, away_stats, market_goal_line

    返回 dict: half_full, total_goals_pred, goals
    """
    lam_h = ctx['lam_h']; lam_a = ctx['lam_a']
    p1_w = ctx['p1_w']; p1_d = ctx['p1_d']; p1_l = ctx['p1_l']
    sp = ctx['sp']
    _xg_data = ctx['_xg_data']; _xg_home = ctx['_xg_home']; _xg_away = ctx['_xg_away']
    home_stats = ctx['home_stats']; away_stats = ctx['away_stats']
    market_goal_line = ctx['market_goal_line']
    # 五玩法专有数据 (engine.market_data 构造; 缺失项为 None)
    _mf = ctx.get('market_features') or {}

    # ===== 半全场胜平负 (体彩第五种玩法) =====
    # HAFU 专有输入: 球队半场比例 + 联赛 HT→FT 转移 + 竞彩九格市场
    _hafu = _mf.get('hafu') or {}
    _hafu_team = _hafu.get('team') or {}
    half_full = half_full_fn(lam_h, lam_a, fused_wdl=[p1_w, p1_d, p1_l],
                             league=sp.get('league', ''),
                             hafu_market=_hafu.get('market'),
                             ht_ratio_home=_hafu_team.get('home_ratio'),
                             ht_ratio_away=_hafu_team.get('away_ratio'),
                             ht_transition=_hafu.get('transition'))

    # ===== 总进球数 (体彩第三种玩法) =====
    _ttg = _mf.get('ttg') or {}
    _ttg_odds = sp.get('sporttery_bonus', {}).get('ttg') if sp.get('sporttery_bonus') else None
    _xg_quality = _xg_data['cv_quality_avg'] if _xg_data else None
    total_goals_pred = total_goals_fn(lam_h, lam_a, ttg_odds=_ttg_odds,
                                      league=sp.get('league', ''),
                                      xg_cv_quality=_xg_quality,
                                      mu=mu, upgrades=upgrades,
                                      pools_calib=pools_calib,
                                      league_patterns_calib=league_patterns_calib,
                                      ttg_market=_ttg.get('market'),
                                      ttg_team=_ttg.get('team'))

    # ===== 进球预期分析 (goals字段) =====
    _xg_source = classify_xg_source(
        _xg_home, _xg_away, force_proxy=bool(ctx.get('_xg_is_proxy')))
    _xg_home_label = xg_source_label(classify_xg_source(home=_xg_home))
    _xg_away_label = xg_source_label(classify_xg_source(home=_xg_away))
    total_expected = round(lam_h + lam_a, 1)
    # 盘口未知时不做大小方向判断 (方向依赖市场盘口线, 禁止用 2.5 占位)
    # V8 修复 (2027-01-01): λ合计恰好等于盘口线时原实现误判 '小';
    # 相等属平线, 方向不确定, 返回 None 不判 (与盘口未知同口径)。
    over_under = None
    if market_goal_line is not None:
        _lam_tot = lam_h + lam_a
        if _lam_tot > market_goal_line:
            over_under = '大'
        elif _lam_tot < market_goal_line:
            over_under = '小'
    _ou_note = f", 总{total_expected}球偏{over_under}" if over_under else f", 总{total_expected}球"
    if lam_h > lam_a * 1.3:
        if _xg_home:
            attack = f"主队进攻占优({_xg_home_label} {_xg_home['avg_xg_for']:.1f})"
        elif home_stats:
            attack = f"主队进攻占优(场均{home_stats.get('avg_gf',0):.1f}球)"
        else:
            attack = "主队预期占优"
        key_insight = f"{attack}, 预期主{round(lam_h,1)}:客{round(lam_a,1)}{_ou_note}"
    elif lam_a > lam_h * 1.3:
        if _xg_away:
            attack = f"客队进攻占优({_xg_away_label} {_xg_away['avg_xg_for']:.1f})"
        elif away_stats:
            attack = f"客队进攻占优(场均{away_stats.get('avg_gf',0):.1f}球)"
        else:
            attack = "客队预期占优"
        key_insight = f"{attack}, 预期主{round(lam_h,1)}:客{round(lam_a,1)}{_ou_note}"
    else:
        key_insight = f"双方预期进球接近(主{round(lam_h,1)}:客{round(lam_a,1)}){_ou_note}"
    # 真实 xG 才允许 using_xg=True; proxy/shots_proxy/缺失一律 False。
    _using_xg = bool(_xg_home and _xg_away and _xg_source == 'real')

    goals = {
        'home_expected': round(lam_h, 1),
        'away_expected': round(lam_a, 1),
        'home_recent': f"{home_stats.get('avg_gf',0):.1f}/{home_stats.get('avg_ga',0):.1f}" if home_stats else "N/A",
        'away_recent': f"{away_stats.get('avg_gf',0):.1f}/{away_stats.get('avg_ga',0):.1f}" if away_stats else "N/A",
        'total_expected': total_expected,
        # 总进球玩法 (0..7+ 八档) 为权威输出; over_under 仅保留盘口二元参考标注
        'total_goals_main': total_goals_pred.get('main'),
        'total_goals_top3': total_goals_pred.get('top3'),
        'over_under': over_under,
        # 口径显式化: 总进球方向 = 期望口径(λ合计 vs 盘口线), 与比分的概率口径不同
        'over_under_basis': 'expected_vs_line',
        'over_under_line': market_goal_line,
        'over_under_expected': total_expected,
        'key_insight': key_insight,
        'home_xg': f"{_xg_home['avg_xg_for']:.1f}/{_xg_home['avg_xg_against']:.1f}" if _xg_home else None,
        'away_xg': f"{_xg_away['avg_xg_for']:.1f}/{_xg_away['avg_xg_against']:.1f}" if _xg_away else None,
        'xg_overperformance': f"主{_xg_home['overperformance']:+.2f}/客{_xg_away['overperformance']:+.2f}" if _xg_home and _xg_away else None,
        'xg_cv_quality': _xg_data['cv_quality_avg'] if _xg_data else None,
        'xg_source': _xg_source,
        'using_xg': _using_xg,
    }

    # P1: 纯写入 — 总进球/半全场/进球预期三种玩法状态快照 (不参与任何计算)
    if state is not None:
        state.set_total_goals(total_goals_pred)
        state.set_half_full(half_full)
        state.set_goals(goals)

    return {'half_full': half_full, 'total_goals_pred': total_goals_pred, 'goals': goals}

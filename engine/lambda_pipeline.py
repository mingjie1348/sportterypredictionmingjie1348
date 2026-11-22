"""engine.lambda_pipeline — λ计算全流程编排

从 v215_e2e.py `predict_match` 迁入，行为完全一致。
编排: home_name/away_name提取 + load_team_context + compute_lambdas +
      apply_scenario_corrections + apply_ttg_bias_adjustment + compute_scores。
"""
from engine.lambda_model import load_team_context, compute_lambdas
from engine.lambda_adjust import apply_scenario_corrections, apply_ttg_bias_adjustment
from engine.markets import compute_scores
from engine.form import exponential_decay_form


def run_lambda_pipeline(ctx, *, team_context_fn=load_team_context,
                        lambdas_fn=compute_lambdas,
                        scenario_fn=apply_scenario_corrections,
                        ttg_fn=apply_ttg_bias_adjustment,
                        scores_fn=compute_scores,
                        conn_fn=None, team_variants_fn=None, xg_fn=None,
                        decay_form_fn=exponential_decay_form,
                        build_initial_summary_fn=None,
                        mu=None, upgrades=None, upg_params=None,
                        league_avg_gf_map=None, league_home_adv=None,
                        league_avg_goals_map=None, dc_lambda_blend=0.0,
                        goal_bias_fn=None, state=None):
    """λ计算全流程编排。

    ctx 必须包含:
      sp, home_form, away_form, home_form_cache, away_form_cache,
      p1_w, p1_l, had_min_idx, market_goal_line, handicap, shuju,
      init_ouzhi, init_yazhi, init_daxiao, v611_notes, v611_flags

    返回 dict: home_name, away_name, home_stats, away_stats,
               hist_elo_h, hist_elo_a, xg_home, xg_away, xg_data,
               home_form, away_form, home_form_cache, away_form_cache,
               lam_h, lam_a, ppda_stab_factor, scores
    (v611_notes/v611_flags 在原容器上就地 extend/update)
    """
    sp = ctx['sp']
    v611_notes = ctx['v611_notes']; v611_flags = ctx['v611_flags']

    # Step 6: λ值计算 (engine.lambda_model)
    home_name = sp.get('home', '')
    away_name = sp.get('away', '')
    _tc = team_context_fn(
        sp, home_form=ctx['home_form'], away_form=ctx['away_form'],
        home_form_cache=ctx['home_form_cache'], away_form_cache=ctx['away_form_cache'],
        conn_fn=conn_fn, team_variants_fn=team_variants_fn,
        xg_fn=xg_fn, decay_form_fn=decay_form_fn,
        mu=mu, upgrades=upgrades)
    home_stats = _tc['home_stats']
    away_stats = _tc['away_stats']
    hist_elo_h = _tc['hist_elo_h']
    hist_elo_a = _tc['hist_elo_a']
    xg_home = _tc['xg_home']
    xg_away = _tc['xg_away']
    xg_data = _tc['xg_data']
    home_form = _tc['home_form']
    away_form = _tc['away_form']
    home_form_cache = _tc['home_form_cache']
    away_form_cache = _tc['away_form_cache']

    lam_h, lam_a, ppda_stab_factor, _lam_notes, _lam_flags = lambdas_fn(
        sp, home_stats=home_stats, away_stats=away_stats,
        xg_home=xg_home, xg_away=xg_away,
        home_form_cache=home_form_cache, away_form_cache=away_form_cache,
        p1_w=ctx['p1_w'], p1_l=ctx['p1_l'], had_min_idx=ctx['had_min_idx'],
        market_goal_line=ctx['market_goal_line'],
        league_avg_gf_map=league_avg_gf_map,
        league_home_adv=league_home_adv,
        league_avg_goals_map=league_avg_goals_map)
    v611_notes.extend(_lam_notes)
    v611_flags.update(_lam_flags)

    # ===== Ultra 6.11: 五大场景修正 (engine.lambda_adjust) =====
    _dc_ok = bool(mu and upgrades.get('dc_lambda') and upg_params.get('dc_model'))
    _adj = scenario_fn(
        lam_h, lam_a, home_form=home_form, away_form=away_form,
        shuju=ctx['shuju'], away_stats=away_stats, sp=sp,
        init_ouzhi=ctx['init_ouzhi'], init_yazhi=ctx['init_yazhi'],
        init_daxiao=ctx['init_daxiao'],
        mu=mu, upgrades=upgrades,
        build_initial_summary_fn=build_initial_summary_fn,
        dc_lambda_fn=(lambda: mu.dc_lambda(upg_params['dc_model'], home_name, away_name))
        if _dc_ok else None,
        dc_blend=dc_lambda_blend)
    lam_h, lam_a = _adj['lam_h'], _adj['lam_a']
    v611_notes.extend(_adj['notes'])
    v611_flags.update(_adj['flags'])

    # ===== Ultra 13.7: 总进球系统性低估回归修正 (engine.lambda_adjust) =====
    _lam_pre_ttg = (lam_h, lam_a)
    _ttg = ttg_fn(lam_h, lam_a)
    lam_h, lam_a = _ttg['lam_h'], _ttg['lam_a']
    _lam_post_ttg = (lam_h, lam_a)
    v611_notes.extend(_ttg['notes'])
    v611_flags.update(_ttg['flags'])

    # P-D: 总进球期望偏差在线修正 (query_goal_bias, 样本<30返回0=零变化)
    # 模型系统性高估/低估总进球时按当前比例缩放 lam, 修正后再算 scores 保持一致
    if goal_bias_fn is not None:
        try:
            _gb = goal_bias_fn()
        except Exception:
            _gb = 0.0
        if _gb and abs(_gb) > 1e-9:
            _lam_total_pre = lam_h + lam_a
            if _lam_total_pre > 0.1:
                _lam_total_new = max(0.5, _lam_total_pre + _gb)
                _scale = _lam_total_new / _lam_total_pre
                lam_h *= _scale
                lam_a *= _scale
                v611_notes.append(
                    f"P-D总进球偏差修正: λ总 {_lam_total_pre:.2f}→{_lam_total_new:.2f} "
                    f"(在线偏差{_gb:+.2f}球)")

    scores = scores_fn(lam_h, lam_a, goal_line=ctx['handicap'],
                       market_goal_line=ctx['market_goal_line'],
                       mu=mu, upgrades=upgrades)

    # P1: 纯写入 — λ 三态 + 盘口线 (不参与任何计算)
    if state is not None:
        try:
            state.set_lambda_stages(_lam_pre_ttg, _lam_post_ttg, (lam_h, lam_a),
                                    ctx.get('market_goal_line'))
        except Exception:
            pass

    return {
        'home_name': home_name, 'away_name': away_name,
        'home_stats': home_stats, 'away_stats': away_stats,
        'hist_elo_h': hist_elo_h, 'hist_elo_a': hist_elo_a,
        'xg_home': xg_home, 'xg_away': xg_away, 'xg_data': xg_data,
        'home_form': home_form, 'away_form': away_form,
        'home_form_cache': home_form_cache, 'away_form_cache': away_form_cache,
        'lam_h': lam_h, 'lam_a': lam_a,
        'ppda_stab_factor': ppda_stab_factor,
        'scores': scores,
    }

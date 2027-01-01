"""engine.predict — predict_match 核心编排 (predict_match 主体)

从 v215_e2e.py `predict_match` 迁入，行为完全一致。
九步 pipeline 串联: 数据提取 → 赔率解析 → λ计算 → 0-0校准 →
四源融合 → 比分预测 → HHAD融合 → 置信度 → 结果装配。

v215 特有回调/常量通过 runtime 字典注入，避免循环依赖。
"""
from engine.math import shin_method, power_method, pool_margin
from engine.stats import ensemble_fuse
from engine.calibration import calibrate_probabilities, post_fusion_hhad_draw_calibration
from engine.fusion import compute_fuse_weights
from engine.odds_change import apply_odds_change_analysis_calibration
from engine.cross_market import compute_cross_market_value, _hhad_display_label
from engine.form import exponential_decay_form
from engine.data_extract import extract_market_data
from engine.odds_pipeline import run_odds_pipeline
from engine.lambda_pipeline import run_lambda_pipeline
from engine.score_calibration import apply_zero_zero_calibration
from engine.fusion_pipeline import run_fusion_pipeline
from engine.score_predictions import build_score_predictions
from engine.hhad_pipeline import run_hhad_pipeline
from engine.confidence_calc import run_confidence_calc
from engine.result_builder import build_match_result
from engine.prob_state import ProbState
from engine.runtime_config import RuntimeConfig
from engine.market_data import build_market_features
from engine.markets import apply_crs_market
from engine.accuracy_improvements import diversify_score_top1


def predict_match(match_num, data, *, runtime):
    """七步预测 — 内部计算，仅输出结论。

    runtime 必须包含所有 v215 特有回调与常量:
      callbacks: _get_adv_db, team_name_variants, fetch_xg_rolling_stats,
                 _build_initial_summary, get_cup_leg_penalty, get_league_param,
                 _is_cup_league, _get_drift_multipliers, query_draw_bias,
                 query_historical_feedback
      constants: _MU, UPGRADES, _UPG_PARAMS, _CALIBRATION, _ODDS_MOVEMENT_CALIB,
                 LEAGUE_AVG_GF_MAP, LEAGUE_HOME_ADV, LEAGUE_AVG_GOALS_MAP,
                 DC_LAMBDA_BLEND, _ADV_CALIB, _ODDS_CHANGE_ANALYSIS_CALIB,
                 _MODEL_CALIB, _POOLS_CALIB,
                 _LEAGUE_PATTERNS_CALIB, RECOMMEND_MODE
    """
    sp = data
    runtime = RuntimeConfig.ensure(runtime)
    # P1: 统一概率状态对象 — 全流程只写不读, 不参与任何数值计算
    state = ProbState(match_num)
    # 盘口数据提取 + 市场盘口推断 (engine.data_extract)
    _md = extract_market_data(sp, get_adv_db_fn=runtime['_get_adv_db'])
    had = _md['had']; hhad = _md['hhad']; ouzhi = _md['ouzhi']; shuju = _md['shuju']
    init_ouzhi = _md['init_ouzhi']; init_yazhi = _md['init_yazhi']; init_daxiao = _md['init_daxiao']
    league = _md['league']
    market_goal_line = _md['market_goal_line']; market_gl_source = _md['market_gl_source']
    initial_goal_line = _md['initial_goal_line']
    v611_notes = _md['v611_notes']; v611_flags = _md['v611_flags']

    # Step 2-5b: 赔率解析 + P0初始概率推导 (engine.odds_pipeline)
    _op = run_odds_pipeline(
        {'had': had, 'hhad': hhad, 'shuju': shuju, 'ouzhi': ouzhi,
         'init_ouzhi': init_ouzhi, 'league': league, 'match_num': match_num,
         'v611_notes': v611_notes, 'v611_flags': v611_flags},
        mu=runtime['_MU'], upgrades=runtime['UPGRADES'],
        calibration=runtime['_CALIBRATION'],
        odds_movement_calib=runtime['_ODDS_MOVEMENT_CALIB'])
    p1_w = _op['p1_w']; p1_d = _op['p1_d']; p1_l = _op['p1_l']
    had_min_idx = _op['had_min_idx']; handicap = _op['handicap']; odds = _op['odds']
    ow = _op['ow']; od = _op['od']; ol = _op['ol']
    pw5 = _op['pw5']; pd5 = _op['pd5']; pl5 = _op['pl5']
    avg_odds = _op['avg_odds']; ouzhi_is_rr = _op['ouzhi_is_rr']
    ouzhi_change_str = _op['ouzhi_change_str']; _euro_anchor_src = _op['_euro_anchor_src']
    home_form = _op['home_form']; away_form = _op['away_form']
    home_form_cache = _op['home_form_cache']; away_form_cache = _op['away_form_cache']

    # ===== 五玩法专有数据基础 (HHAD/CRS/TTG/HAFU 各自取数; 缺失为 None) =====
    _mf = build_market_features(
        sp, league=league, match_date=sp.get('match_date', ''),
        home_team=sp.get('home', ''), away_team=sp.get('away', ''),
        hhad=hhad, adv_calib=runtime['_ADV_CALIB'],
        conn_fn=runtime['_get_adv_db'], variants_fn=runtime['team_name_variants'])
    _crs_market = _mf.get('crs')

    # Step 6-7: λ计算全流程编排 (engine.lambda_pipeline)
    _lp = run_lambda_pipeline(
        {'sp': sp, 'home_form': home_form, 'away_form': away_form,
         'home_form_cache': home_form_cache, 'away_form_cache': away_form_cache,
         'p1_w': p1_w, 'p1_l': p1_l, 'had_min_idx': had_min_idx,
         'market_goal_line': market_goal_line, 'handicap': handicap, 'shuju': shuju,
         'init_ouzhi': init_ouzhi, 'init_yazhi': init_yazhi, 'init_daxiao': init_daxiao,
         'v611_notes': v611_notes, 'v611_flags': v611_flags},
        conn_fn=runtime['_get_adv_db'], team_variants_fn=runtime['team_name_variants'],
        xg_fn=runtime['fetch_xg_rolling_stats'], decay_form_fn=exponential_decay_form,
        build_initial_summary_fn=runtime['_build_initial_summary'],
        mu=runtime['_MU'], upgrades=runtime['UPGRADES'], upg_params=runtime['_UPG_PARAMS'],
        league_avg_gf_map=runtime['LEAGUE_AVG_GF_MAP'],
        league_home_adv=runtime['LEAGUE_HOME_ADV'],
        league_avg_goals_map=runtime['LEAGUE_AVG_GOALS_MAP'],
        dc_lambda_blend=runtime['DC_LAMBDA_BLEND'],
        goal_bias_fn=runtime.get('query_goal_bias'),
        state=state)
    home_name = _lp['home_name']; away_name = _lp['away_name']
    home_stats = _lp['home_stats']; away_stats = _lp['away_stats']
    _hist_elo_h = _lp['hist_elo_h']; _hist_elo_a = _lp['hist_elo_a']
    _xg_home = _lp['xg_home']; _xg_away = _lp['xg_away']; _xg_data = _lp['xg_data']
    home_form = _lp['home_form']; away_form = _lp['away_form']
    home_form_cache = _lp['home_form_cache']; away_form_cache = _lp['away_form_cache']
    lam_h = _lp['lam_h']; lam_a = _lp['lam_a']
    _ppda_stab_factor = _lp['ppda_stab_factor']
    scores = _lp['scores']

    # --- 修正4: 0-0赔率校准 (engine.score_calibration) ---
    _zz_notes, _zz_flags = apply_zero_zero_calibration(scores, sp, market_goal_line)
    v611_notes.extend(_zz_notes)
    v611_flags.update(_zz_flags)

    # ===== Ultra 5.0: 四源概率融合 + 自适应校准 (engine.fusion_pipeline) =====
    lam_total = lam_h + lam_a
    _fp = run_fusion_pipeline(
        {
            'sp': sp, 'had': had, 'hhad': hhad,
            'ow': ow, 'od': od, 'ol': ol,
            'scores': scores, 'lam_h': lam_h, 'lam_a': lam_a,
            'p1_w': p1_w, 'p1_d': p1_d, 'p1_l': p1_l,
            'home_form_cache': home_form_cache, 'away_form_cache': away_form_cache,
            'home_stats': home_stats, 'away_stats': away_stats,
            '_hist_elo_h': _hist_elo_h, '_hist_elo_a': _hist_elo_a,
            'handicap': handicap, 'market_goal_line': market_goal_line,
            'match_num': match_num,
            '_xg_home': _xg_home, '_xg_away': _xg_away,
            '_ppda_stab_factor': _ppda_stab_factor,
            'home_name': home_name, 'away_name': away_name,
            'had_min_idx': had_min_idx,
            'league_home_adv_map': runtime['LEAGUE_HOME_ADV'],
            'league_avg_goals_map': runtime['LEAGUE_AVG_GOALS_MAP'],
        },
        mu=runtime['_MU'], upgrades=runtime['UPGRADES'], upg_params=runtime['_UPG_PARAMS'],
        adv_calib=runtime['_ADV_CALIB'], odds_change_calib=runtime['_ODDS_CHANGE_ANALYSIS_CALIB'],
        calibration=runtime['_CALIBRATION'], model_calib=runtime['_MODEL_CALIB'],
        get_adv_db_fn=runtime['_get_adv_db'], get_cup_leg_fn=runtime['get_cup_leg_penalty'],
        get_league_param_fn=runtime['get_league_param'], is_cup_league_fn=runtime['_is_cup_league'],
        drift_mult_fn=runtime['_get_drift_multipliers'], query_draw_bias_fn=runtime['query_draw_bias'],
        state=state)
    p1_w = _fp['p1_w']; p1_d = _fp['p1_d']; p1_l = _fp['p1_l']
    fused_probs = _fp['fused_probs']; had_dirs = _fp['had_dirs']; had_min_idx = _fp['had_min_idx']
    _elo_lam_h = _fp['_elo_lam_h']; _elo_lam_a = _fp['_elo_lam_a']
    model_agreement = _fp['model_agreement']
    js_agreement = _fp['js_agreement']; dq = _fp['dq']; _xg_is_proxy = _fp['_xg_is_proxy']
    scores = _fp['scores']; lam_h = _fp['lam_h']; lam_a = _fp['lam_a']
    lam_total = lam_h + lam_a  # P1-B: fusion λ 重分配后重算,
    # 与影子路径 lam_total=_sh_lam_h + _sh_lam_a 口径一致 (否则 hhad 校准拿到过期 lam_total)
    # CRS 专有: 竞彩比分盘只融合进 CRS 网格, 不回写 HAD/HHAD/TTG 的共享矩阵
    scores, _crs_used = apply_crs_market(scores, _crs_market)
    if _crs_used:
        print("  [CRS] 竞彩比分盘已融合 (仅 CRS 输出)")
    # 改进4: 比分 Top1 去集中 (仅改 CRS 展示网格 all_probs 与展示列表;
    # 不回写 HAD/HHAD/TTG/HAFU 共享矩阵与概率)
    scores, _score_div = diversify_score_top1(scores)
    lam_recalibrated = _fp['lam_recalibrated']; lam_calib_note = _fp['lam_calib_note']
    lam_h_orig = _fp['lam_h_orig']; lam_a_orig = _fp['lam_a_orig']
    cup_leg_penalty_info = _fp['cup_leg_penalty_info']
    _market_first = _fp['_market_first']; _adv_notes = _fp['_adv_notes']
    _league_for_cal = _fp['_league_for_cal']; _draw_odds_for_cal = _fp['_draw_odds_for_cal']
    league = _fp['league']
    v611_notes.extend(_fp['notes'])
    v611_flags.update(_fp['flags'])

    # ===== 半全场/总进球/进球预期 (engine.score_predictions) =====
    _sp = build_score_predictions(
        {'lam_h': lam_h, 'lam_a': lam_a, 'p1_w': p1_w, 'p1_d': p1_d, 'p1_l': p1_l,
         'sp': sp, '_xg_data': _xg_data, '_xg_home': _xg_home, '_xg_away': _xg_away,
         'home_stats': home_stats, 'away_stats': away_stats, 'market_goal_line': market_goal_line,
         'market_features': _mf},
        mu=runtime['_MU'], upgrades=runtime['UPGRADES'],
        pools_calib=runtime['_POOLS_CALIB'],
        league_patterns_calib=runtime['_LEAGUE_PATTERNS_CALIB'], state=state)
    half_full = _sp['half_full']; total_goals_pred = _sp['total_goals_pred']; goals = _sp['goals']

    # ===== 三条预测: HAD方向 + HHAD让球融合 (engine.hhad_pipeline) =====
    _hhad_ctx = {
        'had': had, 'hhad': hhad, 'handicap': handicap,
        'had_min_idx': had_min_idx, 'had_dirs': had_dirs, 'odds': odds,
        'p1_w': p1_w, 'p1_d': p1_d, 'p1_l': p1_l,
        'scores': scores, 'lam_h': lam_h, 'lam_a': lam_a, 'lam_total': lam_total,
        '_league_for_cal': _league_for_cal, '_draw_odds_for_cal': _draw_odds_for_cal,
        'dq': dq, '_hist_elo_h': _hist_elo_h, '_hist_elo_a': _hist_elo_a,
        '_elo_lam_h': _elo_lam_h, '_elo_lam_a': _elo_lam_a,   # P2: HHAD 第4源(Elo λ)
        '_xg_is_proxy': _xg_is_proxy, '_ppda_stab_factor': _ppda_stab_factor,
        '_xg_missing': not _xg_home or not _xg_away,  # P2: xG完全缺失真实性降权
        'sp': sp,
        'market_features': _mf,
    }
    _hhad = run_hhad_pipeline(
        _hhad_ctx,
        shin_fn=shin_method, power_fn=power_method,
        calibrate_fn=calibrate_probabilities,
        fuse_weights_fn=compute_fuse_weights,
        ensemble_fn=ensemble_fuse,
        post_hhad_draw_fn=post_fusion_hhad_draw_calibration,
        odds_change_fn=apply_odds_change_analysis_calibration,
        hhad_display_fn=_hhad_display_label,
        is_cup_league_fn=runtime['_is_cup_league'], drift_mult_fn=runtime['_get_drift_multipliers'],
        query_draw_bias_fn=runtime['query_draw_bias'],
        calibration=runtime['_CALIBRATION'],
        odds_change_calib=runtime['_ODDS_CHANGE_ANALYSIS_CALIB'], state=state)
    had_open = _hhad['had_open']; had_probs = _hhad['had_probs']
    had_dir = _hhad['had_dir']; odds = _hhad['odds']
    hhad_final_probs = _hhad['hhad_final_probs']
    hhad_final_idx = _hhad['hhad_final_idx']; hhad_dir = _hhad['hhad_dir']
    hhad_odds_val = _hhad['hhad_odds_val']; _oca_hhad_notes = _hhad['_oca_hhad_notes']
    # 让平覆盖 A/B: 旧纯 argmax 方向 (生产主推可能已被覆盖规则改写)
    hhad_argmax_dir = _hhad['hhad_argmax_dir']
    hhad_argmax_idx = _hhad['hhad_argmax_idx']
    hhad_draw_coverage = _hhad['hhad_draw_coverage']

    # ===== A/B 影子: λ 方向冲突重建网格时, 并行保留"沿用重建前网格/λ"的下游结果 =====
    #   仅在冲突重建实际发生时计算; 全部传 state=None, 不写 prob_state, 生产变量一律不动。
    _shadow = None
    if lam_recalibrated and _fp.get('shadow_scores') is not None:
        _sh_scores = _fp['shadow_scores']
        _sh_lam_h = _fp['shadow_lam_h']; _sh_lam_a = _fp['shadow_lam_a']
        # CRS: 旧网格 + 同一比分盘 (与生产同路径, 仅网格不同)
        _sh_crs_scores, _ = apply_crs_market(dict(_sh_scores), _crs_market)
        _sh_all = _sh_crs_scores.get('all_probs') or {}
        _sh_top20 = (dict(sorted(_sh_all.items(), key=lambda kv: kv[1], reverse=True)[:20])
                     if _sh_all else None)
        # TTG/HAFU: 旧 λ
        _sh_sp = build_score_predictions(
            {'lam_h': _sh_lam_h, 'lam_a': _sh_lam_a, 'p1_w': p1_w, 'p1_d': p1_d, 'p1_l': p1_l,
             'sp': sp, '_xg_data': _xg_data, '_xg_home': _xg_home, '_xg_away': _xg_away,
             'home_stats': home_stats, 'away_stats': away_stats, 'market_goal_line': market_goal_line,
             'market_features': _mf},
            mu=runtime['_MU'], upgrades=runtime['UPGRADES'],
            pools_calib=runtime['_POOLS_CALIB'],
            league_patterns_calib=runtime['_LEAGUE_PATTERNS_CALIB'], state=None)
        # HHAD: 旧网格 + 旧 λ (静默执行, 避免影子重复打印污染控制台输出)
        import contextlib as _ctxlib
        import io as _io
        with _ctxlib.redirect_stdout(_io.StringIO()):
            _sh_hhad = run_hhad_pipeline(
                dict(_hhad_ctx, scores=_sh_scores, lam_h=_sh_lam_h, lam_a=_sh_lam_a,
                     lam_total=_sh_lam_h + _sh_lam_a),
                shin_fn=shin_method, power_fn=power_method,
                calibrate_fn=calibrate_probabilities,
                fuse_weights_fn=compute_fuse_weights,
                ensemble_fn=ensemble_fuse,
                post_hhad_draw_fn=post_fusion_hhad_draw_calibration,
                odds_change_fn=apply_odds_change_analysis_calibration,
                hhad_display_fn=_hhad_display_label,
                is_cup_league_fn=runtime['_is_cup_league'],
                drift_mult_fn=runtime['_get_drift_multipliers'],
                query_draw_bias_fn=runtime['query_draw_bias'],
                calibration=runtime['_CALIBRATION'],
                odds_change_calib=runtime['_ODDS_CHANGE_ANALYSIS_CALIB'], state=None)
        _sh_tg = _sh_sp.get('total_goals_pred') or {}
        _sh_hf = _sh_sp.get('half_full') or {}
        _shadow = {
            'lam_h': round(_sh_lam_h, 2), 'lam_a': round(_sh_lam_a, 2),
            # 生产侧 λ (重建后), 与旧 λ 并列落库, 便于事后核对重分配幅度
            'lam_h_prod': round(lam_h, 2), 'lam_a_prod': round(lam_a, 2),
            'hhad_final_probs': _sh_hhad.get('hhad_final_probs'),
            'hhad_dir': _sh_hhad.get('hhad_dir'),
            'hhad_handicap': handicap,
            'total_goals': {'probs': _sh_tg.get('probs'), 'main': _sh_tg.get('main')},
            'half_full': {'probs': _sh_hf.get('probs'), 'main': _sh_hf.get('main')},
            'score_probs': _sh_top20,
            # 重建前完整比分矩阵 (全比分, 非 top20) 与 WDL 汇总: 供 A/B 事后回溯
            'grid': dict(_sh_scores.get('all_probs') or {}),
            'poisson_wdl': _sh_scores.get('poisson_wdl'),
            'hhad_wdl': _sh_scores.get('hhad_wdl'),
        }

    # ===== 置信度计算 + 庄家意图 (engine.confidence_calc) =====
    _cc = run_confidence_calc(
        {'had_probs': had_probs, 'fused_probs': fused_probs, 'hhad_final_probs': hhad_final_probs,
         'had_min_idx': had_min_idx, 'hhad_final_idx': hhad_final_idx,
         'dq': dq, '_xg_is_proxy': _xg_is_proxy, '_xg_data': _xg_data,
         '_xg_home': _xg_home, '_xg_away': _xg_away, 'scores': scores,
         'model_agreement': model_agreement, 'hhad': hhad,
         'had_dir': had_dir, 'hhad_dir': hhad_dir, 'odds': odds,
         'hhad_odds_val': hhad_odds_val, 'cup_leg_penalty_info': cup_leg_penalty_info,
         'sp': sp, 'had': had, 'had_open': had_open, 'had_dirs': had_dirs,
         'v611_notes': v611_notes, 'v611_flags': v611_flags},
        feedback_fn=runtime['query_historical_feedback'],
        mu=runtime['_MU'], upgrades=runtime['UPGRADES'], upg_params=runtime['_UPG_PARAMS'])
    had_conf = _cc['had_conf']; hhad_conf = _cc['hhad_conf']
    had_hit_rate = _cc['had_hit_rate']; hhad_hit_rate = _cc['hhad_hit_rate']
    consistency_note = _cc['consistency_note']; difficulty = _cc['difficulty']
    historical_feedback = _cc['historical_feedback']
    bookmaker_intent = _cc['bookmaker_intent']

    # ===== 诊断: 用"重建前网格"的 poisson_wdl 判 HAD 一致性, 星级是否会不同 =====
    #   只记录, 不改生产星级; 仅 λ 冲突重建时存在。
    _poisson_diag = None
    if lam_recalibrated and _fp.get('shadow_scores') is not None:
        _old_wdl = [v / 100 for v in _fp['shadow_scores']['poisson_wdl']]
        _old_idx = _old_wdl.index(max(_old_wdl))
        _prod_wdl = [v / 100 for v in scores['poisson_wdl']]
        _prod_idx = _prod_wdl.index(max(_prod_wdl))
        _pre_score = _cc.get('had_score_pre_poisson')
        _post_score = _cc.get('had_score_post_poisson')
        _prod_delta = _alt_delta = None
        if _pre_score is not None and _post_score is not None:
            _prod_delta = round(_post_score - _pre_score, 2)
            _alt_delta = (0.0 if _old_idx == had_min_idx
                          else round(max(1.0, _pre_score - 0.5) - _pre_score, 2))
        _poisson_diag = {
            'prod_poisson_idx': _prod_idx, 'pre_rebuild_poisson_idx': _old_idx,
            'had_min_idx': had_min_idx,
            'prod_consistent': bool(_prod_idx == had_min_idx),
            'pre_rebuild_consistent': bool(_old_idx == had_min_idx),
            'prod_star_delta': _prod_delta, 'pre_rebuild_star_delta': _alt_delta,
            'star_would_differ': (None if _prod_delta is None or _alt_delta is None
                                  else bool(_prod_delta != _alt_delta)),
        }

    # ===== 证据收集 + 分歧检测 + 最终dict装配 (engine.result_builder) =====
    _rb_ctx = {
        'match_num': match_num, 'sp': sp,
        'had': had, 'had_open': had_open, 'had_dir': had_dir, 'had_dirs': had_dirs,
        'had_min_idx': had_min_idx, 'had_probs': had_probs,
        'had_conf': had_conf, 'had_hit_rate': had_hit_rate,
        'hhad': hhad, 'hhad_dir': hhad_dir, 'handicap': handicap,
        'hhad_odds_val': hhad_odds_val, 'hhad_final_probs': hhad_final_probs,
        'hhad_final_idx': hhad_final_idx, 'hhad_conf': hhad_conf, 'hhad_hit_rate': hhad_hit_rate,
        # 让平覆盖 A/B: 旧 argmax 方向/下标与是否触发 (只供落库对照)
        'hhad_argmax_dir': hhad_argmax_dir, 'hhad_argmax_idx': hhad_argmax_idx,
        'hhad_draw_coverage': hhad_draw_coverage,
        'odds': odds, 'ouzhi': ouzhi, 'avg_odds': avg_odds, 'init_ouzhi': init_ouzhi,
        'init_yazhi': init_yazhi, 'init_daxiao': init_daxiao,
        'ouzhi_change_str': ouzhi_change_str, 'ouzhi_is_rr': ouzhi_is_rr,
        'pw5': pw5, 'pd5': pd5, 'pl5': pl5, 'ow': ow, 'od': od, 'ol': ol,
        '_euro_anchor_src': _euro_anchor_src,
        'home_form': home_form, 'away_form': away_form,
        'scores': scores, 'lam_h': lam_h, 'lam_a': lam_a,
        'lam_recalibrated': lam_recalibrated, 'lam_h_orig': lam_h_orig, 'lam_a_orig': lam_a_orig,
        'lam_calib_note': lam_calib_note,
        'p1_w': p1_w, 'p1_d': p1_d, 'p1_l': p1_l,
        'dq': dq, 'difficulty': difficulty, 'model_agreement': model_agreement, 'js_agreement': js_agreement,
        'goals': goals, 'half_full': half_full, 'total_goals_pred': total_goals_pred,
        'market_gl_source': market_gl_source, 'initial_goal_line': initial_goal_line,
        'consistency_note': consistency_note, '_adv_notes': _adv_notes,
        'v611_notes': v611_notes, '_oca_hhad_notes': _oca_hhad_notes, 'v611_flags': v611_flags,
        '_xg_data': _xg_data, '_xg_is_proxy': _xg_is_proxy,
        '_market_first': _market_first,
        'bookmaker_intent': bookmaker_intent, 'cup_leg_penalty_info': cup_leg_penalty_info,
        'historical_feedback': historical_feedback,
        'prob_state': state,
        # λ 冲突 A/B: 影子下游结果 (仅冲突触发时非 None) 与 Poisson 星级诊断
        'shadow': _shadow,
        'diagnostics': ({'poisson_wdl_star_check': _poisson_diag}
                        if _poisson_diag else None),
    }
    return build_match_result(
        _rb_ctx,
        cross_market_fn=compute_cross_market_value,
        pool_margin_fn=pool_margin, shin_fn=shin_method,
        build_initial_summary_fn=runtime['_build_initial_summary'],
        recommend_mode=runtime['RECOMMEND_MODE'],
        mu=runtime['_MU'], upgrades=runtime['UPGRADES'], upg_params=runtime['_UPG_PARAMS'])

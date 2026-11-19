"""engine.hhad_pipeline — HAD方向确定 + HHAD让球融合编排

从 v215_e2e.py `predict_match` 三条预测段迁入，行为完全一致。
包含: HAD方向确定、HHAD三源融合(Shin+Power+校准Poisson)、让球平局校准、
HAD/HHAD矛盾信号校准、让/受让标注。
"""
from engine.math import shin_method, power_method
from engine.stats import ensemble_fuse, poisson_hhad
from engine.calibration import calibrate_probabilities, post_fusion_hhad_draw_calibration
from engine.fusion import compute_fuse_weights
from engine.odds_change import apply_odds_change_analysis_calibration
from engine.cross_market import _hhad_display_label


def run_hhad_pipeline(ctx, *, shin_fn=shin_method, power_fn=power_method,
                      calibrate_fn=calibrate_probabilities,
                      fuse_weights_fn=compute_fuse_weights,
                      ensemble_fn=ensemble_fuse,
                      post_hhad_draw_fn=post_fusion_hhad_draw_calibration,
                      odds_change_fn=apply_odds_change_analysis_calibration,
                      hhad_display_fn=_hhad_display_label,
                      is_cup_league_fn=None, drift_mult_fn=None,
                      query_draw_bias_fn=None,
                      calibration=None,
                      odds_change_calib=None, state=None):
    """HAD方向确定 + HHAD让球融合 + 校准编排。

    ctx 必须包含:
      had, hhad, handicap, had_min_idx, had_dirs, p1_w, p1_d, p1_l,
      scores, lam_h, lam_a, lam_total, _league_for_cal, _draw_odds_for_cal,
      dq, _hist_elo_h, _hist_elo_a, _xg_is_proxy, _ppda_stab_factor, sp

    返回 dict: had_open, had_probs, had_dir, odds,
               hhad_dirs, hhad_final_probs, hhad_final_idx, hhad_dir, hhad_odds_val,
               _oca_hhad_notes
    """
    had = ctx['had']; hhad = ctx['hhad']; handicap = ctx['handicap']
    had_min_idx = ctx['had_min_idx']; had_dirs = ctx['had_dirs']
    p1_w = ctx['p1_w']; p1_d = ctx['p1_d']; p1_l = ctx['p1_l']
    scores = ctx['scores']; lam_h = ctx['lam_h']; lam_a = ctx['lam_a']
    lam_total = ctx['lam_total']
    _league_for_cal = ctx['_league_for_cal']; _draw_odds_for_cal = ctx['_draw_odds_for_cal']
    dq = ctx['dq']; _hist_elo_h = ctx['_hist_elo_h']; _hist_elo_a = ctx['_hist_elo_a']
    _xg_is_proxy = ctx['_xg_is_proxy']; _ppda_stab_factor = ctx['_ppda_stab_factor']
    sp = ctx['sp']

    # --- HAD预测 (Ultra 3.0: 基于融合概率) ---
    had_open = bool(had and had.get('h', 0) > 0)
    had_probs = [p1_w, p1_d, p1_l]
    if had_open:
        had_dir = had_dirs[had_min_idx]
        odds = round([had['h'], had['d'], had['a']][had_min_idx], 2)
        if odds is not None and odds <= 0:
            odds = None
    else:
        had_dir = '未开盘'
        odds = None

    # --- HHAD预测 (基于Poisson让球概率) ---
    hhad_dirs = ['让胜', '让平', '让负']
    hhad_w, hhad_d, hhad_l = [v / 100 for v in scores['hhad_wdl']]
    hhad_probs_poisson = [hhad_w, hhad_d, hhad_l]
    hhad_poisson_idx = hhad_probs_poisson.index(max(hhad_probs_poisson))

    # P1: 纯写入 — 让球矩阵原始概率快照 (不参与任何计算)
    if state is not None:
        state.set_hhad_matrix(hhad_probs_poisson)

    hhad_odds_list = None
    if hhad and 'h' in hhad:
        hhad_odds_list = [hhad['h'], hhad['d'], hhad['a']]
        hhad_shin = shin_fn(hhad_odds_list)
        hhad_power = power_fn(hhad_odds_list)
        _qdb = query_draw_bias_fn() if query_draw_bias_fn else None
        hhad_poisson_cal = calibrate_fn(
            hhad_probs_poisson, source='poisson', lam_total=lam_total, lam_h=lam_h, lam_a=lam_a,
            league=_league_for_cal, draw_odds=_draw_odds_for_cal,
            is_cup_league_fn=is_cup_league_fn, draw_bias=_qdb)
        _hhad_weights = fuse_weights_fn(
            dq['score'], market_probs=hhad_shin, power_probs=hhad_power,
            hist_elo=(_hist_elo_h is not None and _hist_elo_a is not None),
            xg_proxy=_xg_is_proxy, ppda_stab=_ppda_stab_factor,
            drift_mult=drift_mult_fn() if drift_mult_fn else None,
            xg_missing=ctx.get('_xg_missing', False))
        # P2: Elo 第4源 — 由 Elo λ 构建比分分布并按让球平移
        # (与 HAD 四源对齐; Elo λ 缺失时保持原三源, 零变化)
        _elo_lam_h = ctx.get('_elo_lam_h'); _elo_lam_a = ctx.get('_elo_lam_a')
        hhad_elo = None
        if _elo_lam_h and _elo_lam_a:
            hhad_elo = poisson_hhad(_elo_lam_h, _elo_lam_a, handicap)
        # HHAD 专有: 让球线历史基率 (同联赛 × 同盘口线; 样本不足时该源为 None)
        _prior = ((ctx.get('market_features') or {}).get('hhad') or {}).get('prior')
        _prior_probs = _prior.get('probs') if isinstance(_prior, dict) else None
        _prior_n = _prior.get('n', 0) if isinstance(_prior, dict) else 0
        if _prior_probs and _prior_n >= 60:
            w_prior = 0.05 + 0.10 * min(1.0, max(0.0, (_prior_n - 60) / 240.0))
            if hhad_elo:
                _srcs = [hhad_shin, hhad_power, hhad_poisson_cal, hhad_elo, _prior_probs]
                _wts = [w * (1.0 - w_prior) for w in _hhad_weights[:4]] + [w_prior]
            else:
                _srcs = [hhad_shin, hhad_power, hhad_poisson_cal, _prior_probs]
                _wts = [w * (1.0 - w_prior) for w in _hhad_weights[:3]] + [w_prior]
            print(f"  [HHAD] 让球线历史基率 n={_prior_n} scope={_prior.get('scope')} "
                  f"权重={w_prior:.3f}")
        elif hhad_elo:
            _srcs = [hhad_shin, hhad_power, hhad_poisson_cal, hhad_elo]
            _wts = _hhad_weights[:4]
        else:
            _srcs = [hhad_shin, hhad_power, hhad_poisson_cal]
            _wts = _hhad_weights[:3]
        hhad_final_probs, _hhad_agreement = ensemble_fn(_srcs, weights=_wts)
        hhad_final_idx = hhad_final_probs.index(max(hhad_final_probs))
        hhad_dir = hhad_dirs[hhad_final_idx]
        hhad_odds_val = round(hhad_odds_list[hhad_final_idx], 2)

        # E 方案 (b): HHAD 源快照 (纯写入)
        if state is not None:
            try:
                _snap = {'shin': hhad_shin, 'power': hhad_power,
                         'poisson': hhad_poisson_cal}
                if hhad_elo:
                    _snap['elo'] = hhad_elo
                if _prior_probs:
                    _snap['line_prior'] = _prior_probs
                state.set_hhad_matrix_sources(_snap)
            except Exception:
                pass
    else:
        hhad_dir = hhad_dirs[hhad_poisson_idx]
        # 记录层: 赔率缺失写 None, 不写 0 (0 会被下游误当成有效赔率)
        hhad_odds_val = None
        hhad_final_probs = hhad_probs_poisson
        hhad_final_idx = hhad_poisson_idx

    # Ultra 6.10: 融合后让球平局校准
    hhad_final_probs = post_hhad_draw_fn(
        hhad_final_probs, had, hhad, handicap, _league_for_cal,
        calibration=calibration)
    # P1: 纯写入 — 融合后让球平局校准态快照
    if state is not None:
        state.set_hhad_post_draw_calib(hhad_final_probs)

    # Ultra 10.6 → 11.0: HAD/HHAD矛盾信号 → HHAD可靠性调整
    _oca_hhad_notes = []
    if odds_change_calib and hhad and 'h' in hhad and had and 'h' in had:
        try:
            _sp_had_shin = shin_fn([had['h'], had['d'], had['a']])
            _sp_hhad_shin = shin_fn([hhad['h'], hhad['d'], hhad['a']])
            _had_init = sp.get('sporttery_bonus', {}).get('had_init')
            _hhad_init = sp.get('sporttery_bonus', {}).get('hhad_init')
            _oca_hhad, _oca_hhad_notes, _hhad_rel = odds_change_fn(
                hhad_final_probs, had, hhad, _league_for_cal,
                odds_change=None, sp_had_probs=_sp_had_shin, sp_hhad_probs=_sp_hhad_shin,
                had_init=_had_init, hhad_init=_hhad_init, calib=odds_change_calib)
            if _hhad_rel < 0.5:
                _hhad_pull = (1.0 - _hhad_rel) * 0.15
                _max_i = hhad_final_probs.index(max(hhad_final_probs))
                for _i in range(3):
                    if _i == _max_i:
                        hhad_final_probs[_i] -= _hhad_pull * 0.8
                    else:
                        hhad_final_probs[_i] += _hhad_pull * 0.4
                _s = sum(hhad_final_probs)
                if _s > 0:
                    hhad_final_probs = [p / _s for p in hhad_final_probs]
                if state is not None:
                    state.record_rule(
                        'hhad_reliability_pull', _max_i,
                        hhad_final_probs.index(max(hhad_final_probs)),
                        f"HHAD可靠性{_hhad_rel:.2f}<0.5→削弱主项", stage='hhad',
                        dirs=['让胜', '让平', '让负'])
            if _oca_hhad_notes:
                print(f'  {" ".join(_oca_hhad_notes)}')
        except Exception:
            pass

    hhad_final_idx = hhad_final_probs.index(max(hhad_final_probs))
    if hhad and 'h' in hhad:
        hhad_dir = hhad_dirs[hhad_final_idx]
        hhad_odds_val = round(hhad_odds_list[hhad_final_idx], 2)
    else:
        hhad_dir = hhad_dirs[hhad_final_idx]
        # 记录层: 未开盘/赔率缺失保持 None (不写 0)
        hhad_odds_val = None

    # P1: 纯写入 — HHAD 最终概率与主推方向快照
    if state is not None:
        state.set_hhad_final(hhad_final_probs, hhad_final_idx)

    # Ultra 11.10 铁律: 让/受让标注
    hhad_dir = hhad_display_fn(hhad_dir, handicap)

    return {
        'had_open': had_open, 'had_probs': had_probs,
        'had_dir': had_dir, 'odds': odds,
        'hhad_dirs': hhad_dirs, 'hhad_final_probs': hhad_final_probs,
        'hhad_final_idx': hhad_final_idx, 'hhad_dir': hhad_dir,
        'hhad_odds_val': hhad_odds_val, '_oca_hhad_notes': _oca_hhad_notes,
    }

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

# 让平覆盖规则门槛 (2026-11-20 引入, 2026-12-30 生产退役):
# P(让平)>=此值且 argmax 不是让平时曾改推让平。41 场验证实证覆盖命中 14.63%
# vs 原 argmax 29.27% (-14.63pp), 且 P(让平) 均值 26.87% 与实际 27.63% 校准一致。
# 纯函数仅保留供 data/offline_replay 历史消融归因, 生产链路不再调用。
HHAD_DRAW_COVER_MIN_P = 0.30


def _pos(v):
    """赔率有效: 可转 float 且 > 0; 缺失/0/None 一律 False"""
    try:
        return float(v) > 0
    except (TypeError, ValueError):
        return False


def _triple_ok(d):
    """true 当 h/d/a 三项都是有效赔率 (缺失不参与融合/不补0)"""
    return bool(d) and all(_pos(d.get(k)) for k in ('h', 'd', 'a'))



def apply_draw_coverage(hhad_probs, argmax_idx, enabled=False):
    """历史让平覆盖规则 (纯函数, 生产已退役, 仅供离线消融): 返回 (最终idx, 是否触发覆盖)

    输入必须是同一份 HHAD 三向分布与纯 argmax 下标, 不读任何外部数据。
    """
    idx = argmax_idx
    if enabled and hhad_probs[1] >= HHAD_DRAW_COVER_MIN_P and idx != 1:
        return 1, True
    return idx, False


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
               _oca_hhad_notes, hhad_final_probs_no_pull (A/B 影子, 只供落库)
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
    had_open = bool(had and _pos(had.get('h')))
    had_probs = [p1_w, p1_d, p1_l]
    if had_open:
        had_dir = had_dirs[had_min_idx]
        # 赔率必须对齐最终主推方向: 融合后 had_min_idx 可能偏离市场热门方向,
        # 而 odds_pipeline 传入的 ctx['odds'] 是市场热门赔率, 直接沿用会造成
        # "所选方向@热门赔率" 错配。所选方向赔率缺失时保留 None (不用热门赔率伪装)。
        _sel = [had.get('h'), had.get('d'), had.get('a')][had_min_idx]
        odds = round(float(_sel), 2) if _pos(_sel) else None
    else:
        had_dir = '未开盘'
        odds = None

    # --- HHAD预测 (基于Poisson让球概率) ---
    hhad_dirs = ['让胜', '让平', '让负']
    # 盘口未知(goalLine=None)或让球矩阵未算出 → 显式跳过 HHAD,
    # 不允许用 0 盘口或补 0 概率伪装成正常让球市场
    if handicap is None or not scores.get('hhad_wdl'):
        if state is not None:
            # V8 修复 (2027-01-01): 原 and/or 惯用法碰巧正确但易误读, 改显式 if-else
            _skip_reason = '盘口未知' if handicap is None else '让球矩阵缺失'
            print(f"  [HHAD] {_skip_reason}"
                  f" → 跳过让球市场 (hhad_final_probs=None, 不补0)")
        return {
            'had_open': had_open, 'had_probs': had_probs,
            'had_dir': had_dir, 'odds': odds,
            'hhad_dirs': hhad_dirs, 'hhad_final_probs': None,
            'hhad_final_idx': None, 'hhad_dir': '未开盘',
            'hhad_odds_val': None, '_oca_hhad_notes': [],
            'hhad_argmax_idx': None, 'hhad_argmax_dir': None,
            'hhad_draw_coverage': False, 'hhad_final_probs_no_pull': None,
        }

    hhad_w, hhad_d, hhad_l = [v / 100 for v in scores['hhad_wdl']]
    hhad_probs_poisson = [hhad_w, hhad_d, hhad_l]
    hhad_poisson_idx = hhad_probs_poisson.index(max(hhad_probs_poisson))

    # P1: 纯写入 — 让球矩阵原始概率快照 (不参与任何计算)
    if state is not None:
        state.set_hhad_matrix(hhad_probs_poisson)

    hhad_odds_list = None
    _hhad_open = _triple_ok(hhad)
    if _hhad_open:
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
        from engine.bayesian_config import load_bayesian_params
        _hcfg = load_bayesian_params()['hhad_prior']
        if _prior_probs and _prior_n >= int(_hcfg.get('min_n', 60)):
            # B-P1-3: 权重按后验方差 n_eff/(n_eff+k) 给出; 同侧回退样本再乘折减
            _n_eff = float(_prior.get('n_eff') or _prior_n)
            _w_cap = float(_hcfg.get('weight_cap', 0.15))
            w_prior = _w_cap * _n_eff / (_n_eff + float(_hcfg.get('k_shrink', 150.0)))
            if _prior.get('scope') == 'side':
                w_prior *= float(_hcfg.get('side_weight_discount', 0.5))
            w_prior = max(0.0, min(_w_cap, w_prior))
            if hhad_elo:
                _srcs = [hhad_shin, hhad_power, hhad_poisson_cal, hhad_elo, _prior_probs]
                _wts = [w * (1.0 - w_prior) for w in _hhad_weights[:4]] + [w_prior]
            else:
                _srcs = [hhad_shin, hhad_power, hhad_poisson_cal, _prior_probs]
                _wts = [w * (1.0 - w_prior) for w in _hhad_weights[:3]] + [w_prior]
            print(f"  [HHAD] 让球线历史基率 n={_prior_n} n_eff={_n_eff:.1f} "
                  f"scope={_prior.get('scope')} 权重={w_prior:.3f}")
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
        # V5 修复 (2027-01-01): 原实现未开盘路径直接用原始泊松分布, 跳过
        # calibrate_probabilities — 与开盘路径口径分叉 (实测让平 0.24 vs 0.2693),
        # 星级门槛 (<0.35/<0.40) 用未校准口径判定。
        # 现同样过平局 Logit 校准: 校准参数仅依赖 λ/联赛, 无赔率信号
        # (draw_odds/draw_bias 传 None), 开盘/未开盘口径统一。
        hhad_final_probs = calibrate_fn(
            hhad_probs_poisson, source='poisson', lam_total=lam_total, lam_h=lam_h, lam_a=lam_a,
            league=_league_for_cal, draw_odds=None,
            is_cup_league_fn=is_cup_league_fn, draw_bias=None)
        hhad_final_idx = hhad_final_probs.index(max(hhad_final_probs))

    # Ultra 6.10: 融合后让球平局校准
    hhad_final_probs = post_hhad_draw_fn(
        hhad_final_probs, had, hhad, handicap, _league_for_cal,
        calibration=calibration)
    # P1: 纯写入 — 融合后让球平局校准态快照
    if state is not None:
        state.set_hhad_post_draw_calib(hhad_final_probs)

    # A/B 影子: 保存"未做可靠性降权"的同口径概率 (纯写入, 不参与生产输出)
    #   下方可靠性降权若未触发, 两者数值完全一致; 触发时可供日后直接对比命中率
    hhad_final_probs_no_pull = list(hhad_final_probs)

    # Ultra 10.6 → 11.0: HAD/HHAD矛盾信号 → HHAD可靠性调整
    _oca_hhad_notes = []
    if odds_change_calib and _hhad_open and _triple_ok(had):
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
        except Exception as _oca_err:
            # V7 修复 (2027-01-01): 原为静默 pass, 可靠性降权失败无痕难排障。
            # 记入 notes 返回给编排层 (v611_notes 会带上), 并打印调试行。
            _oca_hhad_notes.append(f'赔率变动可靠性降权异常(已跳过): {_oca_err}')
            print(f'  [HHAD] 可靠性降权异常: {_oca_err}')

    # 主推方向取最终概率 argmax (2026-12-30 让平覆盖规则退役):
    # 旧规则 P(让平)>=0.30 强制改推让平, 41 场验证命中 14.63% vs 原 argmax 29.27%。
    hhad_final_idx = hhad_final_probs.index(max(hhad_final_probs))
    _hhad_argmax_idx = hhad_final_idx
    if _hhad_open:
        hhad_dir = hhad_dirs[hhad_final_idx]
        hhad_odds_val = round(hhad_odds_list[hhad_final_idx], 2)
    else:
        hhad_dir = hhad_dirs[hhad_final_idx]
        # 记录层: 未开盘/赔率缺失保持 None (不写 0)
        hhad_odds_val = None

    # P1: 纯写入 — HHAD 最终概率与主推方向快照
    if state is not None:
        state.set_hhad_final(hhad_final_probs, hhad_final_idx)
        # A/B 影子方向同样只写, 供落库对比 (不改变生产方向)
        hhad_final_idx_no_pull = hhad_final_probs_no_pull.index(
            max(hhad_final_probs_no_pull))
        state.set_hhad_final_no_pull(hhad_final_probs_no_pull, hhad_final_idx_no_pull)

    # Ultra 11.10 铁律: 让/受让标注
    hhad_dir = hhad_display_fn(hhad_dir, handicap)
    # 旧纯 argmax 方向同样做让/受让标注 (影子行口径与生产一致)
    _hhad_argmax_dir = hhad_display_fn(hhad_dirs[_hhad_argmax_idx], handicap)

    return {
        'had_open': had_open, 'had_probs': had_probs,
        'had_dir': had_dir, 'odds': odds,
        'hhad_dirs': hhad_dirs, 'hhad_final_probs': hhad_final_probs,
        'hhad_final_idx': hhad_final_idx, 'hhad_dir': hhad_dir,
        'hhad_odds_val': hhad_odds_val, '_oca_hhad_notes': _oca_hhad_notes,
        # 历史 schema 兼容: 让平覆盖已退役, argmax 与主推一致, 覆盖标记恒 False
        'hhad_argmax_idx': _hhad_argmax_idx, 'hhad_argmax_dir': _hhad_argmax_dir,
        'hhad_draw_coverage': False,
        # A/B 对照: 未降权概率 (只供落库, 生产展示/推荐一律用上面的 hhad_final_probs)
        'hhad_final_probs_no_pull': hhad_final_probs_no_pull,
    }

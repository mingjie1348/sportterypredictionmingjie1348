"""engine.fusion_pipeline — 四源融合 + 标定编排 (Ultra 5.0 / 13.16)

从 v215_e2e.py `predict_match` 融合段迁入，行为完全一致。
输入通过 ctx 字典传入；运行时标定数据与 DB 回调通过显式参数注入。

重构说明 (2027-01-01 融合审计 F1/F6/F7/F8):
  - 概率以单一列表 probs 为唯一状态源 (p1_w/p1_d/p1_l 仅在出口解包一次),
    消除双份状态源的同步隐患;
  - state 写入统一走 _safe_state 包装, 状态库故障只记诊断不拖垮预测 (F7);
  - query_draw_bias_fn 缺省/返回 None 时按 0.0 处理, 默认参数可跑通 (F1);
  - model_calib 在无规则让位生效时重算主推方向对齐 argmax (F6);
  - 杯赛惩罚异常记诊断 note (F8), 裸赔率比较统一走 float 防护;
  - print → logging; Ultra 8.0 / 低置信让位魔法数收编为模块常量。
"""
import copy
import logging
from functools import partial

from engine.math import power_method, shin_method
from engine.stats import (elo_probabilities, elo_lambdas, ensemble_fuse,
                          compute_js_agreement)
from engine.quality import assess_data_quality
from engine.fusion import compute_fuse_weights
from engine.calibration import calibrate_probabilities, post_fusion_draw_calibration
from engine.advanced_calibration import apply_advanced_calibration, apply_model_calibration
from engine.odds_change import apply_odds_change_analysis_calibration
from engine.markets import compute_scores
from engine.thresholds import MARKET_ANCHOR_AGREE_PP, MARKET_ANCHOR_STRONG_PP
from engine.accuracy_improvements import (
    ANCHOR_MODEL_WEIGHT_CAP, cap_extreme_probabilities, apply_draw_channel,
    draw_channel_exempt, anchor_deviation_significant,
)
from engine.bma_weights import dirichlet_ci_from_sources
from engine.history_features import compute_rest_days, compute_form_score, compute_h2h

logger = logging.getLogger(__name__)

# --- Ultra 8.0: HAD主场偏差修正常量 (此前内联魔法数) ---
HOME_BIAS_CAP = 0.65             # 主胜概率封顶, 溢出对半回补平/负
HOME_BIAS_AWAY_ODDS_MAX = 3.0    # 客胜赔 < 3.0 时触发主胜概率微调
HOME_BIAS_AWAY_P_MIN = 0.40      # 且主胜概率 > 0.40 才触发
HOME_BIAS_SUB = 0.03             # 主胜扣减量
HOME_BIAS_REDIST = 0.015         # 平/负各回补量

# --- 改4: 低置信让位 — 按主推概率档的校准因子与回跟阈值 ---
LOWCONF_CAL_FACTORS = (0.66, 1.00, 1.15, 1.30)   # p>=0.60 / >=0.50 / >=0.40 / <0.40
LOWCONF_FALLBACK_P = 0.28                        # 校准命中低于此值 → 跟热门


def _pos(v):
    """赔率有效: 数值类型且 > 0; 缺失/0/None/非数值(含数字字符串) 一律 False。

    之前用 float(v) 转换判断, '4.2' 这类字符串会通过 _triple_ok 却在
    power_method/shin_method 的原始值比较处 TypeError (审计 F8)。
    """
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0


def _triple_ok(d):
    """h/d/a 三项均为有效赔率才参与行情源计算; 缺失保留 None, 不补 0"""
    return bool(d) and all(_pos(d.get(k)) for k in ('h', 'd', 'a'))


def lambda_direction_conflict(lam_h, lam_a, p1_w, p1_l):
    """λ 与融合概率的胜负方向是否冲突 (纯函数)"""
    return (lam_h > lam_a) != (p1_w > p1_l)


def reallocate_lambdas(lam_h, lam_a, p1_w, p1_d, p1_l):
    """方向冲突时按融合概率重新分配总 λ (纯函数)。

    返回 (lam_h_new, lam_a_new); 份额退化到不可分配时返回 None。
    """
    total_lam = lam_h + lam_a
    home_share = p1_w + 0.5 * p1_d
    away_share = p1_l + 0.5 * p1_d
    if home_share <= 0.01 or away_share <= 0.01:
        return None
    return (max(0.3, min(total_lam * home_share, 4.0)),
            max(0.3, min(total_lam * away_share, 4.0)))


def run_fusion_pipeline(ctx, *, mu=None, upgrades=None, upg_params=None,
                        adv_calib=None, odds_change_calib=None, calibration=None,
                        model_calib=None, get_adv_db_fn=None, get_cup_leg_fn=None,
                        get_league_param_fn=None, is_cup_league_fn=None,
                        drift_mult_fn=None, query_draw_bias_fn=None,
                        state=None):
    """四源融合 + 高级标定 + 市场优先四策 + λ冲突校准 + 杯赛惩罚

    ctx 必须包含:
      sp, had, hhad, ow, od, ol, scores, lam_h, lam_a,
      p1_w, p1_d, p1_l, home_form_cache, away_form_cache,
      home_stats, away_stats, _hist_elo_h, _hist_elo_a,
      handicap, market_goal_line, match_num,
      _xg_home, _xg_away, _ppda_stab_factor, home_name, away_name, had_min_idx

    返回 dict: 融合后的概率/λ/scores 等全部下游所需字段 + notes/flags
    """
    # --- 绑定输入 ---
    sp = ctx['sp']
    had = ctx['had']
    hhad = ctx['hhad']
    ow = ctx['ow']; od = ctx['od']; ol = ctx['ol']
    scores = ctx['scores']
    lam_h = ctx['lam_h']; lam_a = ctx['lam_a']
    # 单一概率状态源 (重构): probs 即 [主胜, 平, 客胜], 全链路只在这一份列表上演进
    probs = [ctx['p1_w'], ctx['p1_d'], ctx['p1_l']]
    home_form_cache = ctx['home_form_cache']; away_form_cache = ctx['away_form_cache']
    home_stats = ctx['home_stats']; away_stats = ctx['away_stats']
    _hist_elo_h = ctx['_hist_elo_h']; _hist_elo_a = ctx['_hist_elo_a']
    handicap = ctx['handicap']; market_goal_line = ctx['market_goal_line']
    match_num = ctx['match_num']
    _xg_home = ctx['_xg_home']; _xg_away = ctx['_xg_away']
    _ppda_stab_factor = ctx['_ppda_stab_factor']
    home_name = ctx['home_name']; away_name = ctx['away_name']
    had_min_idx = ctx['had_min_idx']

    notes = []
    flags = {}

    def _safe_state(method, *args, **kwargs):
        """F7: state 写入统一安全包装 — 状态库故障只记诊断, 不拖垮整场预测"""
        if state is None:
            return
        try:
            getattr(state, method)(*args, **kwargs)
        except Exception as exc:
            notes.append(f'[诊断] state.{method} 写入失败: {type(exc).__name__}: {exc}')

    # Ultra 6.4: 平局校准先验参数
    _league_for_cal = sp.get('league', '')
    # F8: 平赔缺省时用 od, 但 od 可能是非数值 → float 防护
    _draw_odds_for_cal = had.get('d') if had and 'd' in had else None
    if _draw_odds_for_cal is None:
        try:
            _od_f = float(od)
            _draw_odds_for_cal = od if _od_f > 1.5 else None
        except (TypeError, ValueError):
            _draw_odds_for_cal = None

    # F1: query_draw_bias_fn 缺省或返回 None 时按 0.0 (契约: 缺省时跳过该反馈,
    # 而不是崩溃; 生产回调总返回 float, 行为不变)
    if query_draw_bias_fn:
        _qdb = query_draw_bias_fn()
        if _qdb is None:
            _qdb = 0.0
    else:
        _qdb = 0.0

    # 1. 负二项模型概率 → 自适应Logit校准
    poisson_wdl_raw = [v / 100 for v in scores['poisson_wdl']]
    poisson_calibrated = calibrate_probabilities(
        poisson_wdl_raw, source='poisson', lam_total=lam_h + lam_a, lam_h=lam_h, lam_a=lam_a,
        league=_league_for_cal, draw_odds=_draw_odds_for_cal,
        is_cup_league_fn=is_cup_league_fn, draw_bias=_qdb)

    # 2. 市场隐含概率
    market_probs = calibrate_probabilities(
        probs, source='market', lam_total=lam_h + lam_a, lam_h=lam_h, lam_a=lam_a,
        league=_league_for_cal, draw_odds=_draw_odds_for_cal,
        is_cup_league_fn=is_cup_league_fn, draw_bias=_qdb)

    # 3. Power方法概率 (HAD 三项齐备才用; 缺失不补 0)
    if _triple_ok(had):
        power_probs = power_method([had['h'], had['d'], had['a']])
    elif _pos(ow):
        power_probs = power_method([ow, od, ol])
    else:
        power_probs = market_probs

    # 4. Elo评级概率
    h_wr_for_elo = home_form_cache[0] if home_form_cache else 0.5
    a_wr_for_elo = away_form_cache[0] if away_form_cache else 0.5
    league = sp.get('league', '')
    # 主场优势: 通过注入参数或本地常量推导
    league_home_adv_map = ctx.get('league_home_adv_map', {})
    elo_hfa = int((league_home_adv_map.get(league, 1.15) - 1.0) * 400)
    # P-E2: Elo→λ 映射需要联赛场均主/客进球, 由场均总进球×主场系数拆出
    # (与 lambda_model 主客场拆分口径一致; 缺失时传 None → 走原 HAD 公式)
    _elo_avg_goals = None
    _avg_total = ctx.get('league_avg_goals_map', {}).get(league)
    if _avg_total and _avg_total > 0.5:
        _hadv = league_home_adv_map.get(league, 1.15)
        _elo_avg_goals = (_avg_total / 2.0 * _hadv, _avg_total / 2.0 / _hadv)
    elo_probs = elo_probabilities(home_stats, away_stats, h_wr_for_elo, a_wr_for_elo,
                                  league_home_adv=elo_hfa,
                                  hist_elo_h=_hist_elo_h, hist_elo_a=_hist_elo_a,
                                  league_avg_goals=_elo_avg_goals)
    # P2: 供 HHAD 让球盘构建第4源 (Elo λ → 比分分布 → 按让球平移)
    _elo_lams = elo_lambdas(_hist_elo_h, _hist_elo_a, _elo_avg_goals)

    # 5. 集成融合
    dq = assess_data_quality(sp)
    _xg_is_proxy = bool((_xg_home and _xg_home.get('is_proxy')) or
                        (_xg_away and _xg_away.get('is_proxy')))
    # P2: xG完全缺失(任一侧无real也无proxy) → 真实性最低, 单独降权档
    _xg_missing = not _xg_home or not _xg_away
    fuse_weights = compute_fuse_weights(
        dq['score'], market_probs=market_probs, power_probs=power_probs,
        hist_elo=(_hist_elo_h is not None and _hist_elo_a is not None),
        xg_proxy=_xg_is_proxy, ppda_stab=_ppda_stab_factor,
        drift_mult=drift_mult_fn() if drift_mult_fn else None,
        xg_missing=_xg_missing)
    # P1-3: learned_fusion 已停用；恒用 compute_fuse_weights 动态自适应权重
    # (dq 渐变 / xG 真实性分级 / Elo 精度分级 / CUSUM 漂移响应)
    if _xg_is_proxy:
        logger.warning("[融合] ⚠️ xG为proxy占位符(非真实Understat), Poisson权重降权, 置信度封顶★★★★")
    if _xg_missing:
        flags['xg_missing'] = True
        logger.warning("[融合] ⚠️ xG完全缺失(无real/proxy), Poisson权重降至≤0.13 (P2真实性分级)")

    # E 方案 (b): 纯写入 — 四源概率快照 (从今天起每场开始积累逐源数据, 零行为变化)
    _safe_state('set_had_sources', {
        'market': market_probs,
        'power': power_probs,
        'poisson': poisson_calibrated,
        'elo': elo_probs,
    }, weights_raw=fuse_weights)

    fused_probs, model_agreement = ensemble_fuse(
        [market_probs, power_probs, poisson_calibrated, elo_probs], weights=fuse_weights)
    js_agreement = compute_js_agreement([market_probs, power_probs, poisson_calibrated, elo_probs])
    probs = list(fused_probs)

    # E 方案 (b): Dirichlet 后验 95% CI — 以 fused_probs 为中心
    # B-P0-1: 此时点仅保留"融合时点"口径 (posterior_ci_at_fusion);
    #   与最终概率对齐的 posterior_ci 在链尾 set_had_probs('final') 处重算。
    try:
        _ci = dirichlet_ci_from_sources(
            [market_probs, power_probs, poisson_calibrated, elo_probs],
            probs)
        if _ci:
            _safe_state('set_had_posterior_ci', _ci, at_fusion=True)
    except Exception as exc:
        notes.append(f'[诊断] Dirichlet后验CI计算失败: {type(exc).__name__}: {exc}')

    # 升级2: 赔率→概率 isotonic 校准
    # 仅 HAD 三项开盘时应用: 校准器由去水市场概率训练, HAD 未开盘时输入不在
    # 同一分布域(且无市场锚), 外推只会引入失真。
    if (_triple_ok(had) and mu and upgrades and upgrades.get('odds_calibration')
            and upg_params and upg_params.get('odds_calibrator')):
        try:
            probs = list(mu.apply_odds_calibrator(probs, upg_params['odds_calibrator']))
        except Exception as exc:
            notes.append(f'[诊断] 赔率isotonic校准失败: {type(exc).__name__}: {exc}')

    # Ultra 6.7: 高级标定
    _adv_probs, _adv_notes = apply_advanced_calibration(
        probs, sp, had, hhad,
        adv_calib=adv_calib,
        rest_days_fn=partial(compute_rest_days, conn_fn=get_adv_db_fn),
        league_param_fn=get_league_param_fn,
        form_score_fn=partial(compute_form_score, conn_fn=get_adv_db_fn),
        h2h_fn=partial(compute_h2h, conn_fn=get_adv_db_fn))
    probs = list(_adv_probs)

    # Ultra 11.0: 赔率变动特征分析校准
    _oca_notes = []
    if odds_change_calib and had and 'h' in had:
        _had_init = sp.get('sporttery_bonus', {}).get('had_init')
        _hhad_init = sp.get('sporttery_bonus', {}).get('hhad_init')
        _oca_probs, _oca_notes, _ = apply_odds_change_analysis_calibration(
            probs, had, hhad, _league_for_cal,
            odds_change=None, had_hhad_change=None, had_init=_had_init, hhad_init=_hhad_init,
            calib=odds_change_calib)
        probs = list(_oca_probs)
    if _oca_notes:
        _adv_notes.extend(_oca_notes)

    # Ultra 6.9: 融合后平局校准
    _draw_calib_in = list(probs)
    probs = list(post_fusion_draw_calibration(
        probs, had, _league_for_cal,
        calibration=calibration, league_param_fn=get_league_param_fn))
    _safe_state('set_had_draw_calib', _draw_calib_in, list(probs))

    # Ultra 8.0: HAD主场偏差修正
    # F8: 客胜赔统一走 float 防护 (字符串赔率不再 TypeError)
    _away_odds_val = None
    if had:
        try:
            _v = float(had.get('a'))
            _away_odds_val = _v if _v > 0 else None
        except (TypeError, ValueError):
            _away_odds_val = None
    if probs[0] > HOME_BIAS_CAP:
        excess = probs[0] - HOME_BIAS_CAP
        probs[0] = HOME_BIAS_CAP
        probs[1] += excess * 0.5
        probs[2] += excess * 0.5
    if (_away_odds_val and 1 < _away_odds_val < HOME_BIAS_AWAY_ODDS_MAX
            and probs[0] > HOME_BIAS_AWAY_P_MIN):
        probs[0] -= HOME_BIAS_SUB
        probs[1] += HOME_BIAS_REDIST
        probs[2] += HOME_BIAS_REDIST

    fused_probs = probs
    had_dirs = ['胜', '平', '负']

    # P1: 纯写入 — 市场锚之前的模型融合态快照 (不参与任何计算)
    _safe_state('set_had_probs', 'model_pre_anchor', list(probs))

    # Ultra 13.16: 市场优先四策
    _market_first = {'enabled': False, 'lambda_model': None, 'policies': [],
                     'fav_dir': None, 'model_probs_pre': None}
    _mkt_anchor = None
    if _triple_ok(had) and all(had[k] > 1.01 for k in ('h', 'd', 'a')):
        try:
            _mkt_anchor = shin_method([had['h'], had['d'], had['a']])
        except Exception:
            _mkt_anchor = None

    if _mkt_anchor:
        _market_first['enabled'] = True
        _model_probs_pre = list(probs)
        _market_first['model_probs_pre'] = [round(x, 4) for x in _model_probs_pre]
        # 缺失不取中值兜底: 按最低档 0 计 (低质量), 并显式记录缺失
        if isinstance(dq, dict) and isinstance(dq.get('score'), (int, float)):
            _dq_s = dq['score']
        else:
            _dq_s = 0
            notes.append("⚠️市场锚: 数据质量缺失, 按最低档0处理 (不取55中值)")
        _lam_base = 0.5 if _dq_s >= 75 else (0.4 if _dq_s >= 50 else 0.3)
        # P3: 市场锚λ自适应 — 按模型/锚分歧度(最大单方向差)调节:
        # 分歧<8pp 互相印证 → 模型+0.10; >20pp 强分歧=不确定信号 → 退向市场-0.15
        # (与偏离门槛"回跟市场"哲学一致), 基础限幅[0.25,0.65]
        # 阈值单一来源: engine.thresholds (数值锁定 8/20)
        _div_pp = max(abs(a - b) for a, b in zip(_model_probs_pre, _mkt_anchor)) * 100
        if _div_pp < MARKET_ANCHOR_AGREE_PP:
            _lam_m = _lam_base + 0.10
        elif _div_pp > MARKET_ANCHOR_STRONG_PP:
            _lam_m = _lam_base - 0.15
        else:
            _lam_m = _lam_base
        # 改进6: 以市场锚为基线, 模型权重上限收敛至 0.45 (实测模型与锚方向一致率 97.11%)
        _lam_m = round(max(0.25, min(ANCHOR_MODEL_WEIGHT_CAP, _lam_m)), 2)
        _market_first['lambda_model'] = _lam_m
        _market_first['lambda_base'] = _lam_base
        _market_first['divergence_pp'] = round(_div_pp, 1)
        probs = [_lam_m * probs[0] + (1 - _lam_m) * _mkt_anchor[0],
                 _lam_m * probs[1] + (1 - _lam_m) * _mkt_anchor[1],
                 _lam_m * probs[2] + (1 - _lam_m) * _mkt_anchor[2]]
        _s = probs[0] + probs[1] + probs[2]
        probs = [probs[0] / _s, probs[1] / _s, probs[2] / _s]
        fused_probs = probs
        _fav_i = _mkt_anchor.index(max(_mkt_anchor))
        _market_first['fav_dir'] = had_dirs[_fav_i]
        _market_first['policies'].append(
            f"市场锚λ={_lam_m}(dq基础{_lam_base},分歧{_div_pp:.1f}pp)")
        flags['market_first'] = True
        # P1: 纯写入 — 市场锚态快照 (锚概率 + 模型权重λ + 锚热门方向)
        _safe_state('set_had_probs', 'market_anchor', _mkt_anchor)
        _safe_state('set_had_anchor', lambda_model=_lam_m, fav_dir=had_dirs[_fav_i])

        # 改进2/1: 对称概率封顶 + 平局通道 (仅 HAD 三项齐备时生效)
        if _triple_ok(had):
            probs, _cap_on = cap_extreme_probabilities(probs, had)
            fused_probs = probs
            if _cap_on:
                flags['extreme_prob_capped'] = True
                _market_first['policies'].append('极端概率封顶≤68%')
                notes.append('高置信收口: 主客极端概率对称封顶≤68%(客队强队≤65%), 溢出回补平局')
            probs, _draw_on, _draw_reason = apply_draw_channel(probs, had)
            fused_probs = probs
            if _draw_on:
                flags['draw_channel'] = True
                _market_first['policies'].append(_draw_reason)
                notes.append(_draw_reason)
        had_min_idx = probs.index(max(probs))

        # 平局通道豁免: p_d>=30% 且平赔支撑时, 不再被偏离门槛/低置信让位强行回跟热门
        _draw_exempt = draw_channel_exempt(probs, had)
        if _draw_exempt:
            _market_first['policies'].append('平局通道豁免回跟护栏')

        # 改2: 偏离门槛 (改进6: 统计显著性多维门槛)
        if had_min_idx != _fav_i and not _draw_exempt:
            _model_pick_i = had_min_idx
            _edge = _model_probs_pre[_model_pick_i] - _mkt_anchor[_model_pick_i]
            _sig_ok = anchor_deviation_significant(
                _edge, model_agreement, _dq_s, _model_probs_pre[_model_pick_i])
            if not _sig_ok:
                had_min_idx = _fav_i
                _market_first['policies'].append(f"偏离不显著{_edge * 100:.0f}pp→回跟热门")
                flags['deviation_gated'] = True
                notes.append(
                    f"偏离门槛: 模型{had_dirs[_model_pick_i]}领先市场隐含{_edge * 100:.0f}pp, "
                    f"未达显著门槛(≥15pp且一致性≥0.60、dq≥70、主推概率≥35%), 回跟{had_dirs[_fav_i]}")
                _safe_state('record_rule', 'had_deviation_gated', _model_pick_i, _fav_i,
                            f"偏离不显著{_edge * 100:.0f}pp→回跟热门")

        # 改4: 低置信让位
        _p_pick = probs[had_min_idx]
        _p_cal = _p_pick * (LOWCONF_CAL_FACTORS[0] if _p_pick >= 0.60 else LOWCONF_CAL_FACTORS[1]
                            if _p_pick >= 0.50 else LOWCONF_CAL_FACTORS[2]
                            if _p_pick >= 0.40 else LOWCONF_CAL_FACTORS[3])
        if _p_cal < LOWCONF_FALLBACK_P and had_min_idx != _fav_i and not _draw_exempt:
            _safe_state('record_rule', 'had_lowconf_fallback', had_min_idx, _fav_i,
                        f"低置信{_p_cal:.0%}→跟热门")
            had_min_idx = _fav_i
            _market_first['policies'].append(f"低置信{_p_cal:.0%}→跟热门")
            flags['lowconf_fallback'] = True
            notes.append(
                f"低置信让位: 校准命中{_p_cal:.0%}(≤2星档), 主推跟热门{had_dirs[_fav_i]} "
                f"(≤2星实测33% vs ≥3星69%)")

        if len(_market_first['policies']) > 1:
            logger.info("[市场优先] λ=%s 策略: %s",
                        _lam_m, '; '.join(_market_first['policies'][1:]))
    else:
        if _triple_ok(had):
            probs, _cap_on = cap_extreme_probabilities(probs, had)
            fused_probs = probs
            if _cap_on:
                flags['extreme_prob_capped'] = True
                notes.append('高置信收口: 主客极端概率对称封顶≤68%(客队强队≤65%), 溢出回补平局')
            probs, _draw_on, _draw_reason = apply_draw_channel(probs, had)
            fused_probs = probs
            if _draw_on:
                flags['draw_channel'] = True
                notes.append(_draw_reason)
        had_min_idx = probs.index(max(probs))

    if model_calib:
        # F6: model_calib 以主推方向为修正中心, 强负 bias 可翻转 argmax。
        # 若无规则让位生效 (方向==修正前argmax), 修正后重算主推对齐最终概率;
        # 若规则让位已生效 (改2/改4 有意让方向≠argmax), 规则方向优先, 不重算。
        _rule_override = had_min_idx != probs.index(max(probs))
        _mc_pre = list(probs)
        probs, model_notes = apply_model_calibration(_mc_pre, had_min_idx, model_calib)
        # 链尾封顶: model_calibration 自身封顶 0.90/0.60, 若未来启用会突破 68%/65%
        # 极端概率收口; 在其后重新执行 cap_extreme_probabilities, 保证最终口径一致。
        if _triple_ok(had):
            probs, _cap_again = cap_extreme_probabilities(probs, had)
            if _cap_again:
                notes.append('模型校准后链尾封顶: 极端概率重新收口≤68%(客队强队≤65%)')
        if not _rule_override:
            had_min_idx = probs.index(max(probs))
        fused_probs = probs
        _adv_notes.extend(model_notes)

    # P1: 纯写入 — HAD 最终概率态与主推方向快照 (规则只改方向, 不改概率)
    _safe_state('set_had_probs', 'final', list(probs))
    # B-P0-1: 最终概率口径的 Dirichlet CI (所有校准/规则改写之后重算)
    try:
        _ci_final = dirichlet_ci_from_sources(
            [market_probs, power_probs, poisson_calibrated, elo_probs],
            probs)
        if _ci_final:
            _safe_state('set_had_posterior_ci', _ci_final)
    except Exception as exc:
        notes.append(f'[诊断] Dirichlet最终CI计算失败: {type(exc).__name__}: {exc}')
    _safe_state('set_had_decided', had_min_idx, had_dirs)

    # Ultra 6.0: λ-赔率方向冲突校准
    lam_conflict = lambda_direction_conflict(lam_h, lam_a, probs[0], probs[2])

    lam_recalibrated = False
    lam_h_orig, lam_a_orig = round(lam_h, 2), round(lam_a, 2)
    lam_calib_note = ""
    # A/B 影子: 重建前网格与 λ (仅冲突重建真正发生时保存; 供下游并行对照, 不影响生产)
    shadow_scores = None
    shadow_lam_h = shadow_lam_a = None

    if lam_conflict:
        _realloc = reallocate_lambdas(lam_h, lam_a, probs[0], probs[1], probs[2])
        if _realloc is not None:
            shadow_scores = copy.deepcopy(scores)
            shadow_lam_h, shadow_lam_a = lam_h, lam_a
            lam_h, lam_a = _realloc
            lam_recalibrated = True
            lam_calib_note = f"λ校准: {lam_h_orig}/{lam_a_orig}→{round(lam_h,2)}/{round(lam_a,2)}(方向冲突,按融合概率重分配)"
            scores = compute_scores(lam_h, lam_a, goal_line=handicap, market_goal_line=market_goal_line,
                                    mu=mu, upgrades=upgrades)

    # Ultra 7.7: 杯赛首回合大比分惩罚
    cup_leg_penalty_info = None
    try:
        cup_leg_penalty_info = get_cup_leg_fn(match_num, league, home_name, away_name) if get_cup_leg_fn else None
        if cup_leg_penalty_info and cup_leg_penalty_info.get('applied'):
            factor = cup_leg_penalty_info['lambda_factor']
            leader_factor = cup_leg_penalty_info.get('leader_factor', 1.0)
            side = cup_leg_penalty_info['trailing_side']
            if side == 'home':
                lam_h *= factor
                lam_a *= leader_factor
            else:
                lam_a *= factor
                lam_h *= leader_factor
            lam_h = max(0.3, min(lam_h, 4.0))
            lam_a = max(0.3, min(lam_a, 4.0))
            scores = compute_scores(lam_h, lam_a, goal_line=handicap, market_goal_line=market_goal_line,
                                    mu=mu, upgrades=upgrades)
            notes.append(f"杯赛首回合惩罚: {cup_leg_penalty_info['note']}")
            flags['cup_leg_penalty'] = True
    except Exception as exc:
        # F8: 失败可见化 — 至少记诊断, 不再完全静默
        notes.append(f'[诊断] 杯赛惩罚计算失败: {type(exc).__name__}: {exc}')

    return {
        'p1_w': probs[0], 'p1_d': probs[1], 'p1_l': probs[2],
        'fused_probs': probs, 'had_dirs': had_dirs, 'had_min_idx': had_min_idx,
        'market_probs': market_probs, 'poisson_calibrated': poisson_calibrated,
        'power_probs': power_probs, 'elo_probs': elo_probs, 'fuse_weights': fuse_weights,
        '_elo_lam_h': _elo_lams[0] if _elo_lams else None,
        '_elo_lam_a': _elo_lams[1] if _elo_lams else None,
        'model_agreement': model_agreement, 'js_agreement': js_agreement,
        'dq': dq, '_xg_is_proxy': _xg_is_proxy, 'scores': scores,
        'lam_h': lam_h, 'lam_a': lam_a,
        'lam_recalibrated': lam_recalibrated, 'lam_calib_note': lam_calib_note,
        'lam_h_orig': lam_h_orig, 'lam_a_orig': lam_a_orig,
        # A/B 影子: 重建前网格/λ; 未触发冲突重建时为 None
        'shadow_scores': shadow_scores,
        'shadow_lam_h': shadow_lam_h, 'shadow_lam_a': shadow_lam_a,
        'cup_leg_penalty_info': cup_leg_penalty_info,
        '_market_first': _market_first, '_adv_notes': _adv_notes,
        '_league_for_cal': _league_for_cal, '_draw_odds_for_cal': _draw_odds_for_cal,
        'league': league, 'notes': notes, 'flags': flags,
    }

"""engine.result_builder — 比赛结果装配 (证据/分歧/最终dict)

从 v215_e2e.py `predict_match` 末尾迁入，行为完全一致。
输入通过 ctx 字典传入；运行时函数与常量通过显式参数注入。

位于 engine 层，避免 engine 反向依赖 presentation。
"""
from engine.math import kelly_criterion, pool_margin, shin_method
from engine.cross_market import compute_cross_market_value
from engine.xg import classify_xg_source, xg_source_label


def build_match_result(ctx, *, cross_market_fn=compute_cross_market_value,
                       kelly_fn=kelly_criterion, pool_margin_fn=pool_margin,
                       shin_fn=shin_method, build_initial_summary_fn=None,
                       recommend_mode='prob', mu=None, upgrades=None, upg_params=None):
    """构建 predict_match 的最终返回 dict。

    ctx 必须包含所有 predict_match 中已计算好的中间变量。
    返回: 最终结果 dict (结构与原 predict_match return 完全一致)。
    """
    # --- 绑定输入 ---
    match_num = ctx['match_num']
    sp = ctx['sp']
    # HAD
    had = ctx['had']; had_open = ctx['had_open']; had_dir = ctx['had_dir']
    had_dirs = ctx['had_dirs']; had_min_idx = ctx['had_min_idx']; had_probs = ctx['had_probs']
    had_conf = ctx['had_conf']; had_hit_rate = ctx['had_hit_rate']
    # HHAD
    hhad = ctx['hhad']; hhad_dir = ctx['hhad_dir']; handicap = ctx['handicap']
    hhad_odds_val = ctx['hhad_odds_val']; hhad_final_probs = ctx['hhad_final_probs']
    hhad_final_idx = ctx['hhad_final_idx']; hhad_conf = ctx['hhad_conf']; hhad_hit_rate = ctx['hhad_hit_rate']
    # 赔率
    odds = ctx['odds']; ouzhi = ctx['ouzhi']; avg_odds = ctx['avg_odds']; init_ouzhi = ctx['init_ouzhi']
    init_yazhi = ctx.get('init_yazhi'); init_daxiao = ctx.get('init_daxiao')
    ouzhi_change_str = ctx['ouzhi_change_str']; ouzhi_is_rr = ctx['ouzhi_is_rr']
    pw5 = ctx['pw5']; pd5 = ctx['pd5']; pl5 = ctx['pl5']
    ow = ctx['ow']; od = ctx['od']; ol = ctx['ol']
    _euro_anchor_src = ctx.get('_euro_anchor_src', '')
    # 近况
    home_form = ctx['home_form']; away_form = ctx['away_form']
    # 模型
    scores = ctx['scores']; lam_h = ctx['lam_h']; lam_a = ctx['lam_a']
    lam_recalibrated = ctx['lam_recalibrated']; lam_h_orig = ctx['lam_h_orig']; lam_a_orig = ctx['lam_a_orig']
    lam_calib_note = ctx['lam_calib_note']
    p1_w = ctx['p1_w']; p1_d = ctx['p1_d']; p1_l = ctx['p1_l']
    dq = ctx['dq']; difficulty = ctx['difficulty']; model_agreement = ctx['model_agreement']; js_agreement = ctx['js_agreement']
    # 预测结果
    goals = ctx['goals']; half_full = ctx['half_full']; total_goals_pred = ctx['total_goals_pred']
    market_gl_source = ctx['market_gl_source']; initial_goal_line = ctx['initial_goal_line']
    # 注释/标记
    consistency_note = ctx['consistency_note']; _adv_notes = ctx['_adv_notes']
    v611_notes = ctx['v611_notes']; _oca_hhad_notes = ctx['_oca_hhad_notes']
    v611_flags = ctx['v611_flags']
    # 特殊
    _xg_data = ctx['_xg_data']; _xg_is_proxy = ctx.get('_xg_is_proxy', False)
    _draw_override = ctx['_draw_override']; _market_first = ctx['_market_first']
    bookmaker_intent = ctx['bookmaker_intent']; cup_leg_penalty_info = ctx['cup_leg_penalty_info']
    historical_feedback = ctx['historical_feedback']

    # ===== 证据收集 =====
    def _odds_str(d):
        """赔率三件套展示: 缺失字段显示 — (不用 0 占位)"""
        return '/'.join('—' if d.get(k) is None else f"{d.get(k)}" for k in ('h', 'd', 'a'))

    _hhad_odds_ok = bool(hhad) and all(hhad.get(k) is not None for k in ('h', 'd', 'a'))
    _had_odds_ok = bool(had) and all(had.get(k) is not None for k in ('h', 'd', 'a'))
    had_str = _odds_str(had) if had_open else "未开"
    hhad_str = (f"{handicap if handicap is not None else '—'} {_odds_str(hhad)}"
                if _hhad_odds_ok else f"{handicap if handicap is not None else '—'} 未开")
    _odds_tag = f"@{odds}" if odds else "(赔率以盘口为准)"  # P1-4: odds=None 渲染兜底
    evidence = [
        f"HAD {had_str}→{had_dir}{_odds_tag}" if had_open else f"HAD 未开→不推荐",
        f"HHAD {hhad_str}→{hhad_dir}",
    ]
    if ouzhi or avg_odds or init_ouzhi:
        if init_ouzhi and init_ouzhi.get('avg_initial') and init_ouzhi.get('avg_instant') \
                and len(init_ouzhi['avg_initial']) >= 3 and len(init_ouzhi['avg_instant']) >= 3:
            ai = init_ouzhi['avg_initial']
            ai0 = init_ouzhi['avg_instant']
            ev_odds = f"{ai0[0]:.2f}/{ai0[1]:.2f}/{ai0[2]:.2f}"
            ev_init = f"初{ai[0]:.2f}/{ai[1]:.2f}/{ai[2]:.2f}"
            evidence.append(f"500:{ev_odds} Δ{ouzhi_change_str}({ev_init})")
        elif avg_odds:
            ev_odds = f"{ow}/{od}/{ol}"
            evidence.append(f"500:{ev_odds} Δ{ouzhi_change_str}")
        elif ouzhi and ouzhi_is_rr:
            ev_odds = f"{pw5:.0%}/{pd5:.0%}/{pl5:.0%}"
            evidence.append(f"500:{ev_odds} Δ{ouzhi_change_str}")
        else:
            ev_odds = f"{ow}/{od}/{ol}"
            evidence.append(f"500:{ev_odds} Δ{ouzhi_change_str}")
    if home_form:
        evidence.append(f"主:{home_form}")
    if away_form:
        evidence.append(f"客:{away_form}")

    # top3比分 — 按市场盘口方向过滤，确保一致性
    top3_str = ' '.join(f"{s}:{p}" for s, p in scores['top3_filtered'][:3])
    high_top3_str = ' '.join(f"{s}:{p}" for s, p in scores['high_top3'][:3])
    wdl_str = '/'.join(f"{v}" for v in scores['poisson_wdl'])
    hhad_wdl_str = ('/'.join(f"{v}" for v in scores['hhad_wdl'])
                    if scores.get('hhad_wdl') else None)

    # ===== Pro 3.0: Kelly公式 (四分之一Kelly) =====
    _hhad_ok_out = bool(hhad_final_probs) and hhad_final_idx is not None
    p_for_had_dir = had_probs[had_min_idx]
    p_for_hhad_dir = hhad_final_probs[hhad_final_idx] if _hhad_ok_out else None
    _had_pool_margin = pool_margin_fn([had['h'], had['d'], had['a']]) if _had_odds_ok else None
    _hhad_pool_margin = pool_margin_fn([hhad['h'], hhad['d'], hhad['a']]) if _hhad_odds_ok else None

    # ===== Pro 3.9: 跨玩法价值分析 (概率优先, EV仅参考) =====
    cross_market = cross_market_fn(
        had_probs, had, hhad_final_probs, hhad, handicap, lam_h, lam_a,
        mode=recommend_mode, difficulty=difficulty,
        mu=mu, upgrades=upgrades, upg_params=upg_params,
        hhad_primary_idx=hhad_final_idx, had_open=had_open
    )

    # ===== Ultra 6.5: 竞彩固定奖金 EV 价值分析 =====
    sporttery_pools = None
    bonus = sp.get('sporttery_bonus')
    if bonus:
        sporttery_pools = {}
        if bonus.get('ttg') and total_goals_pred.get('probs'):
            tg_margin = pool_margin_fn(list(bonus['ttg'].values()))
            tg_picks = []
            for k, o in bonus['ttg'].items():
                label = f"{int(k)}球" if int(k) < 7 else "7+球"
                p = total_goals_pred['probs'].get(label, 0)
                if p > 0.01:
                    ev_pct = round((p * o - 1) * 100, 1)
                    tg_picks.append({'option': label, 'odds': o, 'prob': round(p * 100, 1),
                                     'ev_pct': ev_pct, 'margin': round(tg_margin * 100, 1)})
            tg_picks.sort(key=lambda x: x['prob'], reverse=True)
            if tg_picks:
                sporttery_pools['ttg'] = tg_picks[:3]
        if bonus.get('hafu') and half_full and half_full.get('probs'):
            hf_margin = pool_margin_fn(list(bonus['hafu'].values()))
            hf_picks = []
            for name, o in bonus['hafu'].items():
                p = half_full['probs'].get(name, 0)
                if p > 0.01:
                    ev_pct = round((p * o - 1) * 100, 1)
                    hf_picks.append({'option': name, 'odds': o, 'prob': round(p * 100, 1),
                                     'ev_pct': ev_pct, 'margin': round(hf_margin * 100, 1)})
            hf_picks.sort(key=lambda x: x['prob'], reverse=True)
            if hf_picks:
                sporttery_pools['hafu'] = hf_picks[:3]
        if bonus.get('crs') and scores.get('top5_raw'):
            crs_margin = pool_margin_fn(list(bonus['crs'].values()))
            crs_picks = []
            for s, pct in scores['top5_raw']:
                o = bonus['crs'].get(s)
                if o:
                    p = pct / 100.0
                    ev_pct = round((p * o - 1) * 100, 1)
                    crs_picks.append({'option': s, 'odds': o, 'prob': pct,
                                      'ev_pct': ev_pct, 'margin': round(crs_margin * 100, 1)})
            crs_picks.sort(key=lambda x: x['prob'], reverse=True)
            if crs_picks:
                sporttery_pools['crs'] = crs_picks[:3]
        if not sporttery_pools:
            sporttery_pools = None

    # 优化③ (Ultra 13.11): 模型-市场分歧检测 — 任一方向概率差≥15pp时高亮
    market_divergence = None
    try:
        _mkt_p, _mkt_src = None, ''
        if had_open and all(had.get(k, 0) and had.get(k, 0) > 1.0 for k in ('h', 'd', 'a')):
            _mkt_p = shin_fn([had['h'], had['d'], had['a']])
            _mkt_src = '体彩HAD即时'
        elif pw5 and pd5 and pl5 and (pw5 + pd5 + pl5) > 0.9:
            _s5 = pw5 + pd5 + pl5
            _mkt_p = [pw5 / _s5, pd5 / _s5, pl5 / _s5]
            _mkt_src = f'欧指锚({_euro_anchor_src})'
        if _mkt_p and had_probs:
            _div_probs = (_market_first.get('model_probs_pre')
                          if _market_first.get('enabled') else None) or had_probs
            _diffs_pp = [round((m - k) * 100, 1) for m, k in zip(_div_probs, _mkt_p)]
            _max_i = max(range(3), key=lambda i: abs(_diffs_pp[i]))
            _max_diff = abs(_diffs_pp[_max_i])
            _model_i = had_min_idx if had_open else max(range(3), key=lambda i: _div_probs[i])
            _mkt_i = max(range(3), key=lambda i: _mkt_p[i])
            _dir_conflict = (_model_i != _mkt_i)
            _mom = ''
            if bookmaker_intent:
                _bd = bookmaker_intent.get('drop_dir')
                _br = bookmaker_intent.get('rise_dir')
                if _bd:
                    _mom = f"; 资金动量: 压{_bd}{bookmaker_intent.get('drop_rel_pct', 0):+.1f}%"
                    if _br and _br != _bd:
                        _mom += f"/抬{_br}{bookmaker_intent.get('rise_rel_pct', 0):+.1f}%"
            if _max_diff >= 15.0:
                market_divergence = {
                    'flagged': True,
                    'model_dir': had_dirs[_model_i], 'model_prob': round(_div_probs[_model_i] * 100, 1),
                    'market_dir': had_dirs[_mkt_i], 'market_prob': round(_mkt_p[_mkt_i] * 100, 1),
                    'dir_conflict': _dir_conflict,
                    'max_diff_pp': round(_max_diff, 1),
                    'max_diff_dir': had_dirs[_max_i],
                    'diff_wdl_pp': _diffs_pp,
                    'market_source': _mkt_src,
                    'note': (f"模型{had_dirs[_model_i]}{_div_probs[_model_i]:.0%} vs 市场{had_dirs[_mkt_i]}{_mkt_p[_mkt_i]:.0%}"
                             f"({_mkt_src}{_mom}), 最大分歧{_max_diff:.0f}pp({had_dirs[_max_i]}方向)"
                             + (" — 方向相反, 模型与市场资金显著相左, 谨慎参考或放弃" if _dir_conflict
                                else (f" — 方向一致但模型高估{(_div_probs[_model_i]-_mkt_p[_mkt_i])*100:.0f}pp, 比市场更激进, 注意回落风险"
                                      if _div_probs[_model_i] > _mkt_p[_mkt_i]
                                      else f" — 方向一致但模型低估{(_mkt_p[_mkt_i]-_div_probs[_model_i])*100:.0f}pp, 市场资金更看好, 信号偏正面"))),
                }
                v611_flags['market_divergence'] = True
                print(f"  [分歧] ⚠️ {match_num} 模型{had_dirs[_model_i]}{_div_probs[_model_i]:.0%} vs "
                      f"市场{had_dirs[_mkt_i]}{_mkt_p[_mkt_i]:.0%}, 分歧{_max_diff:.0f}pp"
                      f"{'(方向相反)' if _dir_conflict else ''}")
    except Exception as _div_e:
        print(f"  [分歧] 检测异常(不影响预测): {_div_e}")

    # ===== 主推方向与自身概率 argmax 的口径说明 (只读标注, 不改方向) =====
    _prob_vec = [p1_w, p1_d, p1_l]
    _prob_argmax_i = max(range(3), key=lambda i: _prob_vec[i])
    _prob_argmax_dir = had_dirs[_prob_argmax_i]
    _dir_matches = (_prob_argmax_i == had_min_idx)
    _dir_reason = None
    if had_open and not _dir_matches:
        _policy_items = [x for x in ((_market_first or {}).get('policies') or [])
                         if x and not str(x).startswith('市场锚')]
        _dir_reason = ('；'.join(str(x) for x in _policy_items)
                       or '主推方向与概率argmax不一致(禁平/跟热门规则)')
    elif not had_open:
        _dir_reason = None

    # P1: 纯写入 — 比分玩法状态快照 (概率口径), 不参与任何计算
    _prob_state = ctx.get('prob_state')
    if _prob_state is not None:
        _prob_state.set_score(scores)

    # P5: 大小球唯一权威口径 = 比分矩阵概率口径 (P(总进球>盘口线)>50%)
    # goals.over_under 统一为 score.main_dir; 原期望值口径降级为标注字段保留展示
    if goals and scores.get('main_dir'):
        if goals.get('over_under') is not None:
            goals['over_under_by_expected'] = goals['over_under']
        goals['over_under'] = scores['main_dir']
        goals['over_under_basis'] = 'probability_gt_50'
        if _prob_state is not None:
            _prob_state.set_goals(goals)  # 覆盖为统一后的口径快照

    _xg_evidence = []
    if _xg_data:
        _xg_source = goals.get('xg_source') or classify_xg_source(
            _xg_data.get('home'), _xg_data.get('away'), force_proxy=_xg_is_proxy)
        _quality = _xg_data.get('cv_quality_avg')
        _quality_note = f"(质量{_quality:.2f})" if _quality is not None else ''
        _overperf = any(
            ((_xg_data.get(side) or {}).get('overperformance') or 0) > 0.3
            for side in ('home', 'away'))
        _xg_evidence.append(
            f"[xG] λ使用{xg_source_label(_xg_source)}{_quality_note}"
            + ('；已触发超额回调' if _overperf else ''))

    # ===== 最终返回 dict =====
    result = {
        'HAD': {
            'dir': had_dir,
            'odds': odds,
            'conf': had_conf if had_open else None,
            'conf_hit_rate': round(had_hit_rate * 100, 1) if had_open else None,
            'p': f"{p1_w:.0%}/{p1_d:.0%}/{p1_l:.0%}" if had_open else '未开盘',
            'draw_odds': (round(float(had['d']), 2)
                          if had_open and had.get('d') is not None else None),
            'had_open': had_open,
            'draw_override': _draw_override,
            'market_first': _market_first if had_open else None,
            # 口径显式化: dir 可能因"禁平跟热门"与 p 的 argmax 不同, 这里写明原因
            'prob_argmax_dir': _prob_argmax_dir if had_open else None,
            'prob_argmax_prob': round(_prob_vec[_prob_argmax_i] * 100, 1) if had_open else None,
            'dir_matches_prob_argmax': _dir_matches if had_open else None,
            'dir_reason': _dir_reason,
        },
        'HHAD': {
            'dir': hhad_dir,
            'handicap': handicap,
            'odds': hhad_odds_val,
            # 盘口缺失 → HHAD 显式跳过: conf/p 用缺失展示, 不输出 0 价值
            'conf': hhad_conf if _hhad_ok_out else None,
            'conf_hit_rate': round(hhad_hit_rate * 100, 1) if hhad_hit_rate is not None else None,
            'p': (f"{hhad_final_probs[0]:.0%}/{hhad_final_probs[1]:.0%}/{hhad_final_probs[2]:.0%}"
                  if _hhad_ok_out else '未开盘'),
            'poisson': hhad_wdl_str,
            # 让平覆盖 A/B: 旧纯 argmax 方向与是否触发 (只供落库对照, 不改展示)
            'argmax_dir': ctx.get('hhad_argmax_dir'),
            'argmax_idx': ctx.get('hhad_argmax_idx'),
            'draw_coverage': ctx.get('hhad_draw_coverage'),
        },
        # λ 冲突 A/B: 影子下游原始结果 + Poisson 星级诊断 (仅冲突时非 None)
        'shadow': ctx.get('shadow'),
        'diagnostics': ctx.get('diagnostics'),
        'kelly': {
            'HAD': dict(kelly_fn(p_for_had_dir, odds, _had_pool_margin),
                        pool_margin=round(_had_pool_margin, 6))
                   if (had_open and odds and _had_odds_ok)
                   else {'stake_pct': None, 'ev': None, 'value': None},
            'HHAD': dict(kelly_fn(p_for_hhad_dir, hhad_odds_val, _hhad_pool_margin),
                         pool_margin=round(_hhad_pool_margin, 6))
                    if (_hhad_ok_out and hhad_odds_val and hhad_odds_val > 0
                        and _hhad_odds_ok)
                    else {'stake_pct': None, 'ev': None, 'value': None},
        },
        'data_quality': dq,
        'difficulty': difficulty,
        'model_agreement': round(model_agreement, 2),
        'js_agreement': js_agreement,
        'score': {
            'top3': top3_str,
            'high_top3': high_top3_str,
            'wdl': wdl_str,
            'main_dir': scores['main_dir'],
            'high_dir': scores.get('high_dir', ''),
            'market_gl_str': scores['market_gl_str'],
            'over_main': scores['over_main'],
            'over_low': scores['over_low'],
            'over_high': scores['over_high'],
            # 口径显式化: 比分大小方向 = 概率口径(P(总进球>盘口线)>50%), P5起为唯一权威口径
            'judge_basis': 'probability_gt_50',
            'judge_line': scores.get('market_gl'),
            'crs_market_used': scores.get('crs_market_used', False),
            'judge_basis_note': (
                f"概率口径: P(总进球>盘口线{scores.get('market_gl_str')})={scores['over_main']}%, >50%判{scores['main_dir']}"
                f"; goals.over_under已统一为本口径(P5), 期望口径见over_under_by_expected"
                if scores.get('over_main') is not None
                else '盘口缺失: 不做大小方向判断(main_dir=None)'),
        },
        'lam': f"{lam_h:.1f}/{lam_a:.1f}",
        'lam_calibration': {
            'recalibrated': lam_recalibrated,
            'original': f"{lam_h_orig}/{lam_a_orig}" if lam_recalibrated else None,
            'calibrated': f"{round(lam_h,2)}/{round(lam_a,2)}" if lam_recalibrated else None,
            'reason': lam_calib_note if lam_recalibrated else '无冲突',
        },
        'goals': goals,
        'half_full': None if not half_full else {
            'main': half_full['main'],
            'top3': half_full['top3'],
            'recalibrated': lam_recalibrated,
            'market_used': half_full.get('market_used', False),
            'transition_used': half_full.get('transition_used', False),
            'ht_ratio_source': half_full.get('ht_ratio_source'),
        },
        'total_goals': {
            'main': total_goals_pred['main'],
            'top3': total_goals_pred['top3'],
            'market_used': total_goals_pred.get('market_used', False),
            'team_profile_used': total_goals_pred.get('team_profile_used', False),
        },
        'market_gl_source': market_gl_source,
        'initial_gl': None if initial_goal_line is None else round(initial_goal_line, 2),
        'ev': evidence[:4] + [consistency_note] + ([lam_calib_note] if lam_recalibrated else []) + _adv_notes + v611_notes + _oca_hhad_notes
              + _xg_evidence,
        'initial': build_initial_summary_fn(init_ouzhi, init_yazhi, init_daxiao) if build_initial_summary_fn else {},
        'cross_market': cross_market,
        'historical_feedback': historical_feedback,
        'sporttery_pools': sporttery_pools,
        'v611_flags': v611_flags,
        'market_divergence': market_divergence,
        'bookmaker_intent': bookmaker_intent,
        'cup_leg_penalty': cup_leg_penalty_info,
        'xg_data': _xg_data,
        # P1: 统一概率状态对象 (只写不读, 供后续阶段派生/自检; 不影响任何数值)
        'prob_state': _prob_state.to_dict() if _prob_state is not None else None,
    }
    # P4: 跨玩法偏差告警 (由 prob_state 自检冲突派生, 纯新增字段, 零数值影响)
    # 严重度: 概率差≥15pp 或 HAD主推≠argmax → high; ≥10pp 或口径/方向冲突 → mid
    _psd = result.get('prob_state')
    if _psd:
        _alerts = []
        for _c in ((_psd.get('self_check') or {}).get('conflicts') or []):
            _t = _c.get('type')
            _pp = _c.get('max_diff_pp') or 0
            if _t == 'HAD_dir_vs_prob_argmax':
                _sev = 'high'
            elif _t in ('HAD_vs_score_wdl_dir', 'HHAD_final_vs_matrix'):
                _sev = 'high' if _pp >= 15 else 'mid'
            else:
                _sev = 'mid'
            _alerts.append({'type': _t, 'severity': _sev, 'detail': _c.get('detail')})
        result['consistency_alerts'] = _alerts
    return result

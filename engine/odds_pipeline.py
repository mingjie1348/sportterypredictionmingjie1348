"""engine.odds_pipeline — 赔率解析与初始概率推导 (P0融合+方向+近况+赔率校准)

从 v215_e2e.py `predict_match` Step 2-5b 迁入，行为完全一致。
包含: 体彩HAD Shin + 500.com欧指 Shin 融合、HAD/HHAD方向确定、
近况指数衰减修正、全局赔率区间偏差校准、赔率变动信号校准。

P2-C/P2-D 防御修复: 市场锚选择链对无效数据 (返还率全零/字段 None/avg_odds
非正值/HAD 缺键) 显式降级到下一锚并落 flag/note, 不再裸崩
(此前 ZeroDivisionError / TypeError / UnboundLocalError / KeyError 靠上游
解析层侥幸挡住)。
"""
from engine.math import shin_method, normalize
from engine.form import exponential_decay_form
from engine.fusion import (infer_goal_line_from_had,
                           infer_goal_line_from_had_detail)
from engine.thresholds import GOAL_LINE_TWO_CAP_ODDS
from engine.odds_calibration import (calibrate_shin_probs, calibrate_global_odds_bias,
                                      calibrate_odds_change_signal)


def _pos(v):
    """赔率有效: 可转 float 且 > 0; 缺失/0/None 一律 False"""
    try:
        return float(v) > 0
    except (TypeError, ValueError):
        return False


def run_odds_pipeline(ctx, *, shin_fn=shin_method, normalize_fn=normalize,
                      form_fn=exponential_decay_form,
                      infer_gl_fn=infer_goal_line_from_had,
                      infer_detail_fn=infer_goal_line_from_had_detail,
                      calibrate_shin_fn=calibrate_shin_probs,
                      calibrate_global_fn=calibrate_global_odds_bias,
                      calibrate_change_fn=calibrate_odds_change_signal,
                      mu=None, upgrades=None,
                      calibration=None, odds_movement_calib=None):
    """赔率解析 + P0初始概率推导。

    ctx 必须包含:
      had, hhad, shuju, ouzhi, init_ouzhi, league, match_num,
      v611_notes, v611_flags

    直接修改 hhad dict (goalLine推断)、v611_notes、v611_flags (in-place)。
    返回 dict 含所有下游所需字段。
    """
    had = ctx['had']; hhad = ctx['hhad']; shuju = ctx['shuju']
    ouzhi = ctx['ouzhi']; init_ouzhi = ctx['init_ouzhi']
    league = ctx['league']; match_num = ctx['match_num']
    v611_notes = ctx['v611_notes']; v611_flags = ctx['v611_flags']

    # Step 2: P0 (体彩 + 500.com融合)
    # HAD 三项任一缺失 → 不参与 P0 融合 (缺失保留 None, 不用 0 兜底)
    _had_ok = bool(had) and all(_pos(had.get(k)) for k in ('h', 'd', 'a'))
    if _had_ok:
        shin_probs = shin_fn([had['h'], had['d'], had['a']])
        shin_probs = calibrate_shin_fn(shin_probs, league, had['h'],
                                       calibration=calibration)
        pw_s, pd_s, pl_s = shin_probs[0], shin_probs[1], shin_probs[2]
    else:
        pw_s = pd_s = pl_s = None

    # 获取500.com欧指
    avg_odds = shuju.get('avg_odds')
    ouzhi_is_rr = ouzhi.get('is_return_rate', False) if ouzhi else True

    # ---- 市场锚选择 (防御版): 任何数据源无效值 → 显式降级到下一锚 ----
    pw5 = pd5 = pl5 = None
    ow = od = ol = None
    _euro_anchor_src = None
    _anchor_set = False

    if avg_odds and isinstance(avg_odds, dict) and all(_pos(avg_odds.get(k)) for k in ('w', 'd', 'l')):
        ow, od, ol = avg_odds['w'], avg_odds['d'], avg_odds['l']
        _euro_anchor_src = 'shuju页平均欧指'
        _anchor_set = True
    elif ouzhi and not ouzhi_is_rr:
        ow = ouzhi.get('latest_w', 2.0)
        od = ouzhi.get('latest_d', 3.2)
        ol = ouzhi.get('latest_l', 3.0)
        if _pos(ow) and _pos(od) and _pos(ol):
            _euro_anchor_src = '500.com欧指API'
            _anchor_set = True
        else:
            ow = od = ol = None  # B4: latest 键存在但值为 None/无效 → 显式降级
    elif ouzhi and ouzhi_is_rr:
        rw_latest = ouzhi.get('latest_w'); rd_latest = ouzhi.get('latest_d'); rl_latest = ouzhi.get('latest_l')
        if _pos(rw_latest) and _pos(rd_latest) and _pos(rl_latest):
            spread = max(rw_latest, rd_latest, rl_latest) - min(rw_latest, rd_latest, rl_latest)
            if spread < 0.05:
                rw = ouzhi.get('init_w'); rd = ouzhi.get('init_d'); rl = ouzhi.get('init_l')
                if not (_pos(rw) and _pos(rd) and _pos(rl)):
                    rw, rd, rl = rw_latest, rd_latest, rl_latest  # init 无效 → 回退即时赔率
            else:
                rw, rd, rl = rw_latest, rd_latest, rl_latest
            rs = rw + rd + rl
            if rs > 1e-9:  # P2-C: 返还率全零/无效 → 不除零, 降级
                pw5, pd5, pl5 = rw / rs, rd / rs, rl / rs
                ow = od = ol = 0
                _euro_anchor_src = '500.com欧指返还率'
                _anchor_set = True
        if not _anchor_set:
            v611_notes.append("⚠️500.com欧指返还率数据无效(全零/字段缺失), 降级回退市场锚")

    if not _anchor_set:
        # 终端兜底: 初赔AJAX → 体彩HAD → 默认锚
        _init_euro = (init_ouzhi or {}).get('avg_instant') or (init_ouzhi or {}).get('avg_initial')
        if _init_euro and len(_init_euro) >= 3 and all(float(x) > 1.0 for x in _init_euro[:3]):
            ow, od, ol = float(_init_euro[0]), float(_init_euro[1]), float(_init_euro[2])
            _euro_anchor_src = '初赔AJAX平均欧指'
            print(f"  [市场锚] HAD未开盘且无500欧指, 回退初赔AJAX: {ow:.2f}/{od:.2f}/{ol:.2f}")
        elif _had_ok:
            ow = float(had['h']); od = float(had['d']); ol = float(had['a'])
            _euro_anchor_src = '体彩HAD直用'
        else:
            ow, od, ol = 2.0, 3.2, 3.0
            _euro_anchor_src = '默认值(⚠️无真实市场锚)'
            v611_flags['market_anchor_degraded'] = True
            if had and not _had_ok:
                v611_notes.append("⚠️HAD赔率不全(缺失字段保留None), 不参与体彩Shin融合, 市场锚退回默认赔率")
            v611_notes.append("⚠️降级预测: HAD未开盘且欧指/初赔全部缺失, 市场源为默认赔率(2.0/3.2/3.0), 概率以模型源为主, 建议开盘后update重算")
            print(f"  [市场锚] ⚠️ {match_num} 无任何真实赔率, 用默认值锚(降级预测)")

    if ow and ow > 0:
        shin_probs5 = shin_fn([ow, od, ol])
        shin_probs5 = calibrate_shin_fn(shin_probs5, league, ow, calibration=calibration)
        pw5, pd5, pl5 = shin_probs5[0], shin_probs5[1], shin_probs5[2]

    if _had_ok:
        p0_w = pw_s * 0.5 + pw5 * 0.5
        p0_d = pd_s * 0.5 + pd5 * 0.5
        p0_l = pl_s * 0.5 + pl5 * 0.5
    else:
        p0_w, p0_d, p0_l = pw5, pd5, pl5

    # Step 3-5: 赔率变化 + 近况
    if init_ouzhi and init_ouzhi.get('change_w') is not None:
        ouzhi_change = init_ouzhi['change_w']
        ouzhi_change_str = f"{'↓' if ouzhi_change < 0 else '↑' if ouzhi_change > 0 else '→'}({abs(ouzhi_change):.2f})"
    else:
        ouzhi_change = ouzhi.get('change_w', 0) if ouzhi else 0
        ouzhi_change_str = f"{'↓' if ouzhi_change < 0 else '↑' if ouzhi_change > 0 else '→'}({abs(ouzhi_change):.2f})" if ouzhi else 'N/A'

    home_form = shuju.get('form_home', '')
    away_form = shuju.get('form_away', '')

    # HAD方向 (B1: 三键齐全判定 + .get, 缺键不再 KeyError)
    if had and all(k in had for k in ('h', 'd', 'a')):
        _valid_had = [x for x in (had.get('h'), had.get('d'), had.get('a')) if _pos(x)]
        if len(_valid_had) == 3:
            had_list = [had['h'], had['d'], had['a']]
            had_min_idx = had_list.index(min(had_list))
        else:
            had_list = [ow, od, ol]
            had_min_idx = had_list.index(min(had_list))
    elif ouzhi and ouzhi_is_rr and pw5 is not None:
        had_list = [pw5, pd5, pl5]
        had_min_idx = had_list.index(max(had_list))
    else:
        had_list = [ow, od, ol]
        had_min_idx = had_list.index(min(had_list))

    # 让球盘: goalLine 缺失(None)时先尝试从 HAD 反推;
    # 真实 0(平手盘)是有效盘口, 不触发反推; 反推失败保持 None → 下游显式跳过 HHAD
    handicap = hhad.get('goalLine') if hhad else None
    if handicap is None and _had_ok:
        if infer_gl_fn is infer_goal_line_from_had:
            _inf = infer_detail_fn(had)
        else:
            # 外部注入的自定义反推函数: 只有最终值, 无过程元数据
            _d = infer_gl_fn(had)
            _inf = {'raw': _d, 'goal_line': _d, 'capped': False,
                    'reason': 'custom_fn'}
        _raw = _inf.get('raw')
        _gl = _inf.get('goal_line')
        if _gl is not None:
            handicap = float(_gl)
            if hhad is not None:
                hhad['goalLine'] = handicap
                hhad['goalLine_inferred'] = True
                hhad['goalLine_inferred_raw'] = _raw
                hhad['goalLine_inferred_capped'] = bool(_inf.get('capped'))
                hhad['goalLine_inferred_reason'] = _inf.get('reason')
            if _inf.get('capped'):
                print(f"  [HHAD] goalLine缺失, 反推={_raw:+d} → 封顶为 {_gl:+d} "
                      f"(触发侧赔率≥{GOAL_LINE_TWO_CAP_ODDS:.2f}, 历史一致率仅~2%~18%) "
                      f"[{_inf.get('reason')}]")
            else:
                print(f"  [HHAD] goalLine缺失, 反推={_gl:+d} "
                      f"(inferred, {_inf.get('reason')})")
            v611_notes.append(
                f"HHAD盘口反推: {_raw:+d}→{_gl:+d}"
                + ("(封顶)" if _inf.get('capped') else "")
                + f" [{_inf.get('reason')}]")
        else:
            _raw_txt = (f"{_raw:+d}" if _raw else "0") if isinstance(_raw, int) else "失败"
            print(f"  [HHAD] goalLine缺失, 反推={_raw_txt} "
                  f"({_inf.get('reason')}) → handicap=None, 跳过HHAD市场")
            v611_notes.append(f"HHAD盘口反推跳过: {_inf.get('reason')}")
    elif handicap is None:
        print("  [HHAD] goalLine缺失且HAD赔率不全无法反推 → handicap=None, 跳过HHAD市场")

    if had and all(k in had for k in ('h', 'd', 'a')):
        _sel_odds = had_list[had_min_idx]
        odds = round(float(_sel_odds), 2) if _pos(_sel_odds) else None
    elif ouzhi and ouzhi_is_rr and pw5 is not None:
        odds = round(1 / max(pw5, pd5, pl5), 2)
    else:
        odds = round(had_list[had_min_idx], 2)

    # Step 5: 近况修正
    home_form_cache = form_fn(home_form, decay_rate=0.15, mu=mu, upgrades=upgrades) if home_form else None
    away_form_cache = form_fn(away_form, decay_rate=0.15, mu=mu, upgrades=upgrades) if away_form else None

    form_adj_w = form_adj_l = 0
    if home_form_cache:
        h_wr, h_lr, _ = home_form_cache
        form_adj_w = (h_wr - 0.5) * 0.06
        form_adj_l = (h_lr - 0.5) * 0.06
    if away_form_cache:
        a_wr, a_lr, _ = away_form_cache
        form_adj_l += (a_wr - 0.5) * 0.06
        form_adj_w += (a_lr - 0.5) * 0.06

    p0_w += form_adj_w
    p0_d += 0
    p0_l += form_adj_l
    p0_w, p0_d, p0_l = normalize_fn(p0_w, p0_d, p0_l)

    # Step 5a: 全局赔率区间偏差校准
    # 缺失保留 None (不补 0): 无 HAD 主赔时退回 500 欧指, 仍缺则跳过该步校准
    _home_odds_for_cal = (had or {}).get('h')
    if not _home_odds_for_cal:
        _home_odds_for_cal = ow if _pos(ow) else None
    if _home_odds_for_cal and _home_odds_for_cal > 1:
        _cal = calibrate_global_fn([p0_w, p0_d, p0_l], _home_odds_for_cal,
                                   calibration=calibration)
        p0_w, p0_d, p0_l = _cal[0], _cal[1], _cal[2]

    # Step 5b: 赔率变动信号校准
    _init_h_odds = None
    _final_h_odds = None
    if init_ouzhi and init_ouzhi.get('avg_initial') and init_ouzhi.get('avg_instant'):
        _init_h_odds = init_ouzhi['avg_initial'][0]
        _final_h_odds = init_ouzhi['avg_instant'][0]
    elif ouzhi and not ouzhi_is_rr:
        _init_h_odds = ouzhi.get('init_w')
        _final_h_odds = ouzhi.get('latest_w')
    if _init_h_odds and _final_h_odds:
        _cal = calibrate_change_fn([p0_w, p0_d, p0_l], _init_h_odds, _final_h_odds,
                                   league=league, home_odds=_home_odds_for_cal,
                                   calibration=calibration,
                                   odds_movement_calib=odds_movement_calib)
        p0_w, p0_d, p0_l = _cal[0], _cal[1], _cal[2]

    p0_w, p0_d, p0_l = normalize_fn(p0_w, p0_d, p0_l)
    p1_w, p1_d, p1_l = p0_w, p0_d, p0_l

    return {
        'p1_w': p1_w, 'p1_d': p1_d, 'p1_l': p1_l,
        'had_min_idx': had_min_idx, 'handicap': handicap, 'odds': odds,
        'ow': ow, 'od': od, 'ol': ol,
        'pw5': pw5, 'pd5': pd5, 'pl5': pl5,
        'avg_odds': avg_odds, 'ouzhi_is_rr': ouzhi_is_rr,
        'ouzhi_change_str': ouzhi_change_str, '_euro_anchor_src': _euro_anchor_src,
        'home_form': home_form, 'away_form': away_form,
        'home_form_cache': home_form_cache, 'away_form_cache': away_form_cache,
    }

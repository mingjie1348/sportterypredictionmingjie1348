"""engine.confidence — 置信度与星级计算

从 v215_e2e.py `predict_match` 置信度段迁入，行为完全一致。
所有输入通过 ctx 字典传入，所有输出通过返回字典 + notes/flags 返回。

星级口径: 本模块输出即生产落库口径 pre_swot (SWOT 融合前)。
v215_e2e 在 Phase 5 SWOT 之前调用并把结果写入 pred_snapshots /
star_snapshots; SWOT 融合只会改写预测文件里的 HAD.conf (原值存 conf_old),
不会回头改这里的星级。下游消费方读 star 时必须确认库内 stars_caliber。
"""
from engine.formatting import format_stars, normalize_odds
from engine.math import implied_probs_devig
from engine.fusion import match_difficulty_score
from engine.thresholds import STRONG_DISAGREEMENT_PP
from engine.accuracy_improvements import (
    AWAY_FAV_P_MIN, AWAY_FAV_ODDS_MAX, AWAY_FAV_STAR_CAP,
    league_risk_cap, draw_difficulty_discount,
)


def calibrate_hit_rate(p):
    """HAD 模型概率 → 校准命中率 (单调恒等映射)

    原实现在 p>=0.60 乘 0.66 (p<0.40 乘 1.30), 造成星级非单调:
    p=0.58→4.5★ / p=0.60→3.5★ / p=0.75→3.5★, 高概率腿在选场时反而被降级。

    historical_odds.db 15,927 场 (2023-01~2026-11) 收盘赔率实测 HAD 分档命中:
      p∈[0.50,0.55) 47.7% / [0.55,0.60) 52.2% / [0.60,0.65) 55.2%
      / [0.65,0.70) 62.2% / [0.70,0.75) 69.3% / [0.80,0.85) 78.2%,
      单调递增, 不存在 p>=0.60 跳水。
    verify_history 156 场生产概率实测同向: [0.65,0.70) 72.7% / [0.70,0.80) 72.2%
      / >=0.80 90.0%。

    日度选场 (按星级取 top-k) holdout 实测 现状→恒等:
      2026 top1 62.25%→76.49% / top3 64.06%→70.18%
      2025 top1 68.22%→74.05% / top3 62.30%→71.20%
      2024 top1 63.34%→70.97% / top3 62.40%→66.43%
    恒等映射与保序拟合表并列最优, 取恒等以避免过拟合。
    复现: python scripts/backtest_confidence_map.py
    """
    return max(0.0, min(1.0, p))


def calibrate_hhad_hit_rate(p):
    """HHAD 概率 → 校准命中率 (与 HAD 分开, 2026-11-17)

    HAD 曲线(p>=0.60 ×0.66 重罚, p<0.40 ×1.30 放大)不适用于 HHAD:
    hhad_snapshots 1,112 场实测 HHAD 近似无偏 —— 0.35-0.40 档 36.5%、
    0.45-0.50 档 50.5%、0.55-0.60 档 59.7%、0.60-0.65 档 67.7%。
    套用 HAD 曲线会让低档虚高 13pp、高档低估 27pp, 星级两端同时失真。
    三段近似恒等(仅高概率段轻微上调), Brier 0.2533→0.2405, ECE 0.0489→0.0266。

    V8 平滑修复 (2027-01-01): 原实现 p=0.60 处跳变 +3.6pp (0.5999→×1.00 vs
    0.60→×1.06), 边界样本星级对概率的微小漂移不连续。改为连续分段线性:
    f(0.40)=0.38 与低端连续, f(0.60)=0.636 与高端连续, 中段单调内插;
    端点行为与原实现一致, 全域单调。
    """
    if p >= 0.60:
        return min(0.95, p * 1.06)
    if p >= 0.40:
        # 连续过渡段: 0.40→0.38 (低端 0.95p 连续), 0.60→0.636 (高端 1.06p 连续)
        return 0.38 + (p - 0.40) * ((0.636 - 0.38) / 0.20)
    return max(0.0, p * 0.95)


def hit_rate_to_score(p_cal):
    """校准命中率 → 星级分档 (越高越稳, 单调可解读)

    5★≥65%(极稳) 4.5★≥58% 4★≥52% 3.5★≥38% 2.5★≥33% 2★≥28% 1.5★≥24% 1★<24%

    原 3★≥38% / 3.5★≥45% 两档合并为 3.5★≥38%: verify_history 148 场实测
    3.0★ 档 60.0%(n=25) 与 3.5★ 档 53.8%(n=65) 无区分度且排序相反, 合并后
    单档实际命中 56.6%(n=90), 仍高于原 3.5★ 设计门槛 45%。
    3★ 不出现在基础分档中, 由难度/赔率/热度等封顶逻辑(≤3.0)产生;
    ½ (0.5★) 同样不是基础分档, 由 HHAD 低概率门槛 (<0.35) 等封顶产生,
    属合法词表值 (见 domain.enums.ConfidenceLevel.HALF)。
    """
    if p_cal >= 0.65:
        return 5.0
    if p_cal >= 0.58:
        return 4.5
    if p_cal >= 0.52:
        return 4.0
    if p_cal >= 0.38:
        return 3.5
    if p_cal >= 0.33:
        return 2.5
    if p_cal >= 0.28:
        return 2.0
    if p_cal >= 0.24:
        return 1.5
    return 1.0


def compute_confidence(ctx, feedback_fn=None, mu=None, upgrades=None, upg_params=None):
    """置信度与星级计算

    ctx 必须包含:
      had_probs, hhad_final_probs, had_min_idx, hhad_final_idx,
      dq, _xg_is_proxy, _xg_data, _xg_home, _xg_away,
      scores, model_agreement, hhad, had_dir, hhad_dir, odds, hhad_odds_val,
      bookmaker_intent, cup_leg_penalty_info, sp

    返回 dict:
      had_conf_score, hhad_conf_score, had_conf, hhad_conf,
      had_delta, hhad_delta, had_hit_rate, hhad_hit_rate,
      had_poisson_consistent, consistency_note, difficulty, golden_hit,
      historical_feedback, notes, flags
    """
    # --- 绑定输入 ---
    had_probs = ctx['had_probs']
    hhad_final_probs = ctx['hhad_final_probs']
    had_min_idx = ctx['had_min_idx']
    hhad_final_idx = ctx['hhad_final_idx']
    dq = ctx['dq']
    _xg_is_proxy = ctx['_xg_is_proxy']
    _xg_data = ctx['_xg_data']
    _xg_home = ctx['_xg_home']
    _xg_away = ctx['_xg_away']
    scores = ctx['scores']
    model_agreement = ctx['model_agreement']
    had_dir = ctx['had_dir']
    hhad_dir = ctx['hhad_dir']
    odds = normalize_odds(ctx['odds'])
    hhad_odds_val = normalize_odds(ctx['hhad_odds_val'])
    bookmaker_intent = ctx['bookmaker_intent']
    cup_leg_penalty_info = ctx['cup_leg_penalty_info']
    sp = ctx['sp']

    notes = []
    flags = {}

    had_spread = sorted(had_probs, reverse=True)
    had_delta = had_spread[0] - had_spread[1]
    had_hit_rate = calibrate_hit_rate(had_probs[had_min_idx])
    had_conf_score = hit_rate_to_score(had_hit_rate)

    # Ultra 8.0: 平局风险惩罚 — 预测"胜/负"但平局概率>25%时置信度封顶★★★★
    if had_probs[1] > 0.25 and had_min_idx != 1:
        had_conf_score = min(had_conf_score, 4.0)

    # HHAD 可选: 盘口缺失时上游已显式跳过 (hhad_final_probs=None),
    # 这里所有 HHAD 调整一律跳过, 不参与星级/一致性判定
    _hhad_ok = bool(hhad_final_probs) and hhad_final_idx is not None
    if _hhad_ok:
        hhad_spread = sorted(hhad_final_probs, reverse=True)
        hhad_delta = hhad_spread[0] - hhad_spread[1]
        hhad_hit_rate = calibrate_hhad_hit_rate(hhad_final_probs[hhad_final_idx])
        hhad_conf_score = hit_rate_to_score(hhad_hit_rate)
    else:
        hhad_spread = []
        hhad_delta = None
        hhad_hit_rate = None
        hhad_conf_score = None

    def _hhad_step(delta=0.0, floor=None, cap=None):
        """HHAD 星级调整 (缺失时保持 None, 不参与任何数值计算)"""
        if hhad_conf_score is None:
            return None
        s = hhad_conf_score + delta
        if floor is not None:
            s = max(floor, s)
        if cap is not None:
            s = min(cap, s)
        return s

    # 数据质量调节
    # V1 修复 (2027-01-01): 原实现只封 HAD≤3.0, HHAD 漏封 — 实测 dq=45 时
    # HAD 3.0★ / HHAD 4.0★, 低质量场次的 HHAD 腿仍进高星候选, 违背
    # "DQ 低降置信"设计意图。现 HHAD 同步封顶 3.0。
    if dq['score'] < 50:
        had_conf_score = max(1.0, had_conf_score - 0.5)
        hhad_conf_score = _hhad_step(-0.5, floor=1.0, cap=3.0)
        had_conf_score = min(had_conf_score, 3.0)

    # Ultra 7.6 (P12): proxy xG 置信度封顶★★★★
    if _xg_is_proxy:
        had_conf_score = min(had_conf_score, 4.0)
        hhad_conf_score = _hhad_step(cap=4.0)

    # Ultra 8.0: 联赛专项置信度封顶
    _league_name = sp.get('league', '')
    if _league_name == '韩职':
        had_conf_score = min(had_conf_score, 3.0)
        hhad_conf_score = _hhad_step(cap=3.0)
    if _league_name in ('欧冠', '欧罗巴'):
        hhad_conf_score = _hhad_step(cap=3.5)

    # Ultra 8.0: xG 交叉验证质量加星
    if _xg_data and _xg_data['cv_quality_avg'] >= 0.45:
        had_conf_score = min(5.0, had_conf_score + 0.5)
        hhad_conf_score = _hhad_step(0.5, cap=5.0)

    # HAD-Poisson一致性验证
    #   诊断: 记录该规则前后的分数 (不改判定/不改分数)
    _had_score_pre_poisson = had_conf_score
    poisson_wdl = [v / 100 for v in scores['poisson_wdl']]
    poisson_had_idx = poisson_wdl.index(max(poisson_wdl))
    had_poisson_consistent = (had_min_idx == poisson_had_idx)
    if not had_poisson_consistent:
        had_conf_score = max(1.0, had_conf_score - 0.5)
    _had_score_post_poisson = had_conf_score

    # Ultra 3.0: 模型一致性降星
    if model_agreement < 0.5:
        had_conf_score = max(1.0, had_conf_score - 0.5)

    # HAD-HHAD一致性验证
    hhad_has_data = _hhad_ok
    consistency_note = ""
    if hhad_has_data:
        if had_min_idx == hhad_final_idx:
            consistency_note = f"HAD({had_dir})=HHAD({hhad_dir})一致"
        elif (had_min_idx == 0 and hhad_final_idx == 2) or (had_min_idx == 2 and hhad_final_idx == 0):
            consistency_note = f"HAD({had_dir})≠HHAD({hhad_dir})弱一致(险胜)"
            had_conf_score = max(1.0, had_conf_score - 0.5)
        else:
            consistency_note = f"HAD({had_dir})≠HHAD({hhad_dir})分歧"
            had_conf_score = max(1.0, had_conf_score - 0.5)
    else:
        consistency_note = "HHAD未开盘"

    # Ultra 3.0: 比赛可预测性评分 (改进5: 高平局概率场下调难度分, 反映平局侵蚀可预测性)
    difficulty = match_difficulty_score(had_probs, poisson_wdl, dq.get('score'),
                                        model_agreement, notes=notes)
    difficulty = draw_difficulty_discount(difficulty, had_probs)

    # Ultra 6.0: 历史规律反馈
    historical_feedback = None
    if feedback_fn is not None:
        try:
            historical_feedback = feedback_fn(
                league=sp.get('league', ''),
                had_dir=had_dir,
                conf_score=had_conf_score,
                odds=odds,
            )
        except Exception:
            historical_feedback = None

    # 根据历史反馈调整置信度 (B-P0-5: 概率判定 + 每场总扣星上限)
    if historical_feedback:
        from engine.feedback_rules import evaluate_feedback_triggers
        _fb = evaluate_feedback_triggers(historical_feedback)
        _penalty = _fb.get('penalty', 0.0)
        if _penalty > 0:
            had_conf_score = max(1.0, had_conf_score - _penalty)
            hhad_conf_score = _hhad_step(-_penalty, floor=1.0)
            notes.append(f"[历史反馈] 触发{','.join(_fb['triggers'])} "
                         f"合计-{_penalty}★")
        if _fb.get('cap_score') is not None:
            had_conf_score = min(had_conf_score, _fb['cap_score'])
            hhad_conf_score = _hhad_step(cap=_fb['cap_score'])
            notes.append(f"[历史反馈] 高置信命中率极低, 硬封顶"
                         f"{format_stars(_fb['cap_score'])}")

    # Ultra 7.7: xG超额表现回归风险
    if _xg_home and _xg_home.get('overperformance', 0) > 0.5:
        had_conf_score = max(1.0, had_conf_score - 0.5)
        hhad_conf_score = _hhad_step(-0.5, floor=1.0)
        notes.append(f"[xG回归] 主队超额{_xg_home['overperformance']:+.2f}>+0.5, 置信度-0.5★")
    if _xg_away and _xg_away.get('overperformance', 0) > 0.5:
        had_conf_score = max(1.0, had_conf_score - 0.5)
        hhad_conf_score = _hhad_step(-0.5, floor=1.0)
        notes.append(f"[xG回归] 客队超额{_xg_away['overperformance']:+.2f}>+0.5, 置信度-0.5★")

    # Ultra 13.12: 庄家意图联动置信度
    if bookmaker_intent and bookmaker_intent.get('conf_delta'):
        _bk_cd = bookmaker_intent['conf_delta']
        if _bk_cd > 0:
            had_conf_score = min(5.0, had_conf_score + _bk_cd)
            hhad_conf_score = _hhad_step(_bk_cd, cap=5.0)
        else:
            had_conf_score = max(1.0, had_conf_score + _bk_cd)
            hhad_conf_score = _hhad_step(_bk_cd, floor=1.0)
        notes.append(f"[庄家意图·{bookmaker_intent['tier_label']}] "
                      f"{bookmaker_intent['note']} → 置信度{_bk_cd:+.1f}★")
        if bookmaker_intent['tier'] in ('strong_confirm', 'caution', 'fade'):
            flags['bookmaker_intent'] = True

    # Ultra 7.4: 杯赛首回合大比分惩罚
    if cup_leg_penalty_info and cup_leg_penalty_info.get('applied'):
        conf_cap = cup_leg_penalty_info.get('conf_cap', 4.0)
        if had_conf_score > conf_cap:
            had_conf_score = conf_cap
        if hhad_conf_score is not None and hhad_conf_score > conf_cap:
            hhad_conf_score = conf_cap

    # Ultra 7.5: 高难度比赛置信度封顶
    if difficulty < 30:
        had_conf_score = min(had_conf_score, 3.0)
        hhad_conf_score = _hhad_step(cap=3.0)
    elif difficulty < 40:
        had_conf_score = min(had_conf_score, 3.5)
        hhad_conf_score = _hhad_step(cap=3.5)

    # Ultra 11.6: 高赔价值陷阱降置信 (与低赔热度惩罚互斥)
    if odds and odds > 2.5:
        _hc_odds_cap = 2.5 if odds <= 3.0 else 2.0
        had_conf_score = min(had_conf_score, _hc_odds_cap)
        notes.append(f"[回归] 高赔{odds:.2f}>2.5价值陷阱(命中率16.7%), 置信度封顶{format_stars(_hc_odds_cap)}")

    # 深度因子热度护栏 —— 统一「基于加星前分数判定封顶」
    # 封顶条件一律基于加星前的分数判定 (_pre_factor), 避免黄金窗口把 3.5★
    # 推过 4.0★ 阈值反而触发更重的 2.5★ 热量陷阱 (加星反降星);
    # 加码后再统一受 _had_cap 约束, 不得突破任何热度封顶。
    _pre_factor = had_conf_score
    _had_cap = 5.0

    # ① 热量陷阱降权 (≥4.0★ 需在通用热度惩罚前判定, 否则永不可达)
    if _pre_factor >= 4.0 and odds and odds < 1.8:
        _had_cap = min(_had_cap, 2.5)
        notes.append(f"[因子] 高置信≥4★+低赔{odds:.2f}<1.8热量陷阱(命中29%), 置信度封顶★★½")

    # Ultra 11.7: 高置信热度惩罚 (扣星前保存原星级, 避免日志反推失真)
    if _pre_factor >= 3.5 and odds and odds <= 2.0:
        had_conf_score = min(had_conf_score - 0.5, 3.0)
        _had_cap = min(_had_cap, 3.0)
        notes.append(f"[回归] 高置信{format_stars(_pre_factor)}低赔热门{odds:.2f}热度惩罚, 封顶★★★")

    # Ultra 11.9: 强化热度惩罚
    if odds and odds <= 1.5 and _xg_home and _xg_home.get('overperformance', 0) > 0.3:
        had_conf_score = min(had_conf_score, 2.0)
        _had_cap = min(_had_cap, 2.0)
        notes.append(f"[回归] 低赔热门{odds:.2f}≤1.5+主队xG超额{_xg_home['overperformance']:+.2f}>+0.3热度陷阱, 置信度封顶★★, 提示反向风险")

    # ③ 黄金窗口加码: 只加星, 不突破上述封顶
    golden_hit = False
    if had_dir == '负' and odds and odds < 1.5:
        had_conf_score = min(had_conf_score + 0.5, _had_cap)
        golden_hit = True
        notes.append(f"[因子] HAD负+低赔{odds:.2f}<1.5黄金窗口(100%命中), 置信度+0.5★")
    if hhad_has_data and hhad_final_idx == 2 and hhad_odds_val and hhad_odds_val < 1.5:
        hhad_conf_score = _hhad_step(0.5, cap=5.0)
        notes.append(f"[因子] HHAD让负+低赔{hhad_odds_val:.2f}<1.5黄金窗口(75%命中), 置信度+0.5★")
    had_conf_score = min(had_conf_score, _had_cap)

    # 升级10: 置信度 ECE 校准封顶
    if mu and upgrades and upgrades.get('conf_ece') and upg_params and upg_params.get('conf_calibrator'):
        try:
            _delta = had_probs[had_min_idx] - max(
                p for i, p in enumerate(had_probs) if i != had_min_idx)
            _exp_hit = mu.calibrated_confidence(_delta, upg_params['conf_calibrator'])
            if _exp_hit is not None:
                _ece_cap = (5.0 if _exp_hit >= 0.65 else
                            4.5 if _exp_hit >= 0.58 else
                            4.0 if _exp_hit >= 0.50 else
                            3.5 if _exp_hit >= 0.42 else 3.0)
                if had_conf_score > _ece_cap:
                    had_conf_score = _ece_cap
                    notes.append(
                        f"[ECE] Δ={_delta:.2f}→期望命中{_exp_hit:.0%}, 置信度封顶{format_stars(_ece_cap)}")
        except Exception as _ece_err:
            # V7 修复 (2027-01-01): 原为静默 pass, ECE 封顶失败无痕。
            # 记 flag 供落库审计; notes 提示不改变星级判定。
            flags['ece_cap_failed'] = True
            notes.append(f"[ECE] 校准封顶失败(已跳过): {_ece_err}")

    # 星级升级: ★★★★½ 硬护栏 — verify_history 实测 4 场 0 命中, 且多为
    # 低档概率经 +0.5 加星推上来的。顶档必须同时满足三条硬条件, 否则封顶 ★★★★:
    #   赔率 ≤2.20 / |模型p−市场隐含p|≤5pp / 数据质量 ≥80
    # V4 修复 (2027-01-01): 市场隐含概率改用三腿去水口径 (implied_probs_devig,
    # 与 intent.py/跨市场信号同源)。原裸 1/odds 含水位, 实测对热门方向虚高
    # 1.3-1.9pp (占 5pp 阈值 25-40%), 顶档被系统性收紧误伤 (保守向)。
    # 三腿赔率不可用时退回选择方向裸 1/odds (口径偏保守, 不阻塞护栏)。
    if had_conf_score >= 4.5:
        _mkt_p = None
        _had_mkt = ctx.get('had')
        if isinstance(_had_mkt, dict):
            _imp_devig = implied_probs_devig(
                [_had_mkt.get('h'), _had_mkt.get('d'), _had_mkt.get('a')])
            if _imp_devig is not None:
                _mkt_p = _imp_devig[had_min_idx]
        if _mkt_p is None:
            _mkt_p = (1.0 / odds) if (odds and odds > 1.0) else None
        _div_pp = (abs(had_probs[had_min_idx] - _mkt_p) * 100
                   if _mkt_p is not None else None)
        _guard_ok = (odds is not None and 1.0 < odds <= 2.20
                     and _div_pp is not None and _div_pp <= STRONG_DISAGREEMENT_PP
                     and dq['score'] >= 80)
        if not _guard_ok:
            had_conf_score = 4.0
            notes.append(
                f"[星级护栏] 顶档★★★★½需 赔率≤2.20(实际{odds}) · 模型-市场分歧"
                f"≤{STRONG_DISAGREEMENT_PP:.0f}pp"
                f"(实际{'—' if _div_pp is None else f'{_div_pp:.1f}pp'}) · 数据质量≥80"
                f"(实际{dq['score']}), 封顶★★★★")

    # HHAD 置信门槛 (2026-11-17): 三选一最大概率 <0.40 时实测命中 28.6%(n=35)、
    # <0.35 低于随机基线 33.3%; ≥0.40 的 113 场命中 44.2%。低概率档不再让 HHAD
    # 充当高星腿: <0.35 封顶★½(低于 MIN_STAR, 不入串关/单关候选), <0.40 封顶★★。
    _hhad_pmax = max(hhad_final_probs) if _hhad_ok else None
    if _hhad_pmax is not None and _hhad_pmax < 0.35:
        hhad_conf_score = _hhad_step(cap=1.5)
        notes.append(f"[HHAD门槛] 最大概率{_hhad_pmax:.1%}<35%(实测命中低于随机), 置信度封顶★½")
    elif _hhad_pmax is not None and _hhad_pmax < 0.40:
        hhad_conf_score = _hhad_step(cap=2.0)
        notes.append(f"[HHAD门槛] 最大概率{_hhad_pmax:.1%}<40%(实测命中28.6%), 置信度封顶★★")

    # 改进2: 客队强队低赔高置信封顶 4.0★ (实测 0.7-0.8 档命中仅 57.4%, 客队强队翻车集中)
    if (had_dir == '负' and had_probs[2] >= AWAY_FAV_P_MIN
            and odds and 1.0 < odds < AWAY_FAV_ODDS_MAX
            and had_conf_score > AWAY_FAV_STAR_CAP):
        had_conf_score = AWAY_FAV_STAR_CAP
        notes.append(f"[高置信收口] 客队强队负概率{had_probs[2]:.1%}+赔率{odds:.2f}, 星级封顶★★★★")

    # 改进5: 联赛分层风险封顶 (英超/英冠/法甲/日职等负ROI聚集区)
    had_conf_score, _lg_cap_on = league_risk_cap(_league_name, had_conf_score)
    if _lg_cap_on:
        notes.append(f"[联赛分层] {_league_name}为历史负ROI聚集区, 星级风险封顶{format_stars(had_conf_score)}")

    had_conf = format_stars(had_conf_score)
    hhad_conf = format_stars(hhad_conf_score) if hhad_conf_score is not None else None

    return {
        'had_conf_score': had_conf_score,
        'hhad_conf_score': hhad_conf_score,
        'had_conf': had_conf,
        'hhad_conf': hhad_conf,
        'had_delta': had_delta,
        'hhad_delta': hhad_delta,
        'had_hit_rate': had_hit_rate,
        'hhad_hit_rate': hhad_hit_rate,
        'had_poisson_consistent': had_poisson_consistent,
        'poisson_had_idx': poisson_had_idx,
        # A/B 诊断: 该规则扣星前/后的分数 (只读, 供 predict 用旧网格模拟对比)
        'had_score_pre_poisson': _had_score_pre_poisson,
        'had_score_post_poisson': _had_score_post_poisson,
        'consistency_note': consistency_note,
        'difficulty': difficulty,
        'golden_hit': golden_hit,
        'historical_feedback': historical_feedback,
        'notes': notes,
        'flags': flags,
    }

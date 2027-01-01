"""engine.advanced_calibration — 六大高级标定（半全场/休息/球队偏差/跨市场/状态/H2H）

从 v215_e2e.py 迁入，行为完全一致。
所有运行时依赖（标定参数、休息天数查询、联赛参数、近况评分、H2H 查询）通过参数注入。
"""
from __future__ import annotations

import math

from .math import implied_probs_devig
from .odds import odds_bin as _default_odds_bin

# ===== 校准因子应用门槛 (生成端 recalibrate_model.py 共用同一口径) =====
# 1) 生成文件时总样本不足 MIN_CALIB_TOTAL_SAMPLES: 所有非零因子停用 (因子=1.0, 只留诊断)
# 2) 单桶需同时满足 n >= MIN_CALIB_BUCKET_N 且偏差 95%CI 不跨 0, 才允许非零因子
MIN_CALIB_TOTAL_SAMPLES = 1000
MIN_CALIB_BUCKET_N = 30
MIN_CALIB_BIAS_PP = 2.0
_CALIB_CI_Z = 1.96

CONF_BINS = [(0.0, 0.25, '0-25%'), (0.25, 0.35, '25-35%'),
             (0.35, 0.45, '35-45%'), (0.45, 0.55, '45-55%'),
             (0.55, 0.65, '55-65%'), (0.65, 0.75, '65-75%'),
             (0.75, 0.85, '75-85%'), (0.85, 1.01, '85-100%')]


def wilson_ci(k, n, z=_CALIB_CI_Z):
    """二项比例 Wilson 95% 置信区间; n<=0 返回 (None, None)。"""
    if not n or n <= 0:
        return None, None
    p = k / n
    d = 1 + z * z / n
    center = (p + z * z / (2 * n)) / d
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return max(0.0, center - half), min(1.0, center + half)


def calib_schema_version(model_calib):
    """校准参数 schema 版本（B10: 生产与候选统一 gated.v2 门控口径）。

    - gated.v2: 含 gates.total_samples（生产与候选均已对齐；生产 331<1000 受控冻结）
    - legacy.v1: 仅兼容无 gates 的历史静态表，保留全桶停用分支
    - unknown: 无法识别
    """
    if not isinstance(model_calib, dict):
        return 'unknown'
    gates = model_calib.get('gates') or {}
    if isinstance(gates, dict) and gates.get('total_samples') is not None:
        return 'gated.v2'
    if isinstance(model_calib.get('probability_correction'), dict):
        return 'legacy.v1'
    return 'unknown'


def calib_total_samples(model_calib):
    """有效样本总量; 缺失返回 None (不估算)。

    统一口径: gates.total_samples → drift_recalibration.samples_total → None。
    生产与候选均通过 gates.total_samples 暴露当前验证规模 (331<1000 冻结)，
    legacy.v1 历史静态表回退 None 并全桶停用。
    """
    if not isinstance(model_calib, dict):
        return None
    n = (model_calib.get('gates') or {}).get('total_samples')
    if n is None:
        n = (model_calib.get('drift_recalibration') or {}).get('samples_total')
    try:
        return int(n) if n is not None else None
    except (TypeError, ValueError):
        return None


def calib_gates(model_calib):
    """从 model_calibration.json.gates 读取门槛 (配置单一真源)。

    缺失字段回退模块默认常量; 运行时不再用硬编码常量覆盖配置。
    """
    gates = {}
    if isinstance(model_calib, dict) and isinstance(model_calib.get('gates'), dict):
        gates = model_calib['gates']

    def _num(key, default, cast):
        try:
            val = gates.get(key)
            return cast(val) if val is not None else default
        except (TypeError, ValueError):
            return default

    return {
        'min_total_samples': _num('min_total_samples', MIN_CALIB_TOTAL_SAMPLES, int),
        'min_bucket_n': _num('min_bucket_n', MIN_CALIB_BUCKET_N, int),
        'min_bias_pp': _num('min_bias_pp', MIN_CALIB_BIAS_PP, float),
        'require_ci_excludes_zero': bool(gates.get('require_ci_excludes_zero', True)),
        'total_ok': gates.get('total_ok', True),
    }


def calib_gate(entry, total_samples, *, schema_version=None, gates=None):
    """校准因子应用门槛。返回 (是否应用, 停用原因)。

    缺失字段一律视为不满足 (缺失不估算); 原因文本仅用于诊断输出。
    gates 为 calib_gates(model_calib) 的产物; 未传时回退默认常量。
    """
    gates = gates or {}
    min_total = int(gates.get('min_total_samples', MIN_CALIB_TOTAL_SAMPLES))
    min_bucket = int(gates.get('min_bucket_n', MIN_CALIB_BUCKET_N))
    min_bias = float(gates.get('min_bias_pp', MIN_CALIB_BIAS_PP))
    if schema_version == 'legacy.v1':
        return False, 'legacy.v1 历史标定表缺门控字段, 全桶停用'
    if not entry:
        return False, '该桶无条目'
    if total_samples is None:
        return False, '缺少总样本数, 无法校验门槛'
    if total_samples < min_total:
        return False, f'总样本{total_samples}<门槛{min_total}'
    if gates.get('total_ok') is False:
        return False, '配置 gates.total_ok=false (总样本未达门槛, 受控冻结)'
    if entry.get('applied') is False:
        return False, str(entry.get('gate_reason') or '生成端已标记停用')
    n = entry.get('n')
    if n is None or n < min_bucket:
        return False, f'桶样本{n}<门槛{min_bucket}'
    lo, hi = entry.get('ci95_low_pp'), entry.get('ci95_high_pp')
    if gates.get('require_ci_excludes_zero', True):
        if lo is None or hi is None:
            return False, '缺少偏差95%CI'
        if lo <= 0 <= hi:
            return False, f'偏差95%CI[{lo:+.1f},{hi:+.1f}]pp跨0'
    bias = entry.get('bias_pp')
    if bias is None or abs(bias) <= min_bias:
        return False, f'偏差{bias}pp未超{min_bias}pp'
    return True, None


def apply_model_calibration(probs, selected_idx, model_calib):
    """按实际主推方向的概率分桶应用残差校准, 返回 (概率, 诊断)。

    修正口径: 以 bias_pp (实际命中率 - 标称概率) 为唯一真源, 修正量=0.5*bias_pp;
    probability_correction.correction_factor 为历史混用分母产物, 运行时不再消费。
    门槛读取配置 gates (配置单一真源), 并校验 gates.total_ok。
    """
    if not model_calib:
        return list(probs), ['校准跳过[模型校准]: 无模型标定参数']
    mc = model_calib.get('probability_correction', {})
    if not mc:
        return list(probs), ['校准跳过[模型校准]: 缺 probability_correction']
    if selected_idx not in (0, 1, 2):
        selected_idx = max(range(3), key=lambda i: probs[i])
    conf = probs[selected_idx]
    bin_label = next((lbl for lo, hi, lbl in CONF_BINS if lo <= conf < hi), None)
    if not bin_label or bin_label not in mc:
        return list(probs), [f'校准跳过[模型校准]: 无{bin_label or "匹配"}置信度区间标定桶']

    entry = mc[bin_label]
    bias_pp = entry.get('bias_pp')
    apply_ok, gate_reason = calib_gate(
        entry, calib_total_samples(model_calib),
        schema_version=calib_schema_version(model_calib),
        gates=calib_gates(model_calib),
    )
    if not apply_ok:
        state = '停用' if entry.get('applied') is True else '未应用'
        return list(probs), [f'模型校准{state}({bin_label}): {gate_reason}']

    correction = bias_pp / 100.0 * 0.5
    pw, pd, pl = probs
    if selected_idx == 0:
        pw += correction
        pl -= correction * 0.6
        pd -= correction * 0.4
    elif selected_idx == 1:
        pd += correction
        pw -= correction * 0.5
        pl -= correction * 0.5
    else:
        pl += correction
        pw -= correction * 0.6
        pd -= correction * 0.4
    notes = [f'模型校准: {bin_label}偏差{bias_pp:+.1f}pp→{correction*100:+.1f}pp修正']

    total = pw + pd + pl
    if total > 0:
        pw, pd, pl = pw / total, pd / total, pl / total
    pw = max(0.05, min(0.90, pw))
    pd = max(0.05, min(0.60, pd))
    pl = max(0.05, min(0.90, pl))
    total = pw + pd + pl
    if total > 0:
        pw, pd, pl = pw / total, pd / total, pl / total
    return [pw, pd, pl], notes


def apply_advanced_calibration(probs, sp, had, hhad,
                               adv_calib=None,
                               rest_days_fn=None,
                               league_param_fn=None,
                               form_score_fn=None,
                               h2h_fn=None,
                               model_calib=None,
                               odds_bin_fn=None,
                               selected_idx=None):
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
        selected_idx: 主推方向索引; 未提供时保持旧行为, 修正最高概率项
    """
    if not adv_calib:
        return probs, ['校准跳过: 无高级标定参数(adv_calib)']
    if odds_bin_fn is None:
        odds_bin_fn = _default_odds_bin

    league = sp.get('league', '')
    home_team = sp.get('home', '')
    away_team = sp.get('away', '')
    match_date = sp.get('match_date', '') or sp.get('date', '') or sp.get('matchDate', '')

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
        if home_rest is None or away_rest is None:
            notes.append('校准跳过[休息天数]: 缺主/客休息天数')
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
        home_odds = had.get('h')
        away_odds = had.get('a')

        # 主队偏差
        if isinstance(home_odds, (int, float)) and home_odds > 1:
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
        if isinstance(away_odds, (int, float)) and away_odds > 1:
            a_label = odds_bin_fn(away_odds)
            a_bias_info = team_bias.get('away', {}).get(away_team, {}).get(a_label) if a_label else None
            if a_bias_info and a_bias_info.get('sample', 0) >= 5:
                bias = a_bias_info['bias']
                pl += bias
                pw -= bias * 0.70
                pd -= bias * 0.30
                if abs(bias) > 0.05:
                    notes.append(f'球队偏差: {away_team}(客){a_label} {bias:+.0%}')
    else:
        notes.append('校准跳过[球队偏差]: HAD赔率缺失')

    # --- 4. 跨市场一致性信号 ---
    cross_market_cal = adv_calib.get('cross_market', {})
    if had and 'h' in had and hhad and 'goalLine' in (hhad or {}):
        goal_line = hhad.get('goalLine')
        home_odds = had.get('h')
        if isinstance(home_odds, (int, float)) and home_odds > 1 and goal_line:
            try:
                gl_val = int(goal_line)
                # V6 修复 (2027-01-01): 原实现对缺失的 d/a 腿补 0 再做 2-way 归一化,
                # implied_h 虚高 (实测 0.667 vs 三腿完整 0.528), 主队热门判定可能翻转。
                # 现按 RULE-014: 任一腿缺失/非法 → 跳过该子校准并记 note, 不补 0。
                _imp_cross = implied_probs_devig((had.get('h'), had.get('d'), had.get('a')))
                if _imp_cross is None:
                    notes.append('校准跳过[跨市场]: HAD三赔率不完整(不做2-way归一化)')
                else:
                    implied_h = _imp_cross[0]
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
        else:
            if not (isinstance(home_odds, (int, float)) and home_odds > 1):
                notes.append('校准跳过[跨市场]: HAD主赔缺失')
            elif goal_line is None:
                notes.append('校准跳过[跨市场]: 让球盘口缺失')
            elif not goal_line:
                notes.append('校准跳过[跨市场]: 盘口为0(按现有口径不参与)')
    else:
        notes.append('校准跳过[跨市场]: 缺 HAD 或 HHAD 盘口字段')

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
        else:
            notes.append('校准跳过[近期状态]: 缺主/客近5场状态')
    else:
        notes.append('校准跳过[近期状态]: 无数据源函数')

    # --- 6. H2H历史交锋 ---
    h2h = None
    if h2h_fn is not None:
        h2h = h2h_fn(home_team, away_team, match_date)
        if h2h and h2h.get('total', 0) >= 2:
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
        else:
            notes.append('校准跳过[H2H]: 交锋样本不足(<2场)')
    else:
        notes.append('校准跳过[H2H]: 无数据源函数')

    # --- 6b. H2H 时间衰减 (Ultra 6.12: qiumiwu 增强; V2 修复 2027-01-01) ---
    # V2 修复: 原实现只有旧版 H2H 存在时才应用衰减先验; 旧 H2H 缺失时整段
    # 静默跳过但 notes 仍声称"已应用" — 先验丢失 + 落库证据误导回放审计。
    # 现在: 旧 H2H 存在 → 衰减版做 40% 增量微调 (原行为);
    #       旧 H2H 缺失 → 衰减先验完整单独应用 (不乘 0.4 blend);
    #       notes 仅在概率实际变化时追加, 与实际一致。
    qe = sp.get('qiumiwu_enhancements')
    if qe:
        h2h_decayed = qe.get('h2h_decayed', {})
        if h2h_decayed.get('raw_total', 0) >= 2:
            # 使用时间衰减后的加权胜率作为经验先验 (频率加权, 非共轭后验)
            decayed_total = h2h_decayed['weighted_total']
            if decayed_total > 0:
                d_h_rate = h2h_decayed['home_win_rate']
                d_d_rate = h2h_decayed['weighted_draws'] / decayed_total
                d_a_rate = h2h_decayed['weighted_away_wins'] / decayed_total
                # 衰减版先验权重: 与旧版相同公式, 但用时间衰减数据
                decayed_prior_w = min(0.15, decayed_total * 0.03)
                _h2h_old = h2h
                _pre_6b = (pw, pd, pl)
                if _h2h_old and _h2h_old['total'] >= 2:
                    # 已有旧版 H2H 先验, 时间衰减版做增量微调
                    # 合并: 旧版先验(60%) + 时间衰减先验(40%)
                    blend = 0.4  # 时间衰减版权重
                    pw = pw * (1 - decayed_prior_w * blend) + d_h_rate * decayed_prior_w * blend
                    pd = pd * (1 - decayed_prior_w * blend) + d_d_rate * decayed_prior_w * blend
                    pl = pl * (1 - decayed_prior_w * blend) + d_a_rate * decayed_prior_w * blend
                else:
                    # 旧版 H2H 缺失: 衰减先验完整应用 (等价于旧版口径的先验替换)
                    pw = pw * (1 - decayed_prior_w) + d_h_rate * decayed_prior_w
                    pd = pd * (1 - decayed_prior_w) + d_d_rate * decayed_prior_w
                    pl = pl * (1 - decayed_prior_w) + d_a_rate * decayed_prior_w
                if (pw, pd, pl) != _pre_6b:
                    notes.append(
                        f'H2H(衰减): {h2h_decayed["weighted_home_wins"]:.1f}W-'
                        f'{h2h_decayed["weighted_draws"]:.1f}D-'
                        f'{h2h_decayed["weighted_away_wins"]:.1f}L'
                        f'(原始{h2h_decayed["raw_total"]}场, 主胜率{d_h_rate:.0%})'
                    )

    # --- 7. 模型校准偏差修正 (应用门槛见 calib_gate) ---
    if model_calib:
        probs, model_notes = apply_model_calibration(
            [pw, pd, pl], selected_idx, model_calib)
        pw, pd, pl = probs
        notes.extend(model_notes)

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

"""engine.lambda_adjust — λ 场景修正与总进球低估回归修正

从 v215_e2e.py `predict_match` Ultra 6.11 / Ultra 13.7 段迁入，行为完全一致。

  apply_scenario_corrections — 五大场景修正(近况滑坡/交锋压制/防守型客队/
                               qiumiwu增强/跨盘口检测) + DCλ混合 + λ夹逼
  apply_ttg_bias_adjustment  — 总进球系统性低估加性回归 (Ultra 13.7)

返回 notes/flags 由调用方按原顺序合并到 v611_notes / v611_flags。
"""
import math

from engine.scenario import (detect_form_slump, detect_defensive_away,
                             detect_cross_market_trap)
from engine.form import parse_h2h_record

LAM_FLOOR = 0.3
LAM_CEIL = 4.0
TTG_BIAS_ADJ = 0.35


def apply_scenario_corrections(lam_h, lam_a, home_form, away_form, shuju, away_stats, sp,
                               init_ouzhi=None, init_yazhi=None, init_daxiao=None,
                               mu=None, upgrades=None, build_initial_summary_fn=None,
                               dc_lambda_fn=None, dc_blend=0.35):
    """五大场景修正 + DCλ混合 + 夹逼

    参数:
      shuju: sp['shuju']
      build_initial_summary_fn: (init_ouzhi, init_yazhi, init_daxiao) -> str
      dc_lambda_fn: () -> (lam_h, lam_a) | None   (缺省表示 DC 模型不可用)
      dc_blend: DCλ 混合比例

    返回 dict: lam_h / lam_a / notes / flags
    """
    notes = []
    flags = {}

    # --- 修正1: 近况滑坡 (主队近3场LLL → 下调进攻λ) ---
    h_slump, h_slump_sev = detect_form_slump(home_form, n_recent=3)
    if h_slump:
        # 实证标定(backtest_v611_calibration.py 五大联赛5256场):
        # 3L→×0.87(n=517), 2L/3→×0.92(n=2146), DDD→×0.93(n=147)
        h_slump_cut = 1.0 - min(0.13, h_slump_sev * 0.13)
        lam_h *= h_slump_cut
        notes.append(f"主队近况滑坡(severity={h_slump_sev:.1f}), λ_h×{h_slump_cut:.2f}")
        flags['home_slump'] = True

    # --- 修正1b: 客队近况滑坡也影响客队进攻 ---
    a_slump, a_slump_sev = detect_form_slump(away_form, n_recent=3)
    if a_slump:
        a_slump_cut = 1.0 - min(0.13, a_slump_sev * 0.13)
        lam_a *= a_slump_cut
        notes.append(f"客队近况滑坡(severity={a_slump_sev:.1f}), λ_a×{a_slump_cut:.2f}")
        flags['away_slump'] = True

    # --- 修正2: 交锋压制因子 (主队h2h胜率<35% → λ_h衰减, 克星方λ_a加成) ---
    h2h_str = shuju.get('h2h', '')
    h2h_info = parse_h2h_record(h2h_str, mu=mu, upgrades=upgrades)
    if h2h_info and h2h_info['total'] >= 5:
        if h2h_info['home_win_rate'] < 0.35:
            # 实证标定(n=429): 被压制方进球×0.95, 克星方进球×1.07(反向!)
            # 旧逻辑双方皆罚(λ_h×0.85/λ_a×0.90)与实证矛盾
            lam_h *= 0.95
            lam_a *= 1.05  # 克星方克制加成
            notes.append(f"交锋压制(主胜率{h2h_info['home_win_rate']:.0%}, n={h2h_info['total']}), λ_h×0.95 λ_a×1.05")
            flags['h2h_suppression'] = True

    # --- 修正5: 防守型客队 (近4场3W+ + 场均失球<1.0 → 主队λ衰减, 客队λ加成) ---
    is_def_away, def_factor = detect_defensive_away(away_form, away_stats)
    if is_def_away:
        # 实证标定(backtest_v611_calibration.py): 主队进球被压制×0.83/0.85(验证准确),
        # 客队自身进球反增×1.16-1.18(连胜状态), 旧逻辑双方同罚方向相反, 保守取×1.10
        lam_h *= def_factor
        lam_a *= 1.10
        notes.append(f"客队防守回升(近况{away_form[-4:]}, 场均失{away_stats.get('avg_ga',0):.1f}), λ_h×{def_factor:.2f} λ_a×1.10")
        flags['defensive_away'] = True

    # --- 修正6: qiumiwu 增强 (Ultra 6.12: 排名差+加权状态+伤停量化) ---
    qe = sp.get('qiumiwu_enhancements')
    if qe:
        # 6a. 排名差 → λ 修正
        rank_boost = qe.get('rank_boost', {})
        if rank_boost.get('rank_diff') != 0 and abs(rank_boost.get('rank_diff', 0)) >= 2:
            lam_h *= rank_boost['boost_factor']
            lam_a *= rank_boost['penalty_factor']
            if rank_boost.get('note'):
                notes.append(rank_boost['note'])

        # 6b. 加权状态分 → 趋势修正 (替代/补充旧版 detect_form_slump)
        form_enh = qe.get('form_enhanced', {})
        hf = form_enh.get('home', {})
        af = form_enh.get('away', {})
        if hf and af:
            # 状态分差距: 将加权状态分映射为 λ 调整
            form_diff = hf.get('form_score', 1.5) - af.get('form_score', 1.5)
            if abs(form_diff) > 0.5:
                # 每 0.5 状态分差距 → ±3% λ 调整
                form_adj = math.tanh(form_diff / 2.0) * 0.08
                lam_h *= (1.0 + form_adj)
                lam_a *= (1.0 - form_adj)
                notes.append(
                    f"加权状态: 主{hf['form_score']:.2f} vs 客{af['form_score']:.2f}"
                    f"(趋势主{hf['recent_trend']:+.2f}/客{af['recent_trend']:+.2f}), "
                    f"λ_h×{1.0 + form_adj:.3f} λ_a×{1.0 - form_adj:.3f}"
                )
                flags['qiumiwu_form'] = True

        # 6c. 伤停量化 → λ 修正
        injury_impact = qe.get('injury_impact', {})
        if injury_impact.get('home_factor', 1.0) < 1.0:
            lam_h *= injury_impact['home_factor']
            flags['qiumiwu_injury'] = True
        if injury_impact.get('away_factor', 1.0) < 1.0:
            lam_a *= injury_impact['away_factor']
            flags['qiumiwu_injury'] = True
        if injury_impact.get('note'):
            notes.append(injury_impact['note'])

    # --- 修正6d: 赛程密度 → 短休方失球更少, 因子作用到对手 λ ---
    # 标定: scripts/calibrate_schedule_density.py, 2025 拟合 / 2026 样本外 (n=2636):
    # 仅 rest<=3(0.955) 与 4-5(0.920) 两年方向一致, 其余桶方向反转不采用。
    # 仅短休方案样本外 失球NLL -0.0007、总进球NLL -0.0010。
    # 主源: qiumiwu 前瞻; 前瞻缺失时用 football-data.org 备用赛程 (sp['football_data_schedule'])。
    sched = (qe or {}).get('schedule_density') or {}
    if not (sched.get('home_rest') or sched.get('away_rest')):
        _backup = sp.get('football_data_schedule') or {}
        if _backup.get('home_rest') or _backup.get('away_rest'):
            sched = _backup
            flags['sched_backup'] = True
            if _backup.get('note'):
                notes.append(_backup['note'])
    h_def = sched.get('home_def_factor', 1.0)
    a_def = sched.get('away_def_factor', 1.0)
    if h_def < 1.0 or a_def < 1.0:
        lam_a *= h_def   # 主队短休 → 主队失球更少 → 客队 λ 下调
        lam_h *= a_def   # 客队短休 → 主队 λ 下调
        flags['qiumiwu_schedule'] = True

    # --- 修正3: 跨盘口矛盾 — 实证否决(backtest_v611b, 4222场) ---
    # "大球升盘+平赔降=诱大"不成立: 触发组实际/期望=1.011(不低于对照), 原λ×0.85惩罚移除
    # 保留检测作为信息字段, 不调整λ
    _initial_summary = build_initial_summary_fn(init_ouzhi, init_yazhi, init_daxiao) \
        if build_initial_summary_fn else ''
    is_trap, trap_factor = detect_cross_market_trap(_initial_summary)
    if is_trap:
        notes.append("跨盘口信号(O/U升盘+平赔降, 实证无诱大效应, 仅记录)")
        flags['ou_trap'] = True

    # --- 升级5: DC攻防强度λ 与市场λ混合 ---
    # 市场λ来自赔率反演(含市场情绪), DCλ来自939场历史赛果的攻防强度IPF拟合;
    # 两者独立信息源按 65/35 混合, DCλ对"市场未定价的攻防失配"有增量信息。
    # 球队不在DC库(新军/数据不足)时 dc_lambda 返回 None → 自动回退纯市场λ。
    if dc_lambda_fn is not None:
        try:
            _dc_lams = dc_lambda_fn()
            if _dc_lams:
                _lam_h_mkt, _lam_a_mkt = lam_h, lam_a
                lam_h = (1 - dc_blend) * lam_h + dc_blend * _dc_lams[0]
                lam_a = (1 - dc_blend) * lam_a + dc_blend * _dc_lams[1]
                notes.append(
                    f"DCλ混合(市场{_lam_h_mkt:.2f}/{_lam_a_mkt:.2f} + "
                    f"DC{_dc_lams[0]:.2f}/{_dc_lams[1]:.2f} → {lam_h:.2f}/{lam_a:.2f})")
                flags['dc_lambda_blend'] = True
        except Exception:
            pass

    lam_h = max(LAM_FLOOR, min(lam_h, LAM_CEIL))
    lam_a = max(LAM_FLOOR, min(lam_a, LAM_CEIL))

    return {'lam_h': lam_h, 'lam_a': lam_a, 'notes': notes, 'flags': flags}


def apply_ttg_bias_adjustment(lam_h, lam_a):
    """总进球系统性低估回归修正 (Ultra 13.7)

    实证 (regression.db verify_history 128场, 剔除7场"7+球"EV直选异常场):
      模型λ总均值 2.375 vs 实际总球均值 2.812 → 系统性低估 +0.44球
      分档加性偏差稳定: λ≈1.5档+0.25 / λ≈2.0档+0.47 / λ≈3.0档+0.40 (加性优于乘性)
    修正: 总λ加性 +0.35 (保守, 略低于均值偏差0.44防过度), 主客等比缩放保持强弱比

    返回 dict: lam_h / lam_a / notes / flags
    """
    notes = []
    flags = {}
    _lam_total_pre = lam_h + lam_a
    if 1.5 <= _lam_total_pre <= 4.0:
        _scale_ttg = min(1.30, (_lam_total_pre + TTG_BIAS_ADJ) / _lam_total_pre)
        if _scale_ttg > 1.01:
            lam_h *= _scale_ttg
            lam_a *= _scale_ttg
            notes.append(
                f"总λ低估修正(Ultra13.7): λ总{_lam_total_pre:.2f}→{_lam_total_pre*_scale_ttg:.2f}"
                f"(+{TTG_BIAS_ADJ}球, 128场标定)")
            flags['ttg_bias_adj'] = True
        lam_h = max(LAM_FLOOR, min(lam_h, LAM_CEIL))
        lam_a = max(LAM_FLOOR, min(lam_a, LAM_CEIL))
    return {'lam_h': lam_h, 'lam_a': lam_a, 'notes': notes, 'flags': flags}

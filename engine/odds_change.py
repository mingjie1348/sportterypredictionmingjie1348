"""engine.odds_change — 赔率变动 / 玩法矛盾信号校准（纯函数）

从 v215_e2e.py 迁入，行为完全一致。
运行时依赖 _ODDS_CHANGE_ANALYSIS_CALIB 通过 calib 参数注入。
"""


def apply_odds_change_analysis_calibration(probs, had, hhad, league, odds_change,
                                            had_hhad_change=None, sp_had_probs=None, sp_hhad_probs=None,
                                            had_init=None, hhad_init=None, calib=None):
    """体彩赔率变动特征 + 玩法矛盾信号校准 (Ultra 10.6 → 11.0)

    基于3274场数据分析的3个全新校准信号:
    1. draw_change: 平局赔率变动 → 平赔下降时看好分出胜负
    2. conflict_signal: HAD/HHAD矛盾 → HAD自信度更高时以HAD为准
    3. had_hhad_linkage: 联动信号 → 同时上升时信号更强

    Ultra 11.0: 新增第4个信号 — 体彩初赔→终赔变动方向校准
    基于4222场分析: 终赔相对初赔方向与命中率显著相关

    参数:
      probs: [pw, pd, pl] 当前概率
      had: 体彩HAD赔率dict {'h':, 'd':, 'a':}
      hhad: 体彩HHAD赔率dict {'h':, 'd':, 'a':}
      league: 联赛名
      odds_change: dict含 'draw_change' 方向 ('上升'/'下降'/'不变' 或 None)
      had_hhad_change: dict含 'had_h'/'hhad_h' 方向 或 None (用于联动信号)
      sp_had_probs: HAD Shin概率 [pw, pd, pl] 或 None (用于矛盾信号)
      sp_hhad_probs: HHAD Shin概率 [pw, pd, pl] 或 None (用于矛盾信号)
      had_init: 体彩HAD初赔dict {'h':, 'd':, 'a':} 或 None (用于变动方向校准)
      hhad_init: 体彩HHAD初赔dict {'h':, 'd':, 'a':} 或 None
      calib: 赔率变动标定数据 (_ODDS_CHANGE_ANALYSIS_CALIB), None 时直接返回

    返回: (probs, notes, hhad_reliability)
    """
    if not calib:
        return probs, [], 0.5  # 修复: 与其余返回路径一致的三元组 (原二元组会 ValueError)

    pw, pd, pl = probs
    notes = []

    # ===== 0. Ultra 11.0: 体彩初赔→终赔变动方向校准 =====
    # 基于4222场历史分析: 终赔相对初赔的变动方向与命中率显著相关
    # 主胜上升→31.7%, 下降→45.4%, 不变→53.4%
    # 平局上升→23.3%, 下降→27.5%, 不变→26.0%
    # 客胜上升→24.9%, 下降→34.9%, 不变→38.3%
    om_calib = calib.get('odds_movement')
    if om_calib and had_init and had:
        threshold = om_calib.get('threshold', 0.05)
        om_notes = []

        # 判断每个选项的变动方向
        def _get_dir(init_val, final_val, thresh):
            if init_val is None or final_val is None or init_val <= 0 or final_val <= 0:
                return None
            diff = final_val - init_val
            if diff > thresh:
                return '上升'
            elif diff < -thresh:
                return '下降'
            else:
                return '不变'

        h_dir = _get_dir(had_init.get('h'), had.get('h'), threshold)
        d_dir = _get_dir(had_init.get('d'), had.get('d'), threshold)
        a_dir = _get_dir(had_init.get('a'), had.get('a'), threshold)

        # 获取每个选项的LR (likelihood ratio)
        h_lr = None
        d_lr = None
        a_lr = None
        if h_dir and h_dir in om_calib.get('h', {}):
            h_lr = om_calib['h'][h_dir]['lr']
        if d_dir and d_dir in om_calib.get('d', {}):
            d_lr = om_calib['d'][d_dir]['lr']
        if a_dir and a_dir in om_calib.get('a', {}):
            a_lr = om_calib['a'][a_dir]['lr']

        # 用LR调整概率 (保守系数15%)
        conservative = 0.15
        if h_lr and d_lr and a_lr:
            # 计算调整量: 相对于1.0的偏差
            h_adj = (h_lr - 1.0) * conservative
            d_adj = (d_lr - 1.0) * conservative
            a_adj = (a_lr - 1.0) * conservative

            # 限制最大调整幅度 ±3pp
            h_adj = max(-0.03, min(0.03, h_adj))
            d_adj = max(-0.03, min(0.03, d_adj))
            a_adj = max(-0.03, min(0.03, a_adj))

            pw *= (1.0 + h_adj)
            pd *= (1.0 + d_adj)
            pl *= (1.0 + a_adj)
            # 乘法调整后先归一化, 再交给后续加减式修正, 避免中间态总和偏离 1
            _s = pw + pd + pl
            if _s > 0:
                pw, pd, pl = pw / _s, pd / _s, pl / _s

            # 记录变动方向
            dir_strs = []
            if h_dir: dir_strs.append(f'主{h_dir}')
            if d_dir: dir_strs.append(f'平{d_dir}')
            if a_dir: dir_strs.append(f'客{a_dir}')
            adj_strs = []
            if abs(h_adj) >= 0.005: adj_strs.append(f'主{h_adj*100:+.1f}pp')
            if abs(d_adj) >= 0.005: adj_strs.append(f'平{d_adj*100:+.1f}pp')
            if abs(a_adj) >= 0.005: adj_strs.append(f'客{a_adj*100:+.1f}pp')
            if adj_strs:
                om_notes.append(f'初终赔变动校准: {",".join(dir_strs)} → {",".join(adj_strs)}')

        notes.extend(om_notes)

    # ===== 1. 平局赔率变动校准 (Part 5) =====
    # 平赔下降→主胜44.1%, 平赔上升→平局38.9%
    # 应用在HAD平局概率上
    if odds_change and odds_change.get('draw_change'):
        dc = odds_change['draw_change']
        dc_data = calib.get('draw_change', {}).get('变动', {}).get(dc)
        if dc_data and dc_data['n'] >= 100:
            base_draw = calib['draw_change']['base_draw_rate']
            target_draw = dc_data['draw_rate']
            # 偏差量, 保守20%修正
            draw_delta = (target_draw - base_draw) * 0.20
            draw_delta = max(-0.02, min(0.02, draw_delta))
            if abs(draw_delta) > 0.005:
                pd += draw_delta
                pw -= draw_delta * 0.5
                pl -= draw_delta * 0.5
                _s = pw + pd + pl
                if _s > 0:
                    pw, pd, pl = pw / _s, pd / _s, pl / _s
                notes.append(f'平赔变动校准: {dc}→平{"↑" if draw_delta>0 else "↓"}{abs(draw_delta)*100:.1f}pp')

    # ===== 2. HAD-HHAD联动信号校准 (Part 4) =====
    # 同时上升→主胜45.9%, 同时下降→主胜32.2%
    if had_hhad_change and had_hhad_change.get('had_h') and had_hhad_change.get('hhad_h'):
        hh = had_hhad_change
        linkage = calib.get('had_hhad_linkage', {})
        if hh['had_h'] == '上升' and hh['hhad_h'] == '上升':
            both = linkage.get('both_up', {})
            if both and both['n'] >= 100:
                # 联动信号, 温和增强(与原有变动信号叠加)
                linkage_home = both['home_rate']
                base_home = 0.401  # 整体基准主胜率
                home_delta = (linkage_home - base_home) * 0.15  # 15%修正
                home_delta = max(-0.015, min(0.015, home_delta))
                if abs(home_delta) > 0.003:
                    pw += home_delta
                    pd -= home_delta * 0.3
                    pl -= home_delta * 0.7
                    _s = pw + pd + pl
                    if _s > 0:
                        pw, pd, pl = pw / _s, pd / _s, pl / _s
                    notes.append(f'HAD-HHAD联动: 同时上升→主{home_delta*100:+.1f}pp')
        elif hh['had_h'] == '下降' and hh['hhad_h'] == '下降':
            both = linkage.get('both_down', {})
            if both and both['n'] >= 100:
                linkage_home = both['home_rate']
                base_home = 0.401
                home_delta = (linkage_home - base_home) * 0.15
                home_delta = max(-0.015, min(0.015, home_delta))
                if abs(home_delta) > 0.003:
                    pw += home_delta  # 负值→主胜下降
                    pd -= home_delta * 0.3
                    pl -= home_delta * 0.7
                    _s = pw + pd + pl
                    if _s > 0:
                        pw, pd, pl = pw / _s, pd / _s, pl / _s
                    notes.append(f'HAD-HHAD联动: 同时下降→主{home_delta*100:+.1f}pp')

    # ===== 3. HAD/HHAD矛盾信号 → HHAD可靠性调整 (Part 6) =====
    # 当HAD自信度>5pp高于HHAD时, HAD准确率56.4% vs HHAD仅33.5%
    # 此信号在HHAD融合后调用, 降低HHAD置信度或调整方向
    # (HAD侧的校准已有单独的逻辑, 这里仅记录信息)
    if sp_had_probs and sp_hhad_probs and hhad and 'h' in hhad:
        had_conf = max(sp_had_probs)
        hhad_conf = max(sp_hhad_probs)
        conf_diff_pp = (had_conf - hhad_conf) * 100

        # 确定自信度差异区间
        conf_diff_data = calib.get('conflict_signal', {}).get('confidence_diff', {})
        diff_label = None
        if conf_diff_pp > 5:
            diff_label = 'HAD自信度更高(>5pp)'
        elif conf_diff_pp > 2:
            diff_label = 'HAD略高(2~5pp)'
        elif conf_diff_pp > -2:
            diff_label = 'HAD-HHAD接近(±2pp)'
        elif conf_diff_pp > -5:
            diff_label = 'HHAD略高(-5~-2pp)'
        else:
            diff_label = 'HHAD自信度更高(<-5pp)'

        if diff_label and diff_label in conf_diff_data:
            entry = conf_diff_data[diff_label]
            # 返回HHAD可靠度系数, 供HHAD侧使用
            hhad_reliability = entry.get('hhad_可靠度', 0.5)
            notes.append(f'矛盾信号: {diff_label} (HAD准确率{entry["had_accuracy"]}%, HHAD可靠度{hhad_reliability:.0%})')
            # 修复: 原早退返回未归一化概率(前面有乘法调整), 补归一化
            _s = pw + pd + pl
            if _s > 0:
                pw, pd, pl = pw / _s, pd / _s, pl / _s
            return [pw, pd, pl], notes, hhad_reliability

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

    return [pw, pd, pl], notes, 0.5  # 默认HHAD可靠度0.5

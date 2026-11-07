"""engine.odds_calibration — Shin 联赛校准 / 全局赔率偏差 / 赔率变动信号校准

从 v215_e2e.py 迁入，行为完全一致。
运行时标定数据通过 calibration / odds_movement_calib 参数注入。
"""


def calibrate_shin_probs(probs, league, home_odds, calibration=None):
    """联赛标定: 对Shin's method输出按联赛+赔率区间做偏差修正
    
    原理: 标定分析发现Shin方法在不同联赛有系统性偏差
      - 瑞超/芬超 低赔率区间(1.0-1.5): 实际主胜率比隐含高5-7%
      - 瑞超 中赔率区间(2.5-3.5): 实际主胜率比隐含低11%
      - 挪超 高赔率区间(3.5+): 实际主胜率比隐含高10%
    
    修正方式: 在主胜概率上施加有界偏差修正, 平局/客胜按比例补偿
    """
    if not calibration or not league:
        return probs
    
    odds_cal = calibration.get('odds_calibration', {}).get(league)
    if not odds_cal or not home_odds:
        return probs
    
    # 确定赔率区间
    label = None
    for lo, hi, lbl in [(1.0,1.5,'1.0-1.5'),(1.5,2.0,'1.5-2.0'),
                         (2.0,2.5,'2.0-2.5'),(2.5,3.5,'2.5-3.5'),(3.5,99,'3.5+')]:
        if lo <= home_odds < hi:
            label = lbl
            break
    if not label:
        return probs
    
    cal = odds_cal.get(label)
    if not cal or cal.get('sample', 0) < 5:
        return probs
    
    bias = cal.get('bias', 0)
    if abs(bias) < 0.01:  # 偏差<1pp不调整
        return probs
    
    # 修正主胜概率, 平局承担30%, 客胜承担70% (双向同一补偿比例, 主胜增减主要从客胜补)
    pw, pd, pl = probs
    pw_new = pw + bias
    pd_new = pd - bias * 0.3
    pl_new = pl - bias * 0.7
    
    # 边界保护
    pw_new = max(0.05, min(0.90, pw_new))
    pd_new = max(0.05, min(0.60, pd_new))
    pl_new = max(0.05, min(0.90, pl_new))
    
    # 归一化
    s = pw_new + pd_new + pl_new
    return [pw_new/s, pd_new/s, pl_new/s]


def calibrate_global_odds_bias(probs, home_odds, calibration=None):
    """全局赔率区间偏差校准 — 基于全量3099场比赛数据分析
    
    数据发现 (2933场有赔率+赛果):
      1.0-1.5: 隐含68.2% 实际69.4% 偏差+1.3% → 微调上调
      1.5-2.0: 隐含52.0% 实际50.0% 偏差-2.0% → 下调
      2.0-2.5: 隐含40.1% 实际42.6% 偏差+2.5% → 上调
      2.5-3.5: 隐含30.5% 实际26.3% 偏差-4.2% → 大幅下调 (最大偏差区!)
      3.5+:    隐含18.6% 实际18.0% 偏差-0.6% → 无需调整
    
    该函数在 calibrate_shin_probs 之后调用, 作为全局层补充。
    """
    if not calibration or not home_odds or home_odds <= 1:
        return probs
    
    global_cal = calibration.get('global_odds_calibration', {})
    if not global_cal:
        return probs
    
    # 确定赔率区间
    label = None
    for lo, hi, lbl in [(1.0,1.5,'1.0-1.5'),(1.5,2.0,'1.5-2.0'),
                         (2.0,2.5,'2.0-2.5'),(2.5,3.5,'2.5-3.5'),(3.5,99,'3.5+')]:
        if lo <= home_odds < hi:
            label = lbl
            break
    if not label:
        return probs
    
    cal = global_cal.get(label)
    if not cal or cal.get('sample', 0) < 50:
        return probs
    
    bias = cal.get('bias', 0)
    if abs(bias) < 0.01:
        return probs
    
    # 限制偏差幅度 (防止过度修正)
    bias = max(-0.06, min(0.06, bias))
    # 回测验证: 2.5-3.5区间过度修正→跳过; 其他区间应用50%
    if label == '2.5-3.5':
        return probs
    bias = bias * 0.5

    # 修正主胜概率, 平局承担30%, 客胜承担70% (双向同一补偿比例)
    pw, pd, pl = probs
    pw_new = pw + bias
    pd_new = pd - bias * 0.3
    pl_new = pl - bias * 0.7
    
    # 边界保护
    pw_new = max(0.05, min(0.90, pw_new))
    pd_new = max(0.05, min(0.60, pd_new))
    pl_new = max(0.05, min(0.90, pl_new))
    
    s = pw_new + pd_new + pl_new
    return [pw_new/s, pd_new/s, pl_new/s]


def calibrate_odds_change_signal(probs, init_odds, final_odds, league=None, home_odds=None,
                                  calibration=None, odds_movement_calib=None):
    """赔率变动信号校准 — 基于初赔→终赔变动方向与赛果关系
    
    Ultra 10.1: 升级为三层校准体系:
      1. 整体方向信号 (全局基准)
      2. 联赛特定信号 (如挪超-34.3pp, 英冠-33.5pp)
      3. 赔率区间特定信号 (2.0-3.0区间最强)
    
    数据发现 (3274场 odds_change_history):
      胜赔下降: 主胜率44.3% (n=1389) → 看涨主胜
      胜赔上升: 主胜率33.0% (n=1544) → 看跌主胜
      整体信号: -11.3pp (正常市场)
    
    强信号联赛:
      挪超: -34.3pp (降赔64.9% vs 升赔30.6%)
      英冠: -33.5pp (降赔47.8% vs 升赔14.3%)
      瑞超: -20.0pp (降赔51.4% vs 升赔31.4%)
    
    参数:
      probs: [pw, pd, pl] 当前概率
      init_odds: 初赔胜赔 (或None)
      final_odds: 终赔胜赔 (或None)
      league: 联赛名 (用于联赛特定校准, 可选)
      home_odds: 当前主胜赔率 (用于赔率区间校准, 可选)
    """
    if not calibration:
        return probs
    
    sig = calibration.get('odds_change_signal', {})
    if not sig:
        return probs
    
    if init_odds is None or final_odds is None or init_odds <= 1 or final_odds <= 1:
        return probs
    
    change = final_odds - init_odds  # 正=上升, 负=下降
    abs_change = abs(change)
    
    # 确定变动类别
    if abs_change < 0.01:
        return probs
    
    pw, pd, pl = probs
    
    # ===== Ultra 10.1: 三层校准 =====
    # 1. 按幅度 + 方向 (全局基准, 同原有逻辑)
    mag = sig.get('magnitude', {})
    if change < 0:
        mag_key = 'drop_small' if abs_change < 0.1 else ('drop_medium' if abs_change < 0.3 else 'drop_large')
        fallback_h = 0.552 if abs_change < 0.1 else (0.477 if abs_change < 0.3 else 0.211)
    else:
        mag_key = 'rise_small' if abs_change < 0.1 else ('rise_medium' if abs_change < 0.3 else 'rise_large')
        fallback_h = 0.524 if abs_change < 0.1 else (0.308 if abs_change < 0.3 else 0.211)
    mag_entry = mag.get(mag_key)
    target_h = mag_entry['h_rate'] if mag_entry and mag_entry.get('sample', 0) >= 50 else fallback_h
    
    # 基准主胜率: 优先用标定库方向样本加权均值
    _dirs = [sig.get(k) for k in ('drop', 'rise', 'unchanged')]
    _n = sum(d['sample'] for d in _dirs if d and d.get('sample'))
    base_h_rate = (sum(d['h_rate'] * d['sample'] for d in _dirs if d and d.get('sample')) / _n) if _n >= 200 else 0.43
    
    # 2. 联赛特定信号 (Ultra 10.1)
    # 从预加载的 odds_movement_calibration.json 获取联赛特定校准因子
    _league_correction = 0.0
    if league and odds_movement_calib:
        lg_data = odds_movement_calib.get('by_league', {}).get(league, {})
        if lg_data.get('n', 0) >= 20:
            lg_signal = lg_data.get('信号强度', 0)  # 如挪超 -34.3pp
            # 信号强度/200 作为修正比例 (保守: 34.3pp → 0.17 修正, 即约一半信号)
            _league_correction = lg_signal / 200.0
    
    # 3. 赔率区间特定信号 (Ultra 10.1)
    _range_correction = 0.0
    if home_odds and home_odds > 1 and odds_movement_calib:
        for lo, hi, lbl in [(1.0,1.5,'1.0-1.5'),(1.5,2.0,'1.5-2.0'),
                             (2.0,3.0,'2.0-3.0'),(3.0,5.0,'3.0-5.0'),(5.0,99,'5.0+')]:
            if lo <= home_odds < hi:
                rng_data = odds_movement_calib.get('by_odds_range', {}).get(lbl, {})
                down_n = rng_data.get('赔率降(样本/主胜)', {}).get('n', 0)
                up_n = rng_data.get('赔率升(样本/主胜)', {}).get('n', 0)
                if down_n >= 10 and up_n >= 10:
                    rng_signal = rng_data.get('信号强度(pp)', 0)
                    # 信号强度/300 作为修正比例 (更保守: 7.4pp → 0.025)
                    _range_correction = rng_signal / 300.0
                break
    
    # 计算偏差 (目标 - 基准)
    delta = target_h - base_h_rate
    
    # 修正量: 综合全局 + 联赛 + 赔率区间
    if abs_change > 0.3:
        correction = delta * 0.10
    elif abs_change < 0.1:
        correction = delta * 0.15
    else:
        correction = delta * 0.20
    
    # 叠加联赛特定修正 (仅对变动方向一致时增强)
    if change < 0 and _league_correction < 0:
        # 赔率下降 + 联赛信号为负(降赔→主胜率高) → 增强主胜信心
        correction += abs(_league_correction) * 0.5
    elif change > 0 and _league_correction > 0:
        # 赔率上升 + 联赛信号为正(反向市场) → 减弱看空力度
        correction -= _league_correction * 0.5
    elif change < 0 and _league_correction > 0:
        # 赔率下降 + 联赛信号为正(诱盘) → 减弱看多力度
        correction -= _league_correction * 0.3
    elif change > 0 and _league_correction < 0:
        # 赔率上升 + 联赛信号为负(正常市场) → 增强看空力度
        correction += abs(_league_correction) * 0.3
    
    # 叠加赔率区间修正 (轻量)
    if change < 0 and _range_correction < 0:
        correction += abs(_range_correction) * 0.3
    elif change > 0 and _range_correction > 0:
        correction -= _range_correction * 0.3
    
    # 限制修正量
    correction = max(-0.10, min(0.10, correction))
    
    if abs(correction) < 0.005:
        return probs
    
    # 应用修正: 平局承担35%, 客胜承担65% (双向同一补偿比例)
    pw_new = pw + correction
    pd_new = pd - correction * 0.35
    pl_new = pl - correction * 0.65
    
    # 边界保护
    pw_new = max(0.05, min(0.90, pw_new))
    pd_new = max(0.05, min(0.60, pd_new))
    pl_new = max(0.05, min(0.90, pl_new))
    
    s = pw_new + pd_new + pl_new
    return [pw_new/s, pd_new/s, pl_new/s]

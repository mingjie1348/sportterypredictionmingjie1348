"""verification.stats_diagnostics — 从 verification.stats 按主题拆分的纯统计函数。"""

import math
from engine.formatting import stars_to_score
from engine.thresholds import STAR_TIER_STRAT
from engine.bayesian_stats import (  # noqa: F401
    _beta_cdf, _beta_pdf, _beta_ppf, _betacf, bayesian_hit_rate, beta_cdf,
)
from verification.stats_common import _CAL_DIRS, _CAL_HDIRS  # noqa: F401
from verification.stats_significance import _wilson_ci

def confusion_matrix_analysis(verified_matches):
    """混淆矩阵分析 (Ultra 6.1)

    构建3x3混淆矩阵: 预测方向(行) × 实际方向(列)。
    揭示系统性预测偏差, 比单纯命中率更深入。

    矩阵解读:
        对角线 = 正确预测
        非对角线 = 错误模式
        例: 预测"胜"但实际"平"的频率高 → 模型高估主场优势

    衍生指标:
        1. 精确率(Precision): 预测某方向时, 实际是该方向的比例
        2. 召回率(Recall): 实际某方向时, 被正确预测的比例
        3. F1: 精确率与召回率的调和平均
        4. 系统性偏差识别: 哪个方向最容易被误判

    参数:
        verified_matches: 验证结果列表
    Ultra 12.0 升级:
        1. 行归一化条件分布(row_dist): 预测某方向时实际的分布
        2. support: 每类实际样本数
        3. macro-F1 / weighted-F1: 类不均衡感知的综合指标
        4. 零预测类检测: 实际出现但从未被预测的类别 (系统性漏判)
        5. 完整混淆对排名: 所有非对角项按次数降序 + 方向性偏差解释

    返回:
        {'matrix', 'row_dist', 'support', 'pred_count', 'precision', 'recall',
         'f1', 'macro_f1', 'weighted_f1', 'zero_pred_classes',
         'confusion_ranking', 'accuracy', 'worst_confusion', 'total', 'interpretation'}
    """
    directions = ['胜', '平', '负']
    matrix = {d: {d2: 0 for d2 in directions} for d in directions}

    for v in verified_matches:
        pred_dir = v.get('pred_had_dir', '')
        actual_had = v.get('actual_had', '')
        if pred_dir in directions and actual_had in directions:
            matrix[pred_dir][actual_had] += 1

    # 计算精确率、召回率、F1 + support(实际样本数)
    precision = {}
    recall = {}
    f1 = {}
    support = {}
    row_dist = {}   # 行归一化: 预测某方向时, 实际分布(百分比)
    pred_count = {}  # 每方向被预测次数
    for d in directions:
        tp = matrix[d][d]
        pred_total = sum(matrix[d].values())
        actual_total = sum(matrix[d2][d] for d2 in directions)
        pred_count[d] = pred_total
        support[d] = actual_total
        precision[d] = tp / pred_total if pred_total > 0 else 0
        recall[d] = tp / actual_total if actual_total > 0 else 0
        if precision[d] + recall[d] > 0:
            f1[d] = 2 * precision[d] * recall[d] / (precision[d] + recall[d])
        else:
            f1[d] = 0
        # 行归一化条件分布
        if pred_total > 0:
            row_dist[d] = {d2: round(matrix[d][d2] / pred_total * 100, 1) for d2 in directions}
        else:
            row_dist[d] = {d2: 0.0 for d2 in directions}

    # 整体准确率
    total = sum(matrix[d][d2] for d in directions for d2 in directions)
    correct = sum(matrix[d][d] for d in directions)
    accuracy = correct / total if total > 0 else 0

    # macro-F1: 各类 F1 的算术平均(每类等权, 暴露少数类表现)
    macro_f1 = sum(f1[d] for d in directions) / len(directions)
    # weighted-F1: 按 support 加权的 F1(反映样本分布)
    weighted_f1 = (sum(f1[d] * support[d] for d in directions) / total) if total > 0 else 0

    # 零预测类检测: 实际出现过(support>0)但从未被预测的类别 → 系统性漏判
    # 注: HAD 中"平"长期为零预测是 3 分类 argmax 的结构必然(P平需≥33.3%才能当选,
    #     真实平局率仅~23%), 非模型缺陷。
    zero_pred_classes = [d for d in directions if pred_count[d] == 0 and support[d] > 0]

    # 完整混淆对排名(非对角线, 按次数降序)
    pair_meaning = {
        ('胜', '平'): '高估主胜/低估平局',
        ('胜', '负'): '高估主队/低估客队',
        ('平', '胜'): '低估主胜/高估平局',
        ('平', '负'): '低估客胜/高估平局',
        ('负', '胜'): '低估主队/高估客队',
        ('负', '平'): '低估平局/高估客胜',
    }
    error_total = total - correct
    confusion_ranking = []
    for d in directions:
        for d2 in directions:
            if d != d2 and matrix[d][d2] > 0:
                confusion_ranking.append({
                    'pred': d,
                    'actual': d2,
                    'count': matrix[d][d2],
                    'share_of_errors_pct': round(matrix[d][d2] / error_total * 100, 1) if error_total > 0 else 0,
                    'meaning': pair_meaning.get((d, d2), ''),
                })
    confusion_ranking.sort(key=lambda x: -x['count'])

    # 最大混淆(兼容旧字段)
    worst_conf = ''
    worst_count = 0
    for d in directions:
        for d2 in directions:
            if d != d2 and matrix[d][d2] > worst_count:
                worst_count = matrix[d][d2]
                worst_conf = f"预测'{d}'实际'{d2}'({worst_count}次)"

    # 解释
    worst_f1_dir = min(f1, key=f1.get) if f1 else '无'
    interp = (f"整体准确率{accuracy*100:.1f}%, macro-F1={macro_f1:.2f}, "
              f"weighted-F1={weighted_f1:.2f}, 最弱方向'{worst_f1_dir}'(F1={f1.get(worst_f1_dir, 0):.2f})")
    if zero_pred_classes:
        interp += f", ⚠零预测类: {'/'.join(zero_pred_classes)}(召回率0%)"
    if worst_conf:
        interp += f", 主要误判: {worst_conf}"

    return {
        'matrix': matrix,
        'row_dist': row_dist,
        'support': support,
        'pred_count': pred_count,
        'precision': {d: round(precision[d], 4) for d in directions},
        'recall': {d: round(recall[d], 4) for d in directions},
        'f1': {d: round(f1[d], 4) for d in directions},
        'macro_f1': round(macro_f1, 4),
        'weighted_f1': round(weighted_f1, 4),
        'zero_pred_classes': zero_pred_classes,
        'confusion_ranking': confusion_ranking,
        'accuracy': round(accuracy, 4),
        'worst_confusion': worst_conf,
        'total': total,
        'interpretation': interp,
    }


def confusion_matrix_stratified(verified_matches):
    """分层混淆矩阵 (Ultra 12.0)

    分别按置信度星级和联赛构建混淆矩阵, 识别:
      1. 高置信度误判 (最昂贵的错误)
      2. 特定联赛的系统性偏差

    置信度星级从 pred_had_conf 严格解析 (如 '★★★½'), 以 3.0 星为分界;
    缺失或非法星级不参与高低置信度分层。
    联赛仅统计样本 >= 20 的联赛。

    返回:
        {'by_confidence': {...}, 'by_league': {...}}
    """
    def _build(matches):
        """对给定比赛列表构建混淆矩阵 + 关键指标"""
        dirs = ['胜', '平', '负']
        m = {d: {d2: 0 for d2 in dirs} for d in dirs}
        for v in matches:
            p = v.get('pred_had_dir', '')
            a = v.get('actual_had', '')
            if p in dirs and a in dirs:
                m[p][a] += 1
        tot = sum(m[d][d2] for d in dirs for d2 in dirs)
        cor = sum(m[d][d] for d in dirs)
        acc = cor / tot if tot > 0 else 0
        return {'matrix': m, 'total': tot, 'correct': cor, 'accuracy': round(acc, 4)}

    # ---- 按置信度分层 ----
    high_conf = []
    low_conf = []
    for v in verified_matches:
        sv = stars_to_score(v.get('pred_had_conf'))
        if sv is None:
            continue
        if sv >= STAR_TIER_STRAT:
            high_conf.append(v)
        else:
            low_conf.append(v)
    by_confidence = {
        'high(>=3.0★)': _build(high_conf),
        'low(<3.0★)': _build(low_conf),
    }

    # ---- 按联赛分层 (样本 >= 20) ----
    league_groups = {}
    for v in verified_matches:
        lg = v.get('league', '')
        if lg:
            league_groups.setdefault(lg, []).append(v)
    by_league = {}
    for lg, group in sorted(league_groups.items(), key=lambda x: -len(x[1])):
        if len(group) >= 20:
            by_league[lg] = _build(group)

    return {'by_confidence': by_confidence, 'by_league': by_league}


def _aggregate_stats_by_date(verified_stats_list):
    """同日期多批次合并 — Ultra 18.0

    verify_stats 以 verify_date 为主键, 但历史库存在同一天多次验证写入的情况
    (不同 run_id)。CUSUM 依赖等距时间序列, 重复日期会放大该日偏差,
    因此先按日期合并: 命中数为加总, RPS 按场次加权平均。
    """
    by_date = {}
    for s in verified_stats_list or []:
        date = str(s.get('verify_date') or '')
        if not date:
            continue
        n = int(s.get('has_pred') or 0)
        h = int(s.get('had_hits') or 0)
        slot = by_date.setdefault(date, {
            'verify_date': date, 'has_pred': 0, 'had_hits': 0,
            '_rps_w': 0.0, '_rps_n': 0,
        })
        slot['has_pred'] += n
        slot['had_hits'] += h
        rps = s.get('avg_rps')
        if rps is not None and n > 0:
            slot['_rps_w'] += float(rps) * n
            slot['_rps_n'] += n
    out = []
    for date in sorted(by_date):
        slot = by_date[date]
        n = slot['has_pred']
        slot['had_rate'] = (slot['had_hits'] / n * 100) if n else None
        slot['rps'] = round(slot['_rps_w'] / slot['_rps_n'], 4) if slot['_rps_n'] else None
        out.append(slot)
    return out


def cusum_drift_detection(verified_stats_list, target_rate=None, threshold=3.0):
    """CUSUM模型漂移检测 (Ultra 8.0: 预警升级; Ultra 18.0: 口径修正)

    使用累积和控制图监控预测准确率随时间的变化。
    当模型性能发生漂移(突然下降或上升)时发出警报。

    Ultra 18.0 修正:
      1. target_rate 默认改为 None → 取前3批(基线期)的加权命中率,
         不再硬编码 50% (HAD 三分类的多数类基准实测仅约 42%,
         固定 50% 会把"正常水平"长期误判为漂移)
      2. 输入先按 verify_date 合并, 同一天多次验证不再重复计入

    Ultra 8.0 升级:
      1. 早期预警: CUSUM > 0.15 × threshold 时发出预警 (提前干预)
      2. 连续低命中检测: 连续3批命中率<40%时触发重标定建议
      3. 输出可操作建议 (降权Power/Elo源, 触发重标定)

    算法:
        对每批验证数据, 计算偏差 = target_rate - actual_rate
        CUSUM_pos = max(0, CUSUM_pos_prev + deviation)   — 检测下降
        CUSUM_neg = min(0, CUSUM_neg_prev + deviation)   — 检测上升
        若 |CUSUM| > threshold × sigma → 漂移警报

    参数:
        verified_stats_list: 按时间排序的验证统计列表 (from DB, 每条含verify_date, had_rate, has_pred)
        target_rate: 目标准确率 (默认50%, 体彩1X2合理水平)
        threshold: 控制限倍数 (3.0 = 3 sigma, 工业标准)
    返回:
        {'cusum_pos': float, 'cusum_neg': float, 'drift_detected': bool,
         'drift_direction': str, 'drift_point': str, 'interpretation': str,
         'early_warning': bool, 'consecutive_low': bool, 'recommendation': str}
    """
    if not verified_stats_list:
        return {'cusum_pos': 0, 'cusum_neg': 0, 'drift_detected': False,
                'drift_direction': '无', 'drift_point': '',
                'interpretation': '数据不足(需≥3批验证)',
                'early_warning': False, 'consecutive_low': False, 'recommendation': ''}

    verified_stats_list = [s for s in _aggregate_stats_by_date(verified_stats_list)
                           if s.get('had_rate') is not None]
    if len(verified_stats_list) < 3:
        return {'cusum_pos': 0, 'cusum_neg': 0, 'drift_detected': False,
                'drift_direction': '无', 'drift_point': '',
                'interpretation': '数据不足(需≥3批有效验证)',
                'early_warning': False, 'consecutive_low': False,
                'recommendation': '', 'n_batches': len(verified_stats_list)}

    # 目标水平: 未显式指定时取前3批(基线期)加权命中率
    target_source = 'explicit'
    if target_rate is None:
        base = verified_stats_list[:3]
        base_n = sum(int(s.get('has_pred') or 0) for s in base)
        base_h = sum(int(s.get('had_hits') or 0) for s in base)
        target_rate = (base_h / base_n) if base_n else 0.42
        target_source = 'baseline_first3'

    # 计算标准差估计 (用历史数据)
    rates = [s.get('had_rate', 0) / 100 for s in verified_stats_list if s.get('had_rate') is not None]
    if len(rates) < 2:
        sigma = 0.1  # 默认估计
    else:
        mean_r = sum(rates) / len(rates)
        sigma = math.sqrt(sum((r - mean_r) ** 2 for r in rates) / len(rates))
    sigma = max(sigma, 0.05)  # 下限5%

    cusum_pos = 0.0
    cusum_neg = 0.0
    control_limit = threshold * sigma
    # Ultra 8.0: 早期预警线 = 控制限的50% (如控制限0.30则预警线0.15)
    early_warning_limit = control_limit * 0.50
    drift_detected = False
    drift_direction = '无'
    drift_point = ''
    early_warning = False

    for s in verified_stats_list:
        actual_rate = (s.get('had_rate', 0) or 0) / 100
        deviation = target_rate - actual_rate
        cusum_pos = max(0, cusum_pos + deviation)
        cusum_neg = min(0, cusum_neg + deviation)

        if not drift_detected:
            if cusum_pos > control_limit:
                drift_detected = True
                drift_direction = '下降(准确率显著降低)'
                drift_point = s.get('verify_date', '')
            elif abs(cusum_neg) > control_limit:
                drift_detected = True
                drift_direction = '上升(准确率显著提高)'
                drift_point = s.get('verify_date', '')
        # Ultra 8.0: 早期预警 (CUSUM超过预警线但未超控制限)
        if cusum_pos > early_warning_limit and not drift_detected:
            early_warning = True

    # Ultra 8.0: 连续低命中检测 (最近3批命中率均<40%)
    consecutive_low = False
    recent_rates = [(s.get('had_rate', 0) or 0) / 100 for s in verified_stats_list[-3:]]
    if len(recent_rates) >= 3 and all(r < 0.40 for r in recent_rates):
        consecutive_low = True

    # 生成可操作建议
    recommendation = ''
    if drift_detected and '下降' in drift_direction:
        recommendation = '⚠️ 建议降权Power/Elo源(偏向市场赔率), 并触发模型重标定'
    elif consecutive_low:
        recommendation = '⚠️ 连续3批命中率<40%, 建议触发模型重标定(重新标定联赛参数+赔率区间)'
    elif early_warning:
        recommendation = '⚡ CUSUM接近控制限, 建议降权Power/Elo源(增加市场赔率权重)'

    if drift_detected:
        interp = f"检测到模型漂移: {drift_direction}, 起始点: {drift_point}"
        if recommendation:
            interp += f" | {recommendation}"
    elif consecutive_low:
        interp = f"模型稳定(CUSUM={cusum_pos:.2f}/{cusum_neg:.2f}, 控制限={control_limit:.2f}) | {recommendation}"
    elif early_warning:
        interp = f"⚠️ 早期预警(CUSUM={cusum_pos:.2f}, 预警线={early_warning_limit:.2f}, 控制限={control_limit:.2f}) | {recommendation}"
    else:
        interp = f"模型稳定(CUSUM={cusum_pos:.2f}/{cusum_neg:.2f}, 控制限={control_limit:.2f})"

    return {
        'cusum_pos': round(cusum_pos, 4),
        'cusum_neg': round(cusum_neg, 4),
        'drift_detected': drift_detected,
        'drift_direction': drift_direction,
        'drift_point': drift_point,
        'control_limit': round(control_limit, 4),
        'early_warning': early_warning,
        'consecutive_low': consecutive_low,
        'recommendation': recommendation,
        'interpretation': interp,
        'target_rate': round(target_rate, 4),
        'target_source': target_source,
        'n_batches': len(verified_stats_list),
    }


def cusum_metric_drift(verified_stats_list, metric='rps', target=None,
                       threshold=3.0):
    """proper score (RPS / Log Loss) 的 CUSUM 漂移检测 — Ultra 18.0

    命中率版 CUSUM 的盲区: 命中率只看 argmax 对错, 对"概率质量"不敏感
    (赢球但概率分配很差时命中率不变)。RPS 是 proper scoring rule,
    分数越低越好, 因此偏差方向与命中率版相反。

    Args:
        metric: 'rps' 或 'log_loss'
        target: 目标分数; None → 取前3批场次加权均值作为基线
    返回:
        {'metric','target','cusum','drift_detected','drift_direction',
         'drift_point','control_limit','sigma','n_batches','interpretation'}
    """
    series = _aggregate_stats_by_date(verified_stats_list)
    series = [s for s in series
              if s.get(metric) is not None and (s.get('has_pred') or 0) > 0]
    if len(series) < 3:
        return {'metric': metric, 'available': False,
                'interpretation': f'数据不足(需≥3批有{metric.upper()}的验证)'}

    values = [float(s[metric]) for s in series]
    weights = [max(1, int(s.get('has_pred') or 1)) for s in series]
    if target is None:
        base = series[:3]
        bw = sum(max(1, int(s.get('has_pred') or 1)) for s in base)
        target = sum(float(s[metric]) * max(1, int(s.get('has_pred') or 1))
                     for s in base) / bw
        target_source = 'baseline_first3'
    else:
        target_source = 'explicit'

    mean_v = sum(v * w for v, w in zip(values, weights)) / sum(weights)
    sigma = math.sqrt(sum(w * (v - mean_v) ** 2 for v, w in zip(values, weights))
                      / sum(weights))
    sigma = max(sigma, 0.01)
    limit = threshold * sigma

    cusum = 0.0
    detected = False
    point = ''
    for s in series:
        # 分数高于目标 = 退化
        cusum = max(0.0, cusum + (float(s[metric]) - target))
        if not detected and cusum > limit:
            detected = True
            point = s.get('verify_date', '')

    interp = (f"{metric.upper()} CUSUM={cusum:.4f}/控制限={limit:.4f} "
              f"(目标={target:.4f}, {target_source}, {len(series)}批)")
    if detected:
        interp = f"检测到{metric.upper()}漂移(变差), 起始点: {point} | " + interp

    return {
        'metric': metric, 'available': True,
        'target': round(target, 4), 'target_source': target_source,
        'cusum': round(cusum, 4), 'control_limit': round(limit, 4),
        'sigma': round(sigma, 4), 'drift_detected': detected,
        'drift_direction': '退化(分数变差)' if detected else '稳定',
        'drift_point': point, 'n_batches': len(series),
        'interpretation': interp,
    }


def _norm_cdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def _gamma_p_series(a, x, n_iter=500):
    """正则化下不完全Gamma函数 P(a,x) 的级数展开"""
    if x <= 0:
        return 0.0
    ap = a
    total = 1.0 / a
    delta = total
    for _ in range(n_iter):
        ap += 1.0
        delta *= x / ap
        total += delta
        if abs(delta) < abs(total) * 1e-14:
            break
    return total * math.exp(-x + a * math.log(x) - math.lgamma(a))


def _gamma_q_cf(a, x, n_iter=500):
    """正则化上不完全Gamma函数 Q(a,x) 的连分式展开 (Lentz)"""
    tiny = 1e-300
    b = x + 1.0 - a
    c = 1.0 / tiny
    d = 1.0 / b if abs(b) > tiny else 1.0 / tiny
    h = d
    for i in range(1, n_iter + 1):
        an = -i * (i - a)
        b += 2.0
        d = an * d + b
        if abs(d) < tiny:
            d = tiny
        c = b + an / c
        if abs(c) < tiny:
            c = tiny
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 3e-14:
            break
    return h * math.exp(-x + a * math.log(x) - math.lgamma(a))


def _chi2_sf(x, df):
    """卡方分布上尾概率 — 用于逻辑回归整体似然比检验"""
    if x <= 0 or df <= 0:
        return 1.0
    a, z = df / 2.0, x / 2.0
    if z < a + 1.0:
        return max(0.0, 1.0 - _gamma_p_series(a, z))
    return _gamma_q_cf(a, z)


def _norm_ppf(p):
    """标准正态分位数 (二分逼近, 无需 scipy)"""
    if p <= 0:
        return -8.0
    if p >= 1:
        return 8.0
    lo, hi = -8.0, 8.0
    for _ in range(80):
        mid = (lo + hi) / 2
        if _norm_cdf(mid) < p:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def _percentile_ci(boot_sorted, ci=0.95):
    B = len(boot_sorted)
    alpha = (1 - ci) / 2
    lo = boot_sorted[min(max(int(B * alpha), 0), B - 1)]
    hi = boot_sorted[min(max(int(B * (1 - alpha)), 0), B - 1)]
    return (lo, hi)


def _bca_ci(theta_hat, boot_sorted, jack, ci=0.95):
    """BCa (bias-corrected and accelerated) 置信区间

    相对 percentile 的两处校正:
      z0 — 偏差校正: bootstrap 分布中位数相对观测值的偏移
      a  — 加速度: 由 jackknife 留一法估计的偏度
    返回 ((lo, hi), z0, a)
    """
    B = len(boot_sorted)
    if B < 100 or not jack:
        return _percentile_ci(boot_sorted, ci), 0.0, 0.0
    less = sum(1 for b in boot_sorted if b < theta_hat)
    prop = min(max(less / B, 1 / (2 * B)), 1 - 1 / (2 * B))
    z0 = _norm_ppf(prop)
    n = len(jack)
    jbar = sum(jack) / n
    num = sum((jbar - j) ** 3 for j in jack)
    den = 6 * (sum((jbar - j) ** 2 for j in jack) ** 1.5)
    a = num / den if den > 0 else 0.0
    alpha = (1 - ci) / 2

    def _q(p):
        zq = _norm_ppf(p)
        denom = 1 - a * (z0 + zq)
        if abs(denom) < 1e-9:
            denom = 1e-9
        adj = _norm_cdf(z0 + (z0 + zq) / denom)
        idx = min(max(int(adj * B), 0), B - 1)
        return boot_sorted[idx]

    return (_q(alpha), _q(1 - alpha)), z0, a


def bootstrap_confidence_interval(hits, total, n_bootstrap=10000, ci=0.95, seed=42):
    """Bootstrap 置信区间 — Ultra 15.0 升级

    在旧 percentile 法基础上补齐:
      - BCa 区间(偏差 z0 + jackknife 加速度 a 校正), 作为主口径
      - percentile / BCa / Wilson 三方对比
      - seed 可配置(默认42可复现)

    参数:
        hits: 命中次数; total: 总场次
        n_bootstrap: 重采样次数; ci: 置信水平; seed: 随机种子
    返回:
        {'point_estimate','ci_lower','ci_upper','ci_width','interpretation',
         'percentile','bca','wilson','z0','acceleration','n_bootstrap','seed'}
        其中 ci_lower/ci_upper 采用 BCa 口径(向后兼容旧字段)。
    """
    if total == 0:
        return {'point_estimate': 0, 'ci_lower': 0, 'ci_upper': 1,
                'ci_width': 1, 'interpretation': '无数据',
                'percentile': (0, 1), 'bca': (0, 1), 'wilson': (0, 1),
                'z0': 0.0, 'acceleration': 0.0,
                'n_bootstrap': n_bootstrap, 'seed': seed}

    import random
    rnd = random.Random(seed)

    point_est = hits / total
    sample = [1] * hits + [0] * (total - hits)

    boot_rates = []
    for _ in range(n_bootstrap):
        boot_rates.append(sum(rnd.choices(sample, k=total)) / total)
    boot_rates.sort()

    pct_lo, pct_hi = _percentile_ci(boot_rates, ci)
    # jackknife 留一法: 去掉第 i 个观测后的命中率
    jack = [(hits - x) / (total - 1) for x in sample] if total > 1 else [point_est]
    (bca_lo, bca_hi), z0, a = _bca_ci(point_est, boot_rates, jack, ci)
    w_lo, w_hi = _wilson_ci(hits, total)

    ci_lower, ci_upper = bca_lo, bca_hi
    ci_width = ci_upper - ci_lower

    if ci_width < 0.10:
        reliability = '高精度估计'
    elif ci_width < 0.20:
        reliability = '中精度估计'
    else:
        reliability = '低精度(样本量不足)'

    interp = (f"命中率{point_est*100:.1f}% (BCa {int(ci*100)}%CI: "
              f"{ci_lower*100:.0f}%-{ci_upper*100:.0f}%), {reliability}")

    return {
        'point_estimate': round(point_est, 4),
        'ci_lower': round(ci_lower, 4),
        'ci_upper': round(ci_upper, 4),
        'ci_width': round(ci_width, 4),
        'interpretation': interp,
        'percentile': (round(pct_lo, 4), round(pct_hi, 4)),
        'bca': (round(bca_lo, 4), round(bca_hi, 4)),
        'wilson': (round(w_lo, 4), round(w_hi, 4)),
        'z0': round(z0, 4),
        'acceleration': round(a, 4),
        'n_bootstrap': n_bootstrap,
        'seed': seed,
    }


def bootstrap_metrics(verified_matches, n_bootstrap=2000, ci=0.95, seed=42):
    """指标级 Bootstrap CI — Ultra 15.0 新增

    以"整场"为重采样单位(保持每场概率向量/玩法完整), 给出核心指标的区间:
      HAD命中率 / HHAD命中率 / RPS / Log Loss / Brier / macro-F1
    每指标输出 mean + percentile + BCa 三种口径。

    命中率类指标回答"估计有多准", 指标级 CI 回答"模型与市场的差距是否真实":
    若模型 Log Loss 的 CI 与市场重叠, 则差异不可采信。
    """
    import random

    DIRS = ['胜', '平', '负']
    rows = []
    for v in verified_matches:
        if v.get('had_hit') is None:
            continue
        p = None
        try:
            p = [float(x.strip().rstrip('%')) / 100
                 for x in str(v.get('pred_had_p', '')).split('/')]
            if len(p) != 3 or max(p) <= 0:
                p = None
        except Exception:
            p = None
        if p:
            s = sum(p)
            p = [x / s for x in p]
        actual = v.get('actual_had')
        ai = DIRS.index(actual) if actual in DIRS else None
        predicted = v.get('pred_had_dir')
        pi = DIRS.index(predicted) if predicted in DIRS else None
        rows.append({
            'hit': 1 if v.get('had_hit') else 0,
            'hhad_hit': (1 if v.get('hhad_hit') else 0) if v.get('hhad_hit') is not None else None,
            'p': p, 'ai': ai, 'pi': pi,
        })
    n = len(rows)
    if n < 10:
        return {'available': False, 'note': f'样本不足(n={n})'}

    def _metrics(idxs):
        """对给定下标集合计算全部指标"""
        hits = 0
        hh_n = hh_h = 0
        ll_s = rps_s = br_s = 0.0
        pn = 0
        cm = [[0] * 3 for _ in range(3)]
        cm_n = 0
        for i in idxs:
            r = rows[i]
            hits += r['hit']
            if r['hhad_hit'] is not None:
                hh_n += 1
                hh_h += r['hhad_hit']
            p, ai = r['p'], r['ai']
            if p and ai is not None:
                pn += 1
                ll_s += -math.log(max(p[ai], 1e-12))
                cum_p = [p[0], p[0] + p[1], 1.0]
                cum_o = [1.0 if ai == 0 else 0.0, 1.0 if ai <= 1 else 0.0, 1.0]
                rps_s += sum((a - b) ** 2 for a, b in zip(cum_p, cum_o)) / 2
                br_s += sum((p[k] - (1.0 if k == ai else 0.0)) ** 2 for k in range(3))
                if r['pi'] is not None:
                    cm[r['pi']][ai] += 1
                    cm_n += 1
        m = len(idxs)
        # macro-F1
        f1s = []
        for d in range(3):
            tp = cm[d][d]
            pred = sum(cm[d])
            supp = sum(cm[k][d] for k in range(3))
            prec = tp / pred if pred else 0.0
            rec = tp / supp if supp else 0.0
            f1s.append(2 * prec * rec / (prec + rec) if prec + rec > 0 else 0.0)
        return {
            'had_hit_rate': hits / m if m else None,
            'hhad_hit_rate': hh_h / hh_n if hh_n else None,
            'rps': rps_s / pn if pn else None,
            'log_loss': ll_s / pn if pn else None,
            'brier': br_s / pn if pn else None,
            'macro_f1': sum(f1s) / 3 if cm_n else None,
        }

    rnd = random.Random(seed)
    obs = _metrics(range(n))
    boots = {k: [] for k in obs}
    for _ in range(n_bootstrap):
        idxs = rnd.choices(range(n), k=n)
        m = _metrics(idxs)
        for k, val in m.items():
            if val is not None:
                boots[k].append(val)
    for k in boots:
        boots[k].sort()

    # jackknife 留一法 (每指标独立, 仅 n 次重算)
    jacks = {k: [] for k in obs}
    for i in range(n):
        idxs = [j for j in range(n) if j != i]
        m = _metrics(idxs)
        for k, val in m.items():
            if val is not None:
                jacks[k].append(val)

    out = {'available': True, 'n': n, 'n_bootstrap': n_bootstrap, 'metrics': {}}
    for k in obs:
        if obs[k] is None or len(boots[k]) < 100:
            continue
        pct = _percentile_ci(boots[k], ci)
        (bca, z0, a) = _bca_ci(obs[k], boots[k], jacks[k], ci)
        out['metrics'][k] = {
            'mean': round(obs[k], 4),
            'percentile': (round(pct[0], 4), round(pct[1], 4)),
            'bca': (round(bca[0], 4), round(bca[1], 4)),
            'z0': round(z0, 4), 'acceleration': round(a, 4),
        }
    return out

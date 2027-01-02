"""verification.stats_calibration — 从 verification.stats 按主题拆分的纯统计函数。"""

import json
import math
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from engine.formatting import parse_pct_triple, stars_to_score
from verification.directions import norm_dir as _norm_dir
from verification.db_utils import latest_verified_history_filter
from verification.paths import DB_PATH, PREDICTIONS_DIR
from engine.bayesian_stats import (  # noqa: F401
    _beta_cdf, _beta_pdf, _beta_ppf, _betacf, bayesian_hit_rate, beta_cdf,
)
from verification.stats_common import _CAL_DIRS, _CAL_HDIRS  # noqa: F401
from verification.stats_diagnostics import _chi2_sf
from verification.stats_skills import _wilson_interval
from storage.sqlite import connect_uri

def _logit(p):
    p = min(max(float(p), 1e-6), 1 - 1e-6)
    return math.log(p / (1 - p))


def _sigmoid(x):
    if x >= 0:
        return 1.0 / (1.0 + math.exp(-x))
    z = math.exp(x)
    return z / (1.0 + z)


def _cal_parse_probs(raw):
    """'45%/28%/27%' → 归一化概率列表; 非法返回 None (统一严格解析入口)"""
    return parse_pct_triple(raw)


def _cal_bin_stats(pairs, n_bins=5, adaptive=False, min_per_bin=5):
    """(预测概率, 命中) 分箱统计 — 每箱带 Wilson 95%CI

    adaptive=True 时按等频分箱(每箱至少 min_per_bin 场), 避免等宽分箱在
    小样本下出现 1 场或 60 场的极端不均衡。
    """
    if not pairs:
        return [], 0.0, 0.0, 0

    groups = []
    if adaptive:
        srt = sorted(pairs, key=lambda x: x[0])
        k = max(1, min(n_bins, len(srt) // max(1, min_per_bin)))
        size = len(srt) / k
        for i in range(k):
            lo = int(round(i * size))
            hi = int(round((i + 1) * size)) if i < k - 1 else len(srt)
            part = srt[lo:hi]
            if part:
                groups.append((f"{part[0][0]*100:.0f}%-{part[-1][0]*100:.0f}%", part))
    else:
        buckets = {}
        for pr, hit in pairs:
            b = min(int(pr * n_bins), n_bins - 1)
            buckets.setdefault(b, []).append((pr, hit))
        for b in sorted(buckets):
            groups.append((f"{int(b * 100 / n_bins)}%-{int((b + 1) * 100 / n_bins)}%",
                           buckets[b]))

    bins, ece_sum, mce, total = [], 0.0, 0.0, 0
    for label, arr in groups:
        n = len(arr)
        mean_pred = sum(x[0] for x in arr) / n
        hits = sum(x[1] for x in arr)
        actual = hits / n
        gap = actual - mean_pred
        lo, hi = _wilson_interval(hits, n)
        bins.append({
            'bin_range': label,
            'count': n,
            'mean_pred': round(mean_pred, 4),
            'actual_rate': round(actual, 4),
            'gap': round(gap, 4),
            'ci95': [round(lo, 4), round(hi, 4)],
            'ci_excludes_pred': bool(hi < mean_pred or lo > mean_pred),
        })
        ece_sum += n * abs(gap)
        mce = max(mce, abs(gap))
        total += n
    return bins, (ece_sum / total if total else 0.0), mce, total


def _hosmer_lemeshow(pairs, n_bins=10):
    """Hosmer-Lemeshow 拟合优度检验 — 校准偏差的整体显著性"""
    bins, _, _, _ = _cal_bin_stats(pairs, n_bins=n_bins)
    if len(bins) < 3:
        return None, None, None
    chi2 = 0.0
    for b in bins:
        n = b['count']
        obs = b['actual_rate'] * n
        exp = b['mean_pred'] * n
        if exp > 1e-9 and (n - exp) > 1e-9:
            chi2 += (obs - exp) ** 2 / exp + ((n - obs) - (n - exp)) ** 2 / (n - exp)
    df = len(bins) - 2
    return round(chi2, 4), df, round(_chi2_sf(chi2, df), 4)


def _calibration_slope_intercept(pairs):
    """校准斜率/截距 (logistic: y ~ logit(p))

    完美校准时 slope=1, intercept=0。斜率<1 表示预测过于极端(过度自信),
    斜率>1 表示预测过于保守。用 Wald z 检验 slope=1。

    数值稳定性: 小样本近分离时 Hessian 趋近奇异, Newton 步长会爆炸
    (曾出现 slope=-1109.8 而 z=1.5 的病态值)。因此加阻尼步长裁剪、
    最小行列式门槛、参数边界与收敛校验; 不可靠时返回 None, 不输出伪精确数字。
    """
    if len(pairs) < 10:
        return None
    xs = [_logit(p) for p, _ in pairs]
    ys = [y for _, y in pairs]
    b0, b1 = 0.0, 1.0
    det = h00 = 0.0
    converged = False
    for _ in range(50):
        g0 = g1 = h00 = h01 = h11 = 0.0
        for x, y in zip(xs, ys):
            pr = _sigmoid(b0 + b1 * x)
            w = pr * (1 - pr)
            g0 += y - pr
            g1 += (y - pr) * x
            h00 += w
            h01 += w * x
            h11 += w * x * x
        det = h00 * h11 - h01 * h01
        if not math.isfinite(det) or abs(det) < 1e-8:
            break
        d0 = (h11 * g0 - h01 * g1) / det
        d1 = (-h01 * g0 + h00 * g1) / det
        if not (math.isfinite(d0) and math.isfinite(d1)):
            break
        # 阻尼裁剪: 单步参数增量不超过 1, 防止近分离时一步跳出合理区间
        scale = max(1.0, abs(d0), abs(d1))
        d0, d1 = d0 / scale, d1 / scale
        b0 += d0
        b1 += d1
        if abs(b0) > 20.0 or abs(b1) > 10.0:
            break
        if abs(d0) < 1e-10 and abs(d1) < 1e-10:
            converged = True
            break
    if not converged or not math.isfinite(det) or det <= 0 or abs(b1) > 10.0:
        return None
    se1 = math.sqrt(h00 / det) if h00 > 0 else None
    if se1 is None or not math.isfinite(se1) or se1 <= 0:
        return None
    z = (b1 - 1.0) / se1
    return {
        'intercept': round(b0, 4),
        'slope': round(b1, 4),
        'slope_se': round(se1, 4),
        'slope_z': round(z, 3),
        'significant': bool(abs(z) > 1.96),
        'converged': converged,
    }


def _spiegelhalter_z(pairs):
    """Spiegelhalter Z — 校准偏差的总体检验 (|Z|>1.96 显著)"""
    num = den = 0.0
    for p, y in pairs:
        pr = min(max(p, 1e-6), 1 - 1e-6)
        num += (y - pr) * (1 - 2 * pr)
        den += (1 - 2 * pr) ** 2 * pr * (1 - pr)
    if den <= 0:
        return None
    return round(num / math.sqrt(den), 4)


def _fit_platt(pairs):
    """Platt 缩放 y ~ sigmoid(a*logit(p)+b), Newton-Raphson"""
    a, b = 1.0, 0.0
    for _ in range(100):
        g0 = g1 = h00 = h01 = h11 = 0.0
        for p, y in pairs:
            x = _logit(p)
            pr = _sigmoid(a * x + b)
            w = pr * (1 - pr)
            g0 += (y - pr) * x
            g1 += (y - pr)
            h00 += w * x * x
            h01 += w * x
            h11 += w
        det = h00 * h11 - h01 * h01
        if abs(det) < 1e-14:
            break
        a += (h11 * g0 - h01 * g1) / det
        b += (-h01 * g0 + h00 * g1) / det
    return a, b


def _platt_logloss(pairs, a, b):
    if not pairs:
        return None
    s = 0.0
    for p, y in pairs:
        pr = min(max(_sigmoid(a * _logit(p) + b), 1e-9), 1 - 1e-9)
        s += -(y * math.log(pr) + (1 - y) * math.log(1 - pr))
    return s / len(pairs)


def _recalibration_check(pairs, folds=5, min_n=30):
    """重校准可行性: 拟合 Platt 并用分块交叉验证判断是否值得上线

    只有交叉验证同时改善 ECE 与 Log Loss 才建议上线, 否则明确输出"维持现状"。
    """
    if len(pairs) < min_n:
        return {'available': False,
                'reason': f'样本不足(n={len(pairs)}<{min_n}), 不做重校准拟合'}
    a, b = _fit_platt(pairs)
    ll_raw = _platt_logloss(pairs, 1.0, 0.0)
    ll_re = _platt_logloss(pairs, a, b)

    # 分块交叉验证: 按记录顺序切块(验证通常按日期排序), 避免随机泄漏
    order = list(pairs)
    size = max(1, len(order) // folds)
    cv_raw, cv_re = [], []
    for i in range(folds):
        lo = i * size
        hi = (i + 1) * size if i < folds - 1 else len(order)
        te = order[lo:hi]
        tr = order[:lo] + order[hi:]
        if not te or len(tr) < 10:
            continue
        aa, bb = _fit_platt(tr)
        for p, y in te:
            cv_raw.append((p, y))
            cv_re.append((min(max(_sigmoid(aa * _logit(p) + bb), 1e-6), 1 - 1e-6), y))

    ece_raw = _cal_bin_stats(cv_raw, n_bins=10)[1] if cv_raw else None
    ece_re = _cal_bin_stats(cv_re, n_bins=10)[1] if cv_re else None
    ece_delta = (ece_re - ece_raw) if (ece_raw is not None and ece_re is not None) else None
    cv_ll_raw = _platt_logloss(cv_raw, 1.0, 0.0) if cv_raw else None
    cv_ll_re = _platt_logloss(cv_re, 1.0, 0.0) if cv_re else None
    cv_ll_delta = (cv_ll_re - cv_ll_raw) if (cv_ll_raw is not None and cv_ll_re is not None) else None
    deploy = bool(ece_delta is not None and ece_delta < -0.005
                  and cv_ll_delta is not None and cv_ll_delta < 0)

    if deploy:
        reason = '交叉验证同时改善 ECE 与 Log Loss, 建议在预测端启用 Platt 概率校准'
    else:
        reason = '交叉验证未改善(或样本不足), 维持现状 — 不建议改动预测端概率'
    return {
        'available': True,
        'a': round(a, 4), 'b': round(b, 4),
        'logloss_raw': round(ll_raw, 4) if ll_raw is not None else None,
        'logloss_recal': round(ll_re, 4) if ll_re is not None else None,
        'logloss_delta': round(ll_re - ll_raw, 4) if (ll_re is not None and ll_raw is not None) else None,
        'cv_logloss_raw': round(cv_ll_raw, 4) if cv_ll_raw is not None else None,
        'cv_logloss_recal': round(cv_ll_re, 4) if cv_ll_re is not None else None,
        'cv_logloss_delta': round(cv_ll_delta, 4) if cv_ll_delta is not None else None,
        'cv_ece_raw': round(ece_raw, 4) if ece_raw is not None else None,
        'cv_ece_recal': round(ece_re, 4) if ece_re is not None else None,
        'cv_ece_delta': round(ece_delta, 4) if ece_delta is not None else None,
        'deploy': deploy,
        'reason': reason,
    }


def _iso_predict(x, xs, ys):
    """isotonic 分段线性插值"""
    if not xs or not ys:
        return None
    if x <= xs[0]:
        return ys[0]
    if x >= xs[-1]:
        return ys[-1]
    for i in range(1, len(xs)):
        if x <= xs[i]:
            x0, x1, y0, y1 = xs[i - 1], xs[i], ys[i - 1], ys[i]
            if x1 == x0:
                return y1
            return y0 + (y1 - y0) * (x - x0) / (x1 - x0)
    return ys[-1]


def evaluate_conf_calibrator(samples):
    """校验预测端 isotonic 置信度校准器的样本外表现

    预测端用 Δ=主推概率-其余方向最大概率 映射到期望命中率
    (model_upgrades_params.json 的 conf_calibrator)。此处把该映射应用到
    已验证样本, 检查"期望命中率"是否等于实际命中率。
    """
    path = os.path.join(PREDICTIONS_DIR, 'model_upgrades_params.json')
    try:
        with open(path, 'r', encoding='utf-8') as f:
            params = json.load(f)
        calib = params.get('conf_calibrator') or {}
        xs, ys = calib.get('xs'), calib.get('ys')
        if not xs or not ys:
            return {'available': False, 'reason': '未训练置信度校准器'}
    except Exception as e:
        return {'available': False, 'reason': f'读取失败: {str(e)[:60]}'}

    pairs = []
    for s in samples:
        idx = s.get('idx')
        if idx not in (0, 1, 2):
            idx = s['p'].index(max(s['p']))
        margin = s['p'][idx] - max(p for i, p in enumerate(s['p']) if i != idx)
        exp = _iso_predict(margin, xs, ys)
        if exp is None:
            continue
        pairs.append((min(max(exp, 0.0), 1.0), s['hit']))
    if len(pairs) < 10:
        return {'available': False, 'reason': f'可校验样本不足(n={len(pairs)})'}

    bins, ece, mce, n = _cal_bin_stats(pairs, n_bins=5)
    return {
        'available': True, 'n': n, 'ece': round(ece, 4), 'mce': round(mce, 4),
        'bins': bins, 'trained_n': calib.get('n'),
        'interpretation': f"置信度校准器样本外 ECE={ece:.3f} (n={n}, 训练n={calib.get('n')})",
    }


def _calibration_samples(verified_matches):
    """抽取校准样本 (方向缺失时用最大概率作为 top-label)"""
    samples = []
    for v in verified_matches:
        probs = _cal_parse_probs(v.get('pred_had_p', ''))
        actual = str(v.get('actual_had') or '').strip()
        if not probs or actual not in _CAL_DIRS:
            continue
        y = _CAL_DIRS.index(actual)
        pred_dir = str(v.get('pred_had_dir') or '').strip()
        idx = _CAL_DIRS.index(pred_dir) if pred_dir in _CAL_DIRS else probs.index(max(probs))
        score = stars_to_score(v.get('pred_had_conf'))
        hhad_probs = _cal_parse_probs(v.get('pred_hhad_p', ''))
        hhad_dir = str(v.get('pred_hhad_dir') or '').strip().replace('受让', '让')
        hhad_idx = _CAL_HDIRS.index(hhad_dir) if hhad_dir in _CAL_HDIRS else None
        hhad_actual = _norm_dir(v.get('actual_hhad'))
        samples.append({
            'p': probs, 'y': y, 'idx': idx, 'top': probs[idx],
            'hit': 1 if idx == y else 0, 'conf_score': score,
            'hhad_p': hhad_probs, 'hhad_idx': hhad_idx,
            'actual_hhad': hhad_actual,
        })
    return samples


def _calibration_core(samples, n_bins=5):
    """校准核心计算 (供当前批次与累计口径复用)"""
    if not samples:
        return {'available': False, 'reason': '无有效概率样本', 'bins': [],
                'ece': 0.0, 'mce': 0.0, 'n': 0, 'tiers': [],
                'per_class': {}, 'hhad': None, 'draw': None, 'alerts': []}

    pairs = [(s['top'], s['hit']) for s in samples]
    bins, ece, mce, n = _cal_bin_stats(pairs, n_bins)
    ad_bins, ad_ece, ad_mce, _ = _cal_bin_stats(pairs, n_bins, adaptive=True)
    slope = _calibration_slope_intercept(pairs)
    z_sp = _spiegelhalter_z(pairs)
    hl_chi2, hl_df, hl_p = _hosmer_lemeshow(pairs)

    # 类别校准 (one-vs-rest): 暴露"平局概率"等单类系统性偏差
    per_class = {}
    for ci, cname in enumerate(_CAL_DIRS):
        cpairs = [(s['p'][ci], 1 if s['y'] == ci else 0) for s in samples]
        cbins, cece, cmce, cn = _cal_bin_stats(cpairs, n_bins=5)
        mean_pred = sum(x[0] for x in cpairs) / cn
        actual_rate = sum(x[1] for x in cpairs) / cn
        per_class[cname] = {
            'n': cn, 'ece': round(cece, 4), 'mce': round(cmce, 4),
            'mean_pred': round(mean_pred, 4), 'actual_rate': round(actual_rate, 4),
            'gap': round(actual_rate - mean_pred, 4), 'bins': cbins,
        }

    # 置信度分档
    tier_defs = (('高(4.0+)', lambda s: s['conf_score'] is not None and s['conf_score'] >= 4.0),
                 ('中(2.5-3.5)', lambda s: s['conf_score'] is not None
                  and 2.5 <= s['conf_score'] < 4.0),
                 ('低(1.0-2.0)', lambda s: s['conf_score'] is not None
                  and s['conf_score'] < 2.5))
    tiers, tier_ece_num, tier_ece_den = [], 0.0, 0
    for label, fn in tier_defs:
        arr = [s for s in samples if fn(s)]
        if not arr:
            continue
        tn = len(arr)
        np_ = sum(1 for s in arr if s.get('p'))
        mean_pred = sum(s['top'] for s in arr) / tn
        hits = sum(s['hit'] for s in arr)
        actual = hits / tn
        gap = actual - mean_pred
        lo, hi = _wilson_interval(hits, tn)
        tiers.append({
            'level': label, 'n': tn, 'n_with_prob': np_, 'hits': hits,
            'mean_pred': round(mean_pred, 4), 'actual_rate': round(actual, 4),
            'gap': round(gap, 4),
            'ci95': [round(lo, 4), round(hi, 4)],
            'significant': bool(hi < mean_pred or lo > mean_pred),
        })
        tier_ece_num += np_ * abs(gap)
        tier_ece_den += np_
    tier_ece = tier_ece_num / tier_ece_den if tier_ece_den else None
    skipped_no_stars = sum(1 for s in samples if s['conf_score'] is None)
    # 与 tier_ece 同分母(有星级样本的校准误差), 供与全局 ece 同口径比较
    starred_pairs = [(s['top'], s['hit']) for s in samples if s['conf_score'] is not None]
    _, ece_starred, _, n_starred = (
        _cal_bin_stats(starred_pairs, n_bins) if starred_pairs else (None, None, None, 0))

    # HHAD 校准
    hhad = None
    hpairs = []
    for s in samples:
        if not s['hhad_p'] or s['actual_hhad'] not in _CAL_DIRS:
            continue
        hidx = s.get('hhad_idx')
        if hidx is None:
            hidx = s['hhad_p'].index(max(s['hhad_p']))
        hpairs.append((s['hhad_p'][hidx], 1 if hidx == _CAL_DIRS.index(s['actual_hhad']) else 0))
    if hpairs:
        hbins, hece, hmce, hn = _cal_bin_stats(hpairs, n_bins=5)
        hhad = {'n': hn, 'ece': round(hece, 4), 'mce': round(hmce, 4), 'bins': hbins}

    # 平局概率校准 (模型从不预测平局, 但平局概率本身必须校准)
    dp = [(s['p'][1], 1 if s['y'] == 1 else 0) for s in samples]
    dmean = sum(x[0] for x in dp) / len(dp)
    dactual = sum(x[1] for x in dp) / len(dp)
    dlo, dhi = _wilson_interval(int(round(dactual * len(dp))), len(dp))
    draw = {'n': len(dp), 'mean_pred': round(dmean, 4),
            'actual_rate': round(dactual, 4), 'gap': round(dactual - dmean, 4),
            'ci95': [round(dlo, 4), round(dhi, 4)]}

    # 偏差方向
    overall_pred = sum(b['mean_pred'] * b['count'] for b in bins) / n
    overall_actual = sum(b['actual_rate'] * b['count'] for b in bins) / n
    if overall_actual - overall_pred > 0.05:
        bias = '低估概率(保守)'
    elif overall_actual - overall_pred < -0.05:
        bias = '高估概率(激进)'
    else:
        bias = '无系统性偏差'

    # 严谨判定: ECE 好还必须整体显著性检验通过
    calibration_significant = bool(
        (slope or {}).get('significant')
        or (z_sp is not None and abs(z_sp) > 1.96)
        or (hl_p is not None and hl_p < 0.05))
    if ece < 0.05:
        grade = '优秀'
    elif ece < 0.10:
        grade = '良好'
    elif ece < 0.15:
        grade = '一般'
    else:
        grade = '需校准'
    reliable = bool(ece < 0.10 and not calibration_significant)

    recal = _recalibration_check(pairs)
    conf_cal = evaluate_conf_calibrator(samples)

    alerts = []
    for t in tiers:
        if t['n'] >= 10 and t['gap'] <= -0.10:
            alerts.append({
                'level': 'warning' if t['significant'] else 'info',
                'message': f"{t['level']}档{'显著' if t['significant'] else ''}高估 "
                           f"{-t['gap']*100:.1f}pp (预测{t['mean_pred']*100:.1f}% vs "
                           f"实际{t['actual_rate']*100:.1f}%, n={t['n']})"})
    if draw['gap'] <= -0.03:
        alerts.append({'level': 'warning',
                       'message': f"平局概率高估 {-draw['gap']*100:.1f}pp "
                                  f"(预测{draw['mean_pred']*100:.1f}% vs "
                                  f"实际{draw['actual_rate']*100:.1f}%)"})
    sig_bins = [b for b in bins if b['ci_excludes_pred']]
    if sig_bins:
        alerts.append({'level': 'warning',
                       'message': '概率箱 %s 的 95%%CI 未覆盖预测值, 存在显著局部偏差'
                                  % '/'.join(b['bin_range'] for b in sig_bins)})
    if recal.get('available') and not recal.get('deploy'):
        alerts.append({'level': 'info',
                       'message': '重校准交叉验证未改善, 维持现状(不改预测端概率)'})

    tier_ece_text = f'{tier_ece:.3f}' if tier_ece is not None else 'N/A(无有效星级)'
    interp = (f"校准{grade}(ECE={ece:.3f}, 等频ECE={ad_ece:.3f}), {bias}, "
              f"样本{n}场, 置信度分档ECE={tier_ece_text}")
    if calibration_significant:
        interp += ', ⚠整体校准检验显著偏离'

    return {
        'available': True,
        'n': n,
        'n_bins': n_bins,
        'bins': bins,
        'ece': round(ece, 4),
        'mce': round(mce, 4),
        'adaptive_bins': ad_bins,
        'ece_adaptive': round(ad_ece, 4),
        'mce_adaptive': round(ad_mce, 4),
        'slope': slope,
        'spiegelhalter_z': z_sp,
        'hl': {'chi2': hl_chi2, 'df': hl_df, 'p': hl_p},
        'tiers': tiers,
        'tier_ece': round(tier_ece, 4) if tier_ece is not None else None,
        'ece_starred': round(ece_starred, 4) if ece_starred is not None else None,
        'n_starred': n_starred,
        'skipped_no_stars': skipped_no_stars,
        'per_class': per_class,
        'hhad': hhad,
        'draw': draw,
        'recalibration': recal,
        'conf_calibrator': conf_cal,
        'alerts': alerts,
        'reliable': reliable,
        'bias': bias,
        'calibration_significant': calibration_significant,
        'interpretation': interp,
    }


def load_calibration_history(exclude_date=None, limit=500):
    """从 regression.db 只读加载历史验证记录, 供累计校准分析"""
    if not os.path.exists(DB_PATH):
        return []
    try:
        uri = Path(DB_PATH).resolve().as_uri() + '?mode=ro'
        latest_history = latest_verified_history_filter()
        sql = ('SELECT verify_date, pred_had_dir, pred_had_p, pred_had_conf, '
               'pred_hhad_dir, pred_hhad_p, actual_had, actual_hhad '
               'FROM verify_history WHERE actual_had IN (?,?,?) AND ' + latest_history)
        params = list(_CAL_DIRS)
        if exclude_date:
            sql += ' AND verify_date != ?'
            params.append(exclude_date)
        sql += ' ORDER BY verify_date DESC, match_key DESC LIMIT ?'
        params.append(limit)
        with closing(connect_uri(uri)) as conn:
            conn.row_factory = sqlite3.Row
            rows = [dict(r) for r in conn.execute(sql, params)]
        rows.reverse()  # 恢复时间正序, 供分块交叉验证使用
        return rows
    except Exception:
        return []


def calibration_analysis(verified_matches, n_bins=5, history=None):
    """概率校准分析 (Ultra 19.0)

    将预测按概率分箱, 对比"预测概率"与"实际命中率"。校准良好的模型,
    "预测70%"的比赛应该真的有约70%的命中率。

    升级点:
        1. 每箱 Wilson 95%CI, 标记偏差是否显著
        2. 整体检验: 校准斜率/截距 + Spiegelhalter Z + Hosmer-Lemeshow χ²
        3. 三类 one-vs-rest 校准 (暴露平局概率系统性高估)
        4. 置信度三星档 / HHAD 分层校准
        5. 等频分箱对照 (小样本更稳健)
        6. Platt 重校准 + 分块交叉验证, 明确"是否值得上线"
        7. 预测端 isotonic 置信度校准器样本外校验
        8. history 传入时输出累计口径 (current + history)

    参数:
        verified_matches: 验证结果列表
        n_bins: 等宽分箱数 (默认5)
        history: 历史记录列表 (可选, 用于累计校准)
    返回: dict (见 _calibration_core) + 可选 cumulative
    """
    result = _calibration_core(_calibration_samples(verified_matches), n_bins)
    if history:
        hist_samples = _calibration_samples(history)
        if hist_samples:
            result['cumulative'] = _calibration_core(
                hist_samples + _calibration_samples(verified_matches), n_bins)
    return result

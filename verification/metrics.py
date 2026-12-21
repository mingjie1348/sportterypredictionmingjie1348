"""verification.metrics — 端到端概率评估 (纯函数, 无 IO)

统一 HAD/HHAD 多分类评估口径, 避免各脚本各算一套:
  - Brier: 对 K 类求和 (0 最好, 2 最差)
  - RPS:   累计秩概率得分, 除以 K-1 (0 最好)
  - NLL:   -log p(实际类)
  - ECE:   top-label 置信度分箱校准误差 (等宽, 默认 10 桶)
  - 命中率 / 平均置信度 / 类别可靠性 (预测均值 vs 实际频率)

缺失值不估算: 概率非法 (长度不符/负数/和为0) 由调用方过滤。
"""
from __future__ import annotations

import math
import random

_CLIP = 1e-12


def _valid(probs):
    if not isinstance(probs, (list, tuple)) or len(probs) < 2:
        return None
    out = []
    for p in probs:
        try:
            v = float(p)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(v) or v < 0:
            return None
        out.append(v)
    s = sum(out)
    if s <= 0:
        return None
    return [v / s for v in out]


def multiclass_metrics(items):
    """items: [(probs, y)] → dict(n, brier, rps, nll, hit, conf); n=0 返回 None 指标。"""
    rows = []
    for probs, y in items:
        p = _valid(probs)
        if p is None or not isinstance(y, int) or not 0 <= y < len(p):
            continue
        rows.append((p, y))
    n = len(rows)
    if n == 0:
        return {'n': 0, 'brier': None, 'rps': None, 'nll': None,
                'hit': None, 'conf': None}
    k = len(rows[0][0])
    brier = rps = nll = hit = conf = 0.0
    for p, y in rows:
        brier += sum((p[i] - (1.0 if i == y else 0.0)) ** 2 for i in range(k))
        cum_p = cum_y = 0.0
        for i in range(k - 1):
            cum_p += p[i]
            cum_y += 1.0 if y == i else 0.0
            rps += (cum_p - cum_y) ** 2 / (k - 1)
        nll -= math.log(max(p[y], _CLIP))
        top = max(range(k), key=lambda i: p[i])
        hit += 1.0 if top == y else 0.0
        conf += p[top]
    return {
        'n': n,
        'brier': round(brier / n, 6),
        'rps': round(rps / n, 6),
        'nll': round(nll / n, 6),
        'hit': round(hit / n, 6),
        'conf': round(conf / n, 6),
    }


def _wilson_ci(k, n, z=1.96):
    """命中 k/n 的 Wilson 95%CI; 小样本下比正态近似可靠。"""
    if n <= 0:
        return None
    p = k / n
    denom = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(0.0, center - half), min(1.0, center + half)


def ece_top(items, bins=10):
    """top-label ECE + 分桶明细 (含各桶命中率 Wilson CI)。"""
    rows = []
    for probs, y in items:
        p = _valid(probs)
        if p is None or not isinstance(y, int) or not 0 <= y < len(p):
            continue
        top = max(range(len(p)), key=lambda i: p[i])
        rows.append((p[top], 1.0 if top == y else 0.0))
    n = len(rows)
    if n == 0 or bins <= 0:
        return {'n': 0, 'ece': None, 'bins': []}
    width = 1.0 / bins
    buckets = [{'lo': round(i * width, 4), 'hi': round((i + 1) * width, 4),
                'n': 0, 'conf': 0.0, 'acc': 0.0} for i in range(bins)]
    for conf, correct in rows:
        idx = min(bins - 1, max(0, int(conf / width)))
        b = buckets[idx]
        b['n'] += 1
        b['conf'] += conf
        b['acc'] += correct
    ece = 0.0
    out_bins = []
    for b in buckets:
        if b['n']:
            conf_avg = b['conf'] / b['n']
            acc_avg = b['acc'] / b['n']
            ece += b['n'] / n * abs(conf_avg - acc_avg)
            ci = _wilson_ci(b['acc'], b['n'])
            out_bins.append({'lo': b['lo'], 'hi': b['hi'], 'n': b['n'],
                             'conf': round(conf_avg, 4), 'acc': round(acc_avg, 4),
                             'gap': round(conf_avg - acc_avg, 4),
                             'acc_ci': [round(ci[0], 4), round(ci[1], 4)]})
    return {'n': n, 'ece': round(ece, 6), 'bins': out_bins}


def ece_bootstrap_ci(items, reps=1000, seed=42):
    """top-label ECE 的点估计与百分位 bootstrap 95%CI (重采样场次)。"""
    rows = []
    for probs, y in items:
        p = _valid(probs)
        if p is None or not isinstance(y, int) or not 0 <= y < len(p):
            continue
        rows.append((p, y))
    n = len(rows)
    if n == 0:
        return {'n': 0, 'ece': None, 'lo': None, 'hi': None}
    point = ece_top(rows)['ece']
    if n < 2 or reps <= 0:
        return {'n': n, 'ece': point, 'lo': None, 'hi': None}
    rng = random.Random(seed)
    vals = []
    for _ in range(reps):
        sample = [rows[rng.randrange(n)] for _ in range(n)]
        vals.append(ece_top(sample)['ece'])
    vals.sort()
    lo = vals[int(0.025 * reps)]
    hi = vals[min(reps - 1, int(0.975 * reps))]
    return {'n': n, 'ece': point, 'lo': round(lo, 6), 'hi': round(hi, 6)}


def class_reliability(items):
    """逐类可靠性: 预测均值 vs 实际频率 (平局偏差诊断用)。"""
    rows = [(p, y) for p, y in
            ((_valid(pr), y) for pr, y in items) if p is not None]
    k = len(rows[0][0]) if rows else 3
    out = []
    for i in range(k):
        n = len(rows)
        pred = sum(p[i] for p, _ in rows) / n if n else None
        act = sum(1.0 for _, y in rows if y == i) / n if n else None
        out.append({
            'class': i, 'n': n,
            'pred': round(pred, 4) if pred is not None else None,
            'actual': round(act, 4) if act is not None else None,
            'gap': round(pred - act, 4) if n else None,
        })
    return out


def paired_bootstrap(diffs, reps=1000, seed=42):
    """配对差均值 + 百分位 95%CI; 零方差返回 (mean, None, None)。"""
    n = len(diffs)
    if n == 0:
        return None, None, None
    mean = sum(diffs) / n
    if max(diffs) - min(diffs) < 1e-12:
        return mean, None, None
    rng = random.Random(seed)
    means = []
    for _ in range(reps):
        s = 0.0
        for _ in range(n):
            s += diffs[rng.randrange(n)]
        means.append(s / n)
    means.sort()
    lo = means[int(0.025 * reps)]
    hi = means[min(reps - 1, int(0.975 * reps))]
    return mean, lo, hi


def per_sample_losses(probs_a, probs_b, y):
    """同一场两套概率的 (dBrier, dRPS, dNLL), 正=后者更差。"""
    pa, pb = _valid(probs_a), _valid(probs_b)
    if pa is None or pb is None or len(pa) != len(pb):
        return None
    k = len(pa)
    ya = [1.0 if i == y else 0.0 for i in range(k)]

    def _brier(p):
        return sum((p[i] - ya[i]) ** 2 for i in range(k))

    def _rps(p):
        cp = cy = s = 0.0
        for i in range(k - 1):
            cp += p[i]
            cy += 1.0 if y == i else 0.0
            s += (cp - cy) ** 2 / (k - 1)
        return s

    return (_brier(pb) - _brier(pa),
            _rps(pb) - _rps(pa),
            -math.log(max(pb[y], _CLIP)) + math.log(max(pa[y], _CLIP)))

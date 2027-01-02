"""engine.bayesian_stats — Beta 分布与贝叶斯命中率纯函数 (从 verification.stats 下沉)。"""
from __future__ import annotations

import math

def _betacf(a, b, x, n_iter=300):
    """不完全Beta函数的连分式展开 (Lentz算法) — 数值稳定"""
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < 1e-300:
        d = 1e-300
    d = 1.0 / d
    h = d
    for k in range(1, n_iter + 1):
        m2 = 2 * k
        aa = k * (b - k) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < 1e-300:
            d = 1e-300
        c = 1.0 + aa / c
        if abs(c) < 1e-300:
            c = 1e-300
        d = 1.0 / d
        h *= d * c
        aa = -(a + k) * (qab + k) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < 1e-300:
            d = 1e-300
        c = 1.0 + aa / c
        if abs(c) < 1e-300:
            c = 1e-300
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 3e-14:
            break
    return h


def _beta_cdf(x, a, b):
    """正则化不完全Beta函数 I_x(a,b) — 精确CDF"""
    if x <= 0:
        return 0.0
    if x >= 1:
        return 1.0
    ln_bt = (math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b)
             + a * math.log(x) + b * math.log1p(-x))
    bt = math.exp(ln_bt)
    if x < (a + 1.0) / (a + b + 2.0):
        return bt * _betacf(a, b, x) / a
    return 1.0 - bt * _betacf(b, a, 1.0 - x) / b


def _beta_pdf(x, a, b):
    """Beta(a,b) 概率密度 (闭式, 供牛顿收尾使用)"""
    if x <= 0.0 or x >= 1.0:
        return 0.0
    ln = ((a - 1.0) * math.log(x) + (b - 1.0) * math.log1p(-x)
          + math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b))
    if ln < -700.0:
        return 0.0
    return math.exp(ln)


def _beta_ppf(q, a, b, n_iter=50):
    """Beta分布分位函数 — 精确CDF二分反解 + 牛顿收尾

    Ultra 18.0 修正: 旧实现用正态近似CDF做二分, 小样本(n<10)时区间明显失真
    (如 1/2 场次会被压成接近对称的宽区间); 现改用正则化不完全Beta函数,
    与 scipy.stats.beta.ppf 同口径。

    B-P2-2 (2026-12-31): 二分 200 次 -> 50 次 (区间宽度 ~2^-50 ≈ 8.9e-16,
    已达双精度分辨率) + 在括号内做牛顿迭代 (用闭式 PDF) 收敛到机器精度;
    数值结果与原 200 次二分一致 (差异 <= 1e-12), 单次耗时下降 ~一个量级。
    """
    if a <= 0 or b <= 0:
        return 0.5
    if q <= 0.0:
        return 0.0
    if q >= 1.0:
        return 1.0
    lo, hi = 0.0, 1.0
    for _ in range(n_iter):
        mid = (lo + hi) / 2
        if _beta_cdf(mid, a, b) < q:
            lo = mid
        else:
            hi = mid
    x = (lo + hi) / 2
    for _ in range(8):
        f = _beta_cdf(x, a, b) - q
        if abs(f) < 1e-15:
            break
        pdf = _beta_pdf(x, a, b)
        if pdf <= 1e-300:
            break
        nx = x - f / pdf
        if not (lo <= nx <= hi):
            break
        if abs(nx - x) < 1e-15:
            x = nx
            break
        x = nx
    return x


def beta_cdf(x, a, b):
    """正则化不完全Beta函数 I_x(a,b) 的公开包装 (B-P0-4: 反馈/风险模块共用)。"""
    return _beta_cdf(x, a, b)


def bayesian_hit_rate(hits, total, prior_alpha=1.0, prior_beta=1.0, baseline=1.0 / 3):
    """贝叶斯更新模型 — Beta-Binomial共轭 (Ultra 6.1, Ultra 18.0 升级)

    用Beta分布建模命中率, 克服小样本下频率估计的不稳定性。
    
    核心思想:
        先验: P(θ) ~ Beta(α₀, β₀)  — α₀=β₀=1为均匀先验
        似然: P(data|θ) ~ Binomial(hits, total, θ)
        后验: P(θ|data) ~ Beta(α₀ + hits, β₀ + misses)  — 共轭更新

    Ultra 18.0:
        1. 可信区间改用精确 Beta 分位数 (旧版内部是正态近似, 小样本失真)
        2. 输出 P(θ > baseline) — HAD 用 1/3 (随机猜) 作为基准,
           避免只看点估计就断言"跑赢随机"

    B-P0-3 (2026-12-31):
        - total==0 时返回先验均值 prior_alpha/(prior_alpha+prior_beta)、
          先验的精确 CI 与 P(θ>baseline)=1-I_baseline(α₀,β₀), 不再硬编码 1/3 / 1-baseline;
        - 输入校验: hits/total 必须数值、total≥0 且 0≤hits≤total, 非法抛 ValueError;
          先验参数必须 >0, baseline∈[0,1]。

    优势:
        1. 小样本下自动收缩(shrinkage)向先验均值, 防止过拟合
        2. 提供可信区间而非仅点估计, 量化不确定性
        3. 可用层次先验(Hierarchical)融合联赛级和全局级信息

    参数:
        hits: 命中次数
        total: 总场次
        prior_alpha: 先验alpha (1.0=均匀先验; 可用全局命中率缩放)
        prior_beta: 先验beta
    返回:
        {'posterior_mean': float, 'ci_lower': float, 'ci_upper': float,
         'shrinkage': float, 'interpretation': str}
    """
    try:
        hits_v = float(hits)
        total_v = float(total)
        a0 = float(prior_alpha)
        b0 = float(prior_beta)
        base = float(baseline)
    except (TypeError, ValueError, OverflowError):
        raise ValueError('bayesian_hit_rate 参数必须为数值')
    if not all(math.isfinite(v) for v in (hits_v, total_v, a0, b0, base)):
        raise ValueError('bayesian_hit_rate 参数必须为有限数值')
    if total_v < 0:
        raise ValueError(f'total 不能为负数: {total}')
    if hits_v < 0 or hits_v > total_v:
        raise ValueError(f'hits 必须在 [0, total] 内: hits={hits}, total={total}')
    if a0 <= 0 or b0 <= 0:
        raise ValueError(f'先验参数必须为正: prior_alpha={prior_alpha}, prior_beta={prior_beta}')
    if base < 0.0 or base > 1.0:
        raise ValueError(f'baseline 必须在 [0, 1] 内: {baseline}')

    n_out = int(total_v) if total_v.is_integer() else total_v
    if total_v == 0:
        prior_mean = a0 / (a0 + b0)
        prior_lo = _beta_ppf(0.025, a0, b0)
        prior_hi = _beta_ppf(0.975, a0, b0)
        prior_p_above = 1.0 - _beta_cdf(base, a0, b0)
        return {
            'posterior_mean': round(prior_mean, 4),
            'ci_lower': round(prior_lo, 4),
            'ci_upper': round(prior_hi, 4),
            'shrinkage': 1.0,
            'interpretation': (f"无数据, 使用先验 Beta({a0:g},{b0:g}): "
                               f"均值{prior_mean*100:.1f}% (95%CI: "
                               f"{prior_lo*100:.0f}%-{prior_hi*100:.0f}%), "
                               f"P(θ>{base*100:.1f}%)={prior_p_above:.3f}"),
            'post_alpha': round(a0, 2),
            'post_beta': round(b0, 2),
            'n': 0,
            'baseline': round(base, 4),
            'p_above_baseline': round(prior_p_above, 4),
            'credible_excludes_baseline': prior_lo > base,
        }

    misses = total_v - hits_v
    post_alpha = a0 + hits_v
    post_beta = b0 + misses

    # 后验均值 = α/(α+β)
    post_mean = post_alpha / (post_alpha + post_beta)

    # 95%可信区间 (精确 Beta 分位数)
    ci_lower = _beta_ppf(0.025, post_alpha, post_beta)
    ci_upper = _beta_ppf(0.975, post_alpha, post_beta)

    # P(θ > baseline): 后验质量高于基准的概率 (基准默认为随机猜 1/3)
    p_above = 1.0 - _beta_cdf(base, post_alpha, post_beta)
    excludes_baseline = ci_lower > base

    # 收缩因子: 后验均值与频率估计的差异程度
    freq_est = hits_v / total_v
    shrinkage = abs(post_mean - freq_est) / max(freq_est, 0.01) if freq_est > 0 else 0

    # 解释
    if total_v >= 30:
        reliability = '高可靠'
    elif total_v >= 15:
        reliability = '中可靠'
    elif total_v >= 5:
        reliability = '低可靠(贝叶斯收缩显著)'
    else:
        reliability = '极低(严重依赖先验)'

    interp = (f"后验命中率{post_mean*100:.1f}% (95%CI: {ci_lower*100:.0f}%-{ci_upper*100:.0f}%), "
              f"P(θ>{base*100:.1f}%)={p_above:.3f}, {reliability}")

    return {
        'posterior_mean': round(post_mean, 4),
        'ci_lower': round(ci_lower, 4),
        'ci_upper': round(ci_upper, 4),
        'shrinkage': round(shrinkage, 4),
        'interpretation': interp,
        'post_alpha': round(post_alpha, 2),
        'post_beta': round(post_beta, 2),
        'n': n_out,
        'baseline': round(base, 4),
        'p_above_baseline': round(p_above, 4),
        'credible_excludes_baseline': excludes_baseline,
    }

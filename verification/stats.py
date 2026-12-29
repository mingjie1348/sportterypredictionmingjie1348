"""verification.stats — 验证统计与校准分析 (从 v215_verify.py 迁入)

纯统计/校准/显著性/贝叶斯/技能分工具, 不联网、不写库。路径锚定项目根目录:
SPORTTERY_WORKSPACE 优先, 否则本包上一级目录 (仓库根)。
行为与拆分前完全一致; `v215_verify.py` 通过 `from verification.stats import *` 复用。
"""
import json
import math
import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from engine.formatting import stars_to_score
from verification.directions import norm_dir as _norm_dir
from verification.db_utils import latest_verified_history_filter
from verification.paths import DB_PATH, PREDICTIONS_DIR, PROJECT_ROOT as _PROJECT_ROOT

_CAL_DIRS = ['胜', '平', '负']
_CAL_HDIRS = ['让胜', '让平', '让负']


def _wilson_ci(hits, total, z=1.959964):
    """Wilson 95% 置信区间 (小样本/极端比例比 Wald 更稳健)"""
    if total <= 0:
        return (0.0, 0.0)
    p = hits / total
    denom = 1 + z * z / total
    center = (p + z * z / (2 * total)) / denom
    half = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / denom
    return (max(0.0, center - half), min(1.0, center + half))


def _exact_binom_sf(k, n, p0):
    """精确二项尾概率 P(X>=k), X~Binomial(n, p0)。n 过大时返回 None 交由正态近似。"""
    if n <= 0:
        return 1.0
    if k <= 0:
        return 1.0
    if k > n:
        return 0.0
    if n > 5000:
        return None  # 避免大样本长循环, 由调用方回退正态近似
    total = 0.0
    for i in range(k, n + 1):
        total += math.comb(n, i) * (p0 ** i) * ((1 - p0) ** (n - i))
    return min(1.0, max(0.0, total))


def _power_at(n, p0, p1, alpha=0.05):
    """给定 n、基线 p0、备择 p1 时单侧检验的统计功效"""
    if n <= 0:
        return 0.0
    z_alpha = 1.644854  # 单侧 alpha=0.05
    se0 = math.sqrt(p0 * (1 - p0) / n)
    se1 = math.sqrt(p1 * (1 - p1) / n)
    if se1 <= 0:
        return 1.0
    arg = ((p1 - p0) - z_alpha * se0) / se1
    return 0.5 * (1 + math.erf(arg / math.sqrt(2)))


def _min_detectable_effect(n, p0, power=0.8, alpha=0.05):
    """当前样本量在给定功效下可检出的最小提升(绝对概率差)"""
    if n <= 0 or p0 >= 1:
        return None
    lo, hi = p0, 0.999999
    if _power_at(n, p0, hi, alpha) < power:
        return None  # 即使到 100% 也达不到目标功效
    for _ in range(80):
        mid = (lo + hi) / 2
        if _power_at(n, p0, mid, alpha) < power:
            lo = mid
        else:
            hi = mid
    return hi - p0


def calculate_significance(hits, total, baseline=0.333, baselines=None, label='HAD'):
    """统计显著性检验 — Ultra 14.0 全面升级

    A. 多基线: 均匀随机(33.3%) / 多数类 / 市场级, 避免单一弱基线高估成就
    B. 区间估计: Wilson 95% CI + 精确二项检验(正态近似仅作回退)
    C. 效应量 + 功效: Cohen's h、提升pp、当前样本可检出的最小差异(MDE)

    参数:
      hits/total: 命中数/有效样本数
      baseline: 默认基线(向后兼容, 默认 0.333)
      baselines: 额外基线 dict, 如 {'多数类': 0.421, '市场级': 0.52}
      label: 市场标签('HAD'/'HHAD')
    返回:
      {'z_score','p_value','significant','conclusion',
       'hit_rate','baseline','lift_pp','wilson_ci','exact_p','normal_p',
       'cohens_h','baselines','power'}
    """
    out = {
        'label': label, 'hits': hits, 'total': total,
        'z_score': 0, 'p_value': 1.0, 'significant': False,
        'hit_rate': round(hits / total, 4) if total else 0,
        'baseline': baseline, 'lift_pp': 0.0,
        # 小样本也给出 Wilson 区间; total=0 时无定义, 写 None (不伪装成 0%)
        'wilson_ci': _wilson_ci(hits, total) if total > 0 else None,
        'exact_p': 1.0, 'normal_p': 1.0,
        'cohens_h': 0.0, 'baselines': {}, 'power': {},
        'conclusion': '',
    }
    if total < 10:
        out['conclusion'] = f'[{label}] 样本量不足({total}<10), 无法判断显著性'
        return out

    p = hits / total
    se = math.sqrt(baseline * (1 - baseline) / total)
    if se == 0:
        out['conclusion'] = f'[{label}] 标准误为0'
        return out

    z = (p - baseline) / se
    normal_p = 0.5 * (1 + math.erf(-z / math.sqrt(2)))
    exact_p = _exact_binom_sf(hits, total, baseline)
    use_exact = exact_p is not None
    p_value = exact_p if use_exact else normal_p
    significant = p_value < 0.05

    wilson_lo, wilson_hi = _wilson_ci(hits, total)
    cohens_h = 2 * math.asin(math.sqrt(p)) - 2 * math.asin(math.sqrt(baseline))

    # 多基线对照
    base_map = {'均匀随机': baseline}
    if baselines:
        base_map.update(baselines)
    base_results = {}
    for name, p0 in base_map.items():
        if not p0 or p0 <= 0 or p0 >= 1:
            continue
        se0 = math.sqrt(p0 * (1 - p0) / total)
        z0 = (p - p0) / se0 if se0 > 0 else 0
        pv0 = 0.5 * (1 + math.erf(-z0 / math.sqrt(2)))
        base_results[name] = {
            'baseline': round(p0, 4), 'z': round(z0, 2),
            'p': round(pv0, 4), 'significant': pv0 < 0.05,
        }

    # 功效分析
    mde = _min_detectable_effect(total, baseline, power=0.8)
    req_n = None
    if p > baseline:
        # 检出当前观测提升所需样本量(80%功效)
        lo, hi = 1, 100000
        while hi - lo > 1:
            mid = (lo + hi) // 2
            if _power_at(mid, baseline, p, 0.05) >= 0.8:
                hi = mid
            else:
                lo = mid
        req_n = hi

    if significant:
        _pf = '<0.0001' if p_value < 0.0001 else f'={p_value:.4f}'
        if p_value < 0.01:
            conclusion = (f'[{label}] 高度显著(p{_pf}), 命中率{p*100:.1f}% '
                          f'高于基线{baseline*100:.1f}% (提升{(p-baseline)*100:+.1f}pp)')
        else:
            conclusion = (f'[{label}] 显著(p{_pf}), 命中率{p*100:.1f}% '
                          f'高于基线{baseline*100:.1f}% (提升{(p-baseline)*100:+.1f}pp)')
    else:
        _pf = '<0.0001' if p_value < 0.0001 else f'={p_value:.4f}'
        conclusion = f'[{label}] 不显著(p{_pf}), 命中率{p*100:.1f}%可能为随机波动'
        if mde is not None and (p - baseline) < mde:
            conclusion += f' (样本不足: n={total} 仅能检出>={mde*100:.1f}pp的提升)'
    # 市场基线告警
    if '市场级' in base_results and not base_results['市场级']['significant']:
        conclusion += '; 注意: 相对市场级基线不显著, 尚不能证明跑赢市场'

    out.update({
        'z_score': round(z, 2), 'p_value': round(p_value, 6),
        'significant': significant, 'lift_pp': round((p - baseline) * 100, 2),
        'wilson_ci': (round(wilson_lo, 4), round(wilson_hi, 4)),
        'exact_p': round(exact_p, 6) if use_exact else None,
        'normal_p': round(normal_p, 6),
        'cohens_h': round(cohens_h, 3),
        'baselines': base_results,
        'power': {
            'mde_pp': round(mde * 100, 2) if mde is not None else None,
            'required_n_80': req_n,
        },
        'conclusion': conclusion,
    })
    return out


def _bh_fdr(pvals):
    """Benjamini-Hochberg FDR 校正, 返回与输入等长的校正 p"""
    m = len(pvals)
    if m == 0:
        return []
    order = sorted(range(m), key=lambda i: pvals[i])
    adj = [1.0] * m
    prev = 1.0
    for rank in range(m, 0, -1):
        i = order[rank - 1]
        val = min(prev, pvals[i] * m / rank)
        adj[i] = min(1.0, val)
        prev = adj[i]
    return adj


def stratified_significance(verified_matches, min_n=10):
    """D. 分层显著性检验 + BH-FDR 多重比较校正 (Ultra 14.0)

    按联赛和置信度星级分层, 每组做二项检验, 再用 Benjamini-Hochberg
    控制错误发现率, 避免"多个分层里挑显著的"假阳性。
    """
    def _tier(v):
        stars = stars_to_score(v.get('pred_had_conf'))
        if stars is None:
            return '无星级/缺失'
        if stars >= 4:
            return '★★★★+'
        if stars >= 3:
            return '★★★'
        if stars >= 2:
            return '★★'
        if stars > 0:
            return '★'
        return '无星级'

    groups = []
    for key, label in [('league', '联赛'), ('conf', '置信度')]:
        buckets = {}
        for v in verified_matches:
            if v.get('had_hit') is None:
                continue
            k = (v.get('league') or '未知') if key == 'league' else _tier(v)
            buckets.setdefault(k, []).append(v)
        items = []
        for k, g in buckets.items():
            n = len(g)
            h = sum(1 for x in g if x['had_hit'])
            if n < min_n:
                continue
            rate = h / n
            se = math.sqrt((1 / 3) * (2 / 3) / n)
            z = (rate - 1 / 3) / se if se > 0 else 0
            pv = 0.5 * (1 + math.erf(-z / math.sqrt(2)))
            items.append({'name': k, 'n': n, 'hits': h,
                          'rate': round(rate, 4), 'p': round(pv, 4)})
        if items:
            adj = _bh_fdr([x['p'] for x in items])
            for x, a in zip(items, adj):
                x['p_adj'] = round(a, 4)
                x['significant_raw'] = x['p'] < 0.05
                x['significant_adj'] = a < 0.05
            items.sort(key=lambda x: x['p'])
            groups.append({'label': label, 'items': items,
                           'm': len(items),
                           'fwer': round(1 - 0.95 ** len(items), 3)})
    return groups


def _shin_probs(odds):
    """Shin 去水法: 从 1X2 赔率还原真实概率(去除庄家抽水与热门-冷门偏差)"""
    inv = [1.0 / o for o in odds]
    S = sum(inv)
    if S <= 1:
        return [x / S for x in inv]
    lo, hi = 0.0, 0.99
    for _ in range(80):
        z = (lo + hi) / 2
        tot = 0.0
        for pv in inv:
            tot += (math.sqrt(z * z + 4 * (1 - z) * (pv * pv) / S) - z) / (2 * (1 - z))
        if tot > 1.0:
            lo = z
        else:
            hi = z
    z = (lo + hi) / 2
    probs = [(math.sqrt(z * z + 4 * (1 - z) * (pv * pv) / S) - z) / (2 * (1 - z)) for pv in inv]
    s = sum(probs)
    return [x / s for x in probs]


def _load_market_hist(odds_db_path, lake=None):
    """读取体彩 HAD 赔率历史; lake 非空时走 Parquet 湖仓, 默认仍走 SQLite。

    `lake` 可为 True (自建 FullLakeReader) 或已有 FullLakeReader 实例 (便于复用连接)。
    两种后端共用 MARKET_HIST_SQL 与显式排序, 保证模糊匹配同分择优顺序一致。
    """
    from storage.lake.datasets import MARKET_HIST_SQL, load_market_hist

    if lake is not None and lake is not False:
        return load_market_hist(None if lake is True else lake)
    with closing(sqlite3.connect(f'file:{odds_db_path}?mode=ro', uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute(MARKET_HIST_SQL)]


def mcnemar_vs_market(verified_matches, odds_db_path=None, *, lake=None):
    """E. 配对 McNemar 检验 vs 市场 (Ultra 14.0)

    对同一批比赛比较"模型 argmax 是否正确"与"市场 Shin argmax 是否正确",
    检验二者差异是否显著。这是证明"跑赢市场"而非"跑赢随机"的唯一严格方式。

    匹配策略: 同日期 + 队名模糊(difflib) + 赛果一致性校验(不一致即丢弃),
    仅保留高置信匹配, 避免错配污染检验。

    `lake=True`、传入 FullLakeReader 或设置环境变量 SPORTTERY_LAKE=1 时从 Parquet
    湖仓读取赔率历史; 默认 SQLite 不变。
    """
    import difflib
    if lake is None:
        lake = os.environ.get('SPORTTERY_LAKE', '').strip().lower() in ('1', 'true', 'yes', 'on')
    if odds_db_path is None:
        # 锚定项目根 (拆分前 __file__ 位于根目录), 而非本模块所在 verification/
        odds_db_path = os.path.join(_PROJECT_ROOT, 'predictions', 'historical_odds.db')
    if not lake and not os.path.exists(odds_db_path):
        return {'available': False, 'note': f'未找到 {odds_db_path}'}
    try:
        hist = _load_market_hist(odds_db_path, lake=lake)
    except Exception as e:
        from storage.lake.query import LakeError
        if isinstance(e, LakeError):
            raise  # 湖仓过期/校验失败需显式暴露, 不静默降级为"无赔率数据"
        return {'available': False, 'note': f'读取赔率库失败: {e}'}

    R2C = {'H': '胜', 'D': '平', 'A': '负'}
    dirs = ['胜', '平', '负']
    # 按主队首字分桶, 缩小模糊匹配范围
    buckets = {}
    for r in hist:
        hn = str(r['home_team']).strip()
        if not hn:
            continue
        buckets.setdefault(hn[0], []).append(r)

    def ratio(a, b):
        return difflib.SequenceMatcher(None, a, b).ratio()

    from datetime import datetime as _dt

    def _as_date(value):
        try:
            return _dt.strptime(str(value)[:10], '%Y-%m-%d').date()
        except Exception:
            return None

    def _rps_at(probs, idx):
        """单场 RPS: 累积概率差的平方和 / 2"""
        cum_p = [probs[0], probs[0] + probs[1]]
        cum_o = [1.0 if idx == 0 else 0.0, 1.0 if idx <= 1 else 0.0]
        return sum((x - y) ** 2 for x, y in zip(cum_p, cum_o)) / 2.0

    b = c_disc = 0          # b=模型对市场错, c=模型错市场对
    n_matched = 0
    model_hits = 0
    market_hits = 0
    date_rejected = 0       # 仅因日期不符被排除的候选场次
    unguarded = 0           # 本地缺日期、无法加护栏的场次
    rps_pairs = []          # (模型RPS, 市场RPS) 配对
    for v in verified_matches:
        if v.get('had_hit') is None:
            continue
        h = str(v.get('home', '')).strip()
        a = str(v.get('away', '')).strip()
        if not h or not a:
            continue
        own_date = _as_date(v.get('match_date') or v.get('verify_date'))
        pool = buckets.get(h[0], [])
        raw_cands = []
        for r in pool:
            sc = ratio(h, str(r['home_team']).strip()) + ratio(a, str(r['away_team']).strip())
            if sc >= 1.5:
                raw_cands.append((sc, r))
        # Ultra 18.0: 日期护栏 — 同一对阵在不同赛季反复出现, 只按队名匹配会把
        # 2026-11 的比赛配到 2026-05 的同名对阵赔率。仅允许同日或次日(凌晨场)。
        cands = []
        for sc, r in raw_cands:
            hist_date = _as_date(r.get('match_date'))
            if own_date and hist_date and not (0 <= (hist_date - own_date).days <= 1):
                continue
            cands.append((sc, r))
        if not cands:
            if raw_cands:
                date_rejected += 1
            continue
        if own_date is None:
            unguarded += 1
        if len(cands) > 1:
            # 同名对手可能多场(主客两回合): 用赛果一致性消歧, 仍不唯一则取最高分
            consistent = [x for x in cands if R2C.get(x[1]['result']) == v.get('actual_had')]
            cands = consistent if consistent else cands
        cands.sort(key=lambda x: -x[0])
        best = cands[0][1]
        try:
            mp = [float(x.strip().rstrip('%')) / 100 for x in str(v.get('pred_had_p', '')).split('/')]
        except Exception:
            continue
        if len(mp) != 3 or max(mp) <= 0 or sum(mp) <= 0:
            continue
        mp = [x / sum(mp) for x in mp]
        model_pred = dirs[mp.index(max(mp))]
        sp = _shin_probs([best['h'], best['d'], best['a']])
        market_pred = dirs[sp.index(max(sp))]
        actual = v.get('actual_had')
        mc = (model_pred == actual)
        mk = (market_pred == actual)
        n_matched += 1
        model_hits += 1 if mc else 0
        market_hits += 1 if mk else 0
        if mc and not mk:
            b += 1
        elif mk and not mc:
            c_disc += 1
        if actual in dirs:
            idx = dirs.index(actual)
            rps_pairs.append((_rps_at(mp, idx), _rps_at(sp, idx)))

    if n_matched < 10:
        return {'available': False, 'note': f'配对样本不足(n={n_matched})',
                'n_matched': n_matched}

    nd = b + c_disc
    if nd == 0:
        pv = 1.0
    else:
        # 精确二项(双侧): 2*P(X<=min(b,c)), X~Binom(nd,0.5)
        k = min(b, c_disc)
        tail = sum(math.comb(nd, i) * (0.5 ** nd) for i in range(0, k + 1))
        pv = min(1.0, 2 * tail)
    statistic = ((abs(b - c_disc) - 1) ** 2 / nd) if nd > 0 else 0.0
    significant = pv < 0.05
    if significant:
        better = '模型' if b > c_disc else '市场'
        conclusion = (f'{better}显著更优 (McNemar p={pv:.4f}, 配对n={n_matched}, '
                      f'模型独对{b}场/市场独对{c_disc}场)')
    else:
        conclusion = (f'模型与市场无显著差异 (McNemar p={pv:.4f}, 配对n={n_matched}, '
                      f'模型独对{b}场/市场独对{c_disc}场)')
    # ---- Ultra 18.0: 配对 RPS 比较 (同一配对子样本) + Bootstrap 区间 ----
    rps_out = {}
    if len(rps_pairs) >= 10:
        import random
        rps_model = sum(p[0] for p in rps_pairs) / len(rps_pairs)
        rps_market = sum(p[1] for p in rps_pairs) / len(rps_pairs)
        diffs = [p[0] - p[1] for p in rps_pairs]
        rng = random.Random(42)
        boots = []
        for _ in range(1000):
            sample = [diffs[rng.randrange(len(diffs))] for _ in range(len(diffs))]
            boots.append(sum(sample) / len(sample))
        boots.sort()
        ci_lo, ci_hi = boots[24], boots[974]
        rps_out = {
            'rps_model': round(rps_model, 6),
            'rps_market': round(rps_market, 6),
            'rps_delta': round(rps_model - rps_market, 6),
            'rpss_vs_market': (round(1 - rps_model / rps_market, 6)
                               if rps_market > 0 else None),
            'rps_delta_ci95': [round(ci_lo, 6), round(ci_hi, 6)],
            'rps_significant': not (ci_lo <= 0 <= ci_hi),
            'rps_model_better_n': sum(1 for d in diffs if d < 0),
            'rps_market_better_n': sum(1 for d in diffs if d > 0),
        }

    return {
        'available': True, 'n_matched': n_matched,
        'model_hits': model_hits, 'market_hits': market_hits,
        'model_rate': round(model_hits / n_matched, 4),
        'market_rate': round(market_hits / n_matched, 4),
        'b_model_only': b, 'c_market_only': c_disc,
        'statistic': round(statistic, 3), 'p_value': round(pv, 4),
        'significant': significant, 'conclusion': conclusion,
        'date_rejected': date_rejected, 'date_unguarded': unguarded,
        **rps_out,
    }



# ============================================================
# Ultra 6.1: 高级验证数学模型
# ============================================================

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


def _beta_ppf(q, a, b, n_iter=200):
    """Beta分布分位函数 — 精确CDF二分反解

    Ultra 18.0 修正: 旧实现用正态近似CDF做二分, 小样本(n<10)时区间明显失真
    (如 1/2 场次会被压成接近对称的宽区间); 现改用正则化不完全Beta函数,
    与 scipy.stats.beta.ppf 同口径。
    """
    if a <= 0 or b <= 0:
        return 0.5
    lo, hi = 0.0, 1.0
    for _ in range(n_iter):
        mid = (lo + hi) / 2
        if _beta_cdf(mid, a, b) < q:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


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
    if total == 0:
        return {'posterior_mean': 0.333, 'ci_lower': 0.0, 'ci_upper': 1.0,
                'shrinkage': 1.0, 'interpretation': '无数据, 使用先验',
                'n': 0, 'baseline': round(baseline, 4),
                'p_above_baseline': 1.0 - baseline,
                'credible_excludes_baseline': False}

    misses = total - hits
    post_alpha = prior_alpha + hits
    post_beta = prior_beta + misses

    # 后验均值 = α/(α+β)
    post_mean = post_alpha / (post_alpha + post_beta)

    # 95%可信区间 (精确 Beta 分位数)
    ci_lower = _beta_ppf(0.025, post_alpha, post_beta)
    ci_upper = _beta_ppf(0.975, post_alpha, post_beta)

    # P(θ > baseline): 后验质量高于基准的概率 (基准默认为随机猜 1/3)
    p_above = 1.0 - _beta_cdf(baseline, post_alpha, post_beta)
    excludes_baseline = ci_lower > baseline

    # 收缩因子: 后验均值与频率估计的差异程度
    freq_est = hits / total if total > 0 else 0
    shrinkage = abs(post_mean - freq_est) / max(freq_est, 0.01) if freq_est > 0 else 0

    # 解释
    if total >= 30:
        reliability = '高可靠'
    elif total >= 15:
        reliability = '中可靠'
    elif total >= 5:
        reliability = '低可靠(贝叶斯收缩显著)'
    else:
        reliability = '极低(严重依赖先验)'

    interp = (f"后验命中率{post_mean*100:.1f}% (95%CI: {ci_lower*100:.0f}%-{ci_upper*100:.0f}%), "
              f"P(θ>{baseline*100:.1f}%)={p_above:.3f}, {reliability}")

    return {
        'posterior_mean': round(post_mean, 4),
        'ci_lower': round(ci_lower, 4),
        'ci_upper': round(ci_upper, 4),
        'shrinkage': round(shrinkage, 4),
        'interpretation': interp,
        'post_alpha': round(post_alpha, 2),
        'post_beta': round(post_beta, 2),
        'n': total,
        'baseline': round(baseline, 4),
        'p_above_baseline': round(p_above, 4),
        'credible_excludes_baseline': excludes_baseline,
    }


# ============================================================
# Ultra 19.0: 校准分析基础设施
#   分箱(Wilson CI) / 校准斜率 / Spiegelhalter Z / Hosmer-Lemeshow
#   / Platt 重校准 + 分块交叉验证 / 预测端 isotonic 校准器校验
# ============================================================
_CAL_DIRS = ['胜', '平', '负']
_CAL_HDIRS = ['让胜', '让平', '让负']


def _logit(p):
    p = min(max(float(p), 1e-6), 1 - 1e-6)
    return math.log(p / (1 - p))


def _sigmoid(x):
    if x >= 0:
        return 1.0 / (1.0 + math.exp(-x))
    z = math.exp(x)
    return z / (1.0 + z)


def _cal_parse_probs(raw):
    """'45%/28%/27%' → 归一化概率列表; 非法返回 None"""
    try:
        vals = [float(x.strip().rstrip('%')) for x in str(raw).split('/')]
    except Exception:
        return None
    if len(vals) != 3 or any(v < 0 for v in vals):
        return None
    total = sum(vals)
    if total <= 0:
        return None
    return [v / total for v in vals]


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
            'level': str(v.get('guide_level') or '').strip(),
            'hhad_p': hhad_probs, 'hhad_idx': hhad_idx,
            'actual_hhad': hhad_actual,
        })
    return samples


def _calibration_core(samples, n_bins=5):
    """校准核心计算 (供当前批次与累计口径复用)"""
    if not samples:
        return {'available': False, 'reason': '无有效概率样本', 'bins': [],
                'ece': 0.0, 'mce': 0.0, 'n': 0, 'tiers': [], 'by_level': {},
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
        mean_pred = sum(s['top'] for s in arr) / tn
        hits = sum(s['hit'] for s in arr)
        actual = hits / tn
        gap = actual - mean_pred
        lo, hi = _wilson_interval(hits, tn)
        tiers.append({
            'level': label, 'n': tn, 'hits': hits,
            'mean_pred': round(mean_pred, 4), 'actual_rate': round(actual, 4),
            'gap': round(gap, 4),
            'ci95': [round(lo, 4), round(hi, 4)],
            'significant': bool(hi < mean_pred or lo > mean_pred),
        })
        tier_ece_num += tn * abs(gap)
        tier_ece_den += tn
    tier_ece = tier_ece_num / tier_ece_den if tier_ece_den else None
    skipped_no_stars = sum(1 for s in samples if s['conf_score'] is None)

    # 四档引导层级
    by_level = {}
    for s in samples:
        key = s['level'] or '(未标注)'
        by_level.setdefault(key, []).append(s)
    for key, arr in by_level.items():
        ln = len(arr)
        mean_pred = sum(s['top'] for s in arr) / ln
        actual = sum(s['hit'] for s in arr) / ln
        by_level[key] = {'n': ln, 'mean_pred': round(mean_pred, 4),
                         'actual_rate': round(actual, 4),
                         'gap': round(actual - mean_pred, 4)}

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
        'skipped_no_stars': skipped_no_stars,
        'by_level': by_level,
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
               'pred_hhad_dir, pred_hhad_p, actual_had, actual_hhad, guide_level '
               'FROM verify_history WHERE actual_had IN (?,?,?) AND ' + latest_history)
        params = list(_CAL_DIRS)
        if exclude_date:
            sql += ' AND verify_date != ?'
            params.append(exclude_date)
        sql += ' ORDER BY verify_date DESC, match_key DESC LIMIT ?'
        params.append(limit)
        with closing(sqlite3.connect(uri, uri=True)) as conn:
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
        4. 置信度三星档 / 四档层级 / HHAD 分层校准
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
    #     真实平局率仅~23%), 非模型缺陷; 详见 engine/four_tier.py 中的实盘验证结论。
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
        if sv >= 3.0:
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
      HAD命中率 / HHAD命中率 / RPS / Log Loss / Brier / macro-F1 / ROI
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
        roi = v.get('roi') or {}
        rows.append({
            'hit': 1 if v.get('had_hit') else 0,
            'hhad_hit': (1 if v.get('hhad_hit') else 0) if v.get('hhad_hit') is not None else None,
            'p': p, 'ai': ai, 'pi': pi,
            'bet': roi.get('bet', 0) or 0, 'ret': roi.get('return', 0) or 0,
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
        bet_s = ret_s = 0.0
        cm = [[0] * 3 for _ in range(3)]
        cm_n = 0
        for i in idxs:
            r = rows[i]
            hits += r['hit']
            if r['hhad_hit'] is not None:
                hh_n += 1
                hh_h += r['hhad_hit']
            bet_s += r['bet']
            ret_s += r['ret']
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
            'roi': (ret_s / bet_s - 1) if bet_s > 0 else None,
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


def logistic_factor_analysis(verified_matches):
    """逻辑回归因子分析 (Ultra 6.1)

    用梯度下降拟合逻辑回归模型, 识别哪些因素显著影响预测命中率。
    这超越了简单的分组统计, 能同时控制多个变量的影响。

    模型:
        P(hit) = σ(β₀ + β₁·odds + β₂·conf_score + β₃·difficulty + β₄·agreement)
        其中 σ(x) = 1/(1+e^(-x))

    输出:
        各因子的回归系数和方向(正/负影响)
        因子重要性排序
        模型整体拟合度(伪R²)

    应用:
        1. 若odds系数显著为负 → 高赔率预测更易错, 应降级
        2. 若difficulty系数显著为负 → 高难度比赛应更保守
        3. 若conf_score系数不显著 → 置信度评级可能不准, 需校准

    参数:
        verified_matches: 验证结果列表
    返回:
        {'coefficients': dict, 'importance': list, 'pseudo_r2': float,
         'interpretation': str}
    """
    # 构建特征矩阵
    features = []
    labels = []
    for v in verified_matches:
        pred = v.get('prediction', {})
        if not isinstance(pred, dict):
            continue

        try:
            odds = float(v.get('pred_had_odds'))
            difficulty = float(pred.get('difficulty'))
            agreement = float(pred.get('model_agreement'))
        except (TypeError, ValueError):
            continue
        conf_score = stars_to_score(v.get('pred_had_conf'))
        had_hit = v.get('had_hit')

        if odds <= 0 or conf_score is None or had_hit is None:
            continue

        # 标准化特征
        features.append([odds, conf_score, difficulty, agreement])
        labels.append(1 if had_hit else 0)

    n = len(labels)
    if n < 10:
        return {'coefficients': {}, 'importance': [], 'pseudo_r2': 0,
                'interpretation': f'样本不足({n}<10), 无法拟合回归模型'}

    # 标准化 (Z-score) — 先算mean和std, 再一次性标准化
    n_feat = 4
    means = [0] * n_feat
    stds = [1] * n_feat
    for f in features:
        for j in range(n_feat):
            means[j] += f[j]
    for j in range(n_feat):
        means[j] /= n
    for j in range(n_feat):
        var = sum((f[j] - means[j]) ** 2 for f in features) / n
        stds[j] = math.sqrt(max(var, 1e-10))
    for f in features:
        for j in range(n_feat):
            f[j] = (f[j] - means[j]) / max(stds[j], 0.01)

    # 梯度下降
    lr = 0.01
    n_epochs = 500
    beta = [0.0] * (n_feat + 1)  # 截距 + 4个系数

    for epoch in range(n_epochs):
        gradients = [0.0] * (n_feat + 1)
        for i in range(n):
            z = beta[0]
            for j in range(n_feat):
                z += beta[j + 1] * features[i][j]
            pred = 1.0 / (1.0 + math.exp(-max(-50, min(50, z))))
            error = pred - labels[i]
            gradients[0] += error
            for j in range(n_feat):
                gradients[j + 1] += error * features[i][j]
        for j in range(n_feat + 1):
            beta[j] -= lr * gradients[j] / n

    # 计算伪R² (McFadden)
    ll_null = 0.0
    p_mean = sum(labels) / n
    for y in labels:
        if y == 1:
            ll_null += math.log(max(p_mean, 1e-10))
        else:
            ll_null += math.log(max(1 - p_mean, 1e-10))

    ll_model = 0.0
    for i in range(n):
        z = beta[0]
        for j in range(n_feat):
            z += beta[j + 1] * features[i][j]
        pred = 1.0 / (1.0 + math.exp(-max(-50, min(50, z))))
        if labels[i] == 1:
            ll_model += math.log(max(pred, 1e-10))
        else:
            ll_model += math.log(max(1 - pred, 1e-10))

    pseudo_r2 = 1 - ll_model / ll_null if ll_null != 0 else 0

    # 因子名称和方向
    feat_names = ['赔率', '置信度', '难度', '模型一致性']
    coefficients = {}
    importance = []
    for j in range(n_feat):
        name = feat_names[j]
        coef = beta[j + 1]
        coefficients[name] = round(coef, 4)
        direction = '正影响(提高命中率)' if coef > 0 else '负影响(降低命中率)'
        importance.append((name, abs(coef), direction))
    importance.sort(key=lambda x: x[1], reverse=True)

    # ---- Ultra 18.0: Wald 推断 + 整体似然比检验 ----
    # Fisher 信息矩阵 = X'WX, 其逆的对角线即系数方差
    def _matrix_inverse(mat):
        n_ = len(mat)
        aug = [list(mat[i]) + [1.0 if i == j else 0.0 for j in range(n_)]
               for i in range(n_)]
        for col in range(n_):
            pivot = max(range(col, n_), key=lambda r: abs(aug[r][col]))
            if abs(aug[pivot][col]) < 1e-12:
                return None
            aug[col], aug[pivot] = aug[pivot], aug[col]
            div = aug[col][col]
            aug[col] = [v / div for v in aug[col]]
            for r in range(n_):
                if r == col:
                    continue
                factor = aug[r][col]
                aug[r] = [aug[r][k] - factor * aug[col][k]
                          for k in range(2 * n_)]
        return [row[n_:] for row in aug]

    design = [[1.0] + row for row in features]
    fisher = [[0.0] * (n_feat + 1) for _ in range(n_feat + 1)]
    fitted = []
    for row in design:
        z = sum(b * x for b, x in zip(beta, row))
        fitted.append(1.0 / (1.0 + math.exp(-max(-50, min(50, z)))))
    for row, pred in zip(design, fitted):
        w = max(pred * (1 - pred), 1e-10)
        for i in range(n_feat + 1):
            for j in range(n_feat + 1):
                fisher[i][j] += w * row[i] * row[j]
    cov = _matrix_inverse(fisher)

    factor_stats = []
    pvals = []
    for j in range(n_feat):
        se = math.sqrt(max(cov[j + 1][j + 1], 0.0)) if cov else 0.0
        z = (beta[j + 1] / se) if se > 0 else 0.0
        pval = 2 * (1 - _norm_cdf(abs(z)))
        pvals.append(pval)
        factor_stats.append({
            'factor': feat_names[j],
            'coef': round(beta[j + 1], 4),
            'odds_ratio': round(math.exp(beta[j + 1]), 4),
            'se': round(se, 4),
            'z': round(z, 4),
            'p': round(pval, 6),
            'ci95': ([round(beta[j + 1] - 1.96 * se, 4),
                      round(beta[j + 1] + 1.96 * se, 4)] if se > 0 else None),
        })
    for stat, adj in zip(factor_stats, _bh_fdr(pvals)):
        stat['p_bh'] = round(adj, 6)
        stat['significant'] = adj < 0.05

    significant_factors = [s['factor'] for s in factor_stats if s['significant']]

    # 整体检验: H0 所有系数为0, LR ~ chi2(n_feat)
    lr_stat = max(0.0, 2 * (ll_model - ll_null))
    lr_p = _chi2_sf(lr_stat, n_feat)
    lr_test = {'lr_stat': round(lr_stat, 4), 'df': n_feat,
               'p': round(lr_p, 6), 'significant': lr_p < 0.05}

    # 解释
    top_factor = importance[0] if importance else ('无', 0, '')
    interp = f"伪R²={pseudo_r2:.3f}, 最重要因子: {top_factor[0]}({top_factor[2]})"
    if significant_factors:
        interp += f", 整体LR p={lr_p:.4f}, 显著因子: {'、'.join(significant_factors)}"
    else:
        interp += f", 整体LR p={lr_p:.4f}, BH校正后无显著因子"

    return {
        'coefficients': coefficients,
        'importance': [(name, round(imp, 4), direction) for name, imp, direction in importance],
        'pseudo_r2': round(pseudo_r2, 4),
        'sample_size': n,
        'interpretation': interp,
        'factor_stats': factor_stats,
        'lr_test': lr_test,
        'significant_factors': significant_factors,
        'n_significant': len(significant_factors),
    }


def calculate_brier_score(verified_matches):
    """Brier 分数 — Ultra 16.0 重写

    旧口径(已保留为 legacy): (预测方向概率 - 命中0/1)^2 的二分类 Brier,
    只评 argmax 方向, 忽略概率在其余两个方向的错误分配, 实测把 0.587 的真实
    误差显示成 0.2375 并误判"良好"。

    新主口径(与 bootstrap_metrics 统一): 真正的 3 分类 Brier
        BS = (1/N) Σ_i Σ_k (p_ik - o_ik)^2

    同时输出:
      - BSS (Brier Skill Score): 1 - BS/BS_ref, 基准为气候分布与均匀分布
      - Murphy 分解: BS = REL(校准误差) - RES(区分度) + UNC(不确定性)
        多分类恒等式按"每类二分解后求和"实现, UNC = Σ clim_k(1-clim_k) = BS_clim
      - HHAD(让球胜平负)同口径 Brier + BSS
    """
    DIRS = ['胜', '平', '负']
    HDIRS = ['让胜', '让平', '让负']

    def _parse(p_str, dirs):
        try:
            p = [float(x.strip().rstrip('%')) / 100 for x in str(p_str).split('/')]
        except Exception:
            return None
        if len(p) != 3 or max(p) <= 0:
            return None
        s = sum(p)
        return [x / s for x in p]

    def _decompose(probs_list, actual_idxs, n_bins=10):
        """Murphy 分解: 对每类做二分类分解后求和 (多分类 BS = Σ 各类 BS)"""
        N = len(actual_idxs)
        clim = [actual_idxs.count(k) / N for k in range(3)]
        rel = res = unc = 0.0
        per_class = {}
        for k in range(3):
            bins = {}
            for p, ai in zip(probs_list, actual_idxs):
                b = min(int(p[k] * n_bins), n_bins - 1)
                bins.setdefault(b, []).append((p[k], 1.0 if ai == k else 0.0))
            rel_k = res_k = 0.0
            for b, items in bins.items():
                nb = len(items)
                p_bar = sum(x[0] for x in items) / nb
                o_bar = sum(x[1] for x in items) / nb
                rel_k += (nb / N) * (p_bar - o_bar) ** 2
                res_k += (nb / N) * (o_bar - clim[k]) ** 2
            unc_k = clim[k] * (1 - clim[k])
            bs_k = sum((p[k] - (1.0 if ai == k else 0.0)) ** 2
                       for p, ai in zip(probs_list, actual_idxs)) / N
            per_class[DIRS[k]] = {'brier': round(bs_k, 4),
                                  'reliability': round(rel_k, 4),
                                  'resolution': round(res_k, 4),
                                  'uncertainty': round(unc_k, 4)}
            rel += rel_k
            res += res_k
            unc += unc_k
        return {'reliability': round(rel, 4), 'resolution': round(res, 4),
                'uncertainty': round(unc, 4), 'climatology': [round(x, 4) for x in clim],
                'per_class': per_class}

    def _block(probs_list, actual_idxs):
        if not probs_list:
            return None
        N = len(probs_list)
        bs = sum(sum((p[k] - (1.0 if ai == k else 0.0)) ** 2 for k in range(3))
                 for p, ai in zip(probs_list, actual_idxs)) / N
        dec = _decompose(probs_list, actual_idxs)
        clim = dec['climatology']
        bs_clim = sum(clim[k] * (1 - clim[k]) for k in range(3))
        return {
            'brier': round(bs, 4),
            'bs_clim': round(bs_clim, 4),
            'bss_clim': round(1 - bs / bs_clim, 4) if bs_clim > 0 else None,
            'bss_uniform': round(1 - bs / (2 / 3), 4),
            'decomposition': dec,
            'n': N,
        }

    had_probs, had_actuals, binary_scores = [], [], []
    hhad_probs, hhad_actuals = [], []
    for v in verified_matches:
        p = _parse(v.get('pred_had_p', ''), DIRS)
        actual = v.get('actual_had')
        if p and actual in DIRS:
            ai = DIRS.index(actual)
            had_probs.append(p)
            had_actuals.append(ai)
            pred_dir = v.get('pred_had_dir', '')
            if pred_dir in DIRS:
                hit = 1.0 if v.get('had_hit') else 0.0
                binary_scores.append((p[DIRS.index(pred_dir)] - hit) ** 2)
        hp = _parse(v.get('pred_hhad_p', ''), HDIRS)
        hactual = v.get('actual_hhad')
        if hp and hactual in HDIRS:
            hhad_probs.append(hp)
            hhad_actuals.append(HDIRS.index(hactual))

    had = _block(had_probs, had_actuals)
    if not had:
        return {'brier': None, 'interpretation': '数据不足'}

    bss = had['bss_clim']
    if bss is None:
        interp = '基准不适用(样本实际结果单一, BSS 无定义)'
    elif bss >= 0.15:
        interp = '优秀(BSS≥0.15)'
    elif bss >= 0.05:
        interp = '良好(0.05≤BSS<0.15)'
    elif bss >= 0:
        interp = '一般(仅略优于气候基准)'
    else:
        interp = '需改进(不如气候基准)'

    hhad = _block(hhad_probs, hhad_actuals)
    dec = had['decomposition']
    return {
        'brier': had['brier'],                       # 主口径: multiclass
        'brier_multi': had['brier'],
        'brier_binary': round(sum(binary_scores) / len(binary_scores), 4) if binary_scores else None,
        'n': had['n'],
        'bs_clim': had['bs_clim'],
        'bss_clim': had['bss_clim'],
        'bss_uniform': had['bss_uniform'],
        'climatology': dec['climatology'],
        'decomposition': {'reliability': dec['reliability'],
                          'resolution': dec['resolution'],
                          'uncertainty': dec['uncertainty']},
        'per_class': dec['per_class'],
        'hhad_brier': hhad['brier'] if hhad else None,
        'hhad_bss': hhad['bss_clim'] if hhad else None,
        'hhad_decomposition': ({'reliability': hhad['decomposition']['reliability'],
                                'resolution': hhad['decomposition']['resolution'],
                                'uncertainty': hhad['decomposition']['uncertainty']} if hhad else None),
        'interpretation': interp,
    }


def verify_kelly_bets(verified_matches):
    """验证Kelly投注策略的实际收益
    
    检查预测中标记为value=True的投注是否真的盈利
    """
    kelly_bets = []
    for v in verified_matches:
        # 从prediction中获取kelly数据(Pro 3.0新增)
        pred = v.get('prediction', v)  # 兼容不同数据结构
        kelly_data = None
        if isinstance(pred, dict):
            kelly_data = pred.get('kelly')
        if not kelly_data:
            # 从verified_match中直接获取
            continue

        had_kelly = kelly_data.get('HAD', {})
        if not had_kelly.get('value'):
            continue

        stake_pct = had_kelly.get('stake_pct')
        if stake_pct is None or stake_pct <= 0:
            continue

        pred_odds = float(v.get('pred_had_odds') or 0)
        if pred_odds <= 0:
            continue

        had_hit = v.get('had_hit')
        if had_hit is None:
            continue

        bet = stake_pct / 100  # 转为比例
        ret = bet * (pred_odds - 1) if had_hit else -bet

        kelly_bets.append({
            'key': v.get('key', ''),
            'stake': round(bet * 100, 1),
            'odds': pred_odds,
            'hit': bool(had_hit),
            'return': round(ret * 100, 1),
        })

    if not kelly_bets:
        return None

    total_stake = sum(b['stake'] for b in kelly_bets)
    total_return = sum(b['return'] for b in kelly_bets)
    # 修正ROI计算
    roi = (total_return / total_stake * 100) if total_stake > 0 else 0

    return {
        'bets': kelly_bets,
        'total_stake': round(total_stake, 1),
        'total_return': round(total_return, 1),
        'roi': round(roi, 1),
        'profitable': total_return > 0,
    }






def metric_skill_analysis(verified_matches, market_hit=None, window=20,
                          market_model_hit=None, market_n=None):
    """四指标基准技能分 + 时间趋势 — Ultra 17.0

    覆盖 HAD命中率 / HHAD命中率 / RPS / macro-F1:
      - 基准技能分: 多数类、均匀、气候分布、市场(可选)四类基准
      - macro-F1 结构上限: 零预测类(如平)使 F1=0, 上限=(3-零预测类数)/3,
        避免把"结构上限 0.667"误读成"离满分 1.0 还差很远"
      - 时间趋势: 前后半对比 + 非重叠滚动窗口(默认20场)

    HHAD 口径说明(2026-11-12 核查):
      分母 = hhad_hit 非 None 且实际让球方向可归一化的场次, 不因 HAD 概率缺失被剔除。
      覆盖率分母 = 本批至少有一项有效 HAD/HHAD 验证数据的场次。
      受让胜/受让平/受让负 与 让胜/让平/让负 经 _norm_dir 归一化,
      仅按 '让胜/让平/让负' 字面过滤会漏掉受让盘, 得出偏低的命中率。
    """
    DIRS = ['胜', '平', '负']

    def _parse(s):
        try:
            p = [float(x.strip().rstrip('%')) / 100 for x in str(s).split('/')]
        except Exception:
            return None
        if len(p) != 3 or max(p) <= 0:
            return None
        t = sum(p)
        return [x / t for x in p]

    def _rps(p, ai):
        cp = [p[0], p[0] + p[1]]
        co = [1.0 if ai == 0 else 0.0, 1.0 if ai <= 1 else 0.0]
        return sum((a - b) ** 2 for a, b in zip(cp, co)) / 2

    def _macro_f1(cm):
        f1s = []
        for k in range(3):
            tp = cm[k][k]
            pr = sum(cm[k])
            sp = sum(cm[j][k] for j in range(3))
            prec = tp / pr if pr else 0.0
            rec = tp / sp if sp else 0.0
            f1s.append(2 * prec * rec / (prec + rec) if prec + rec else 0.0)
        return f1s

    recs = []
    for v in verified_matches:
        p = _parse(v.get('pred_had_p'))
        actual = v.get('actual_had')
        pred_dir = v.get('pred_had_dir')
        had_valid = bool(p and actual in DIRS and pred_dir in DIRS)
        hhad_hit = v.get('hhad_hit')
        hhad_ai = _norm_dir(v.get('actual_hhad'))
        hhad_valid = hhad_hit is not None and hhad_ai in DIRS
        if not had_valid and not hhad_valid:
            continue
        recs.append({
            'p': p if had_valid else None,
            'ai': DIRS.index(actual) if actual in DIRS else None,
            'pi': DIRS.index(pred_dir) if pred_dir in DIRS else None,
            'hhad_hit': hhad_hit if hhad_valid else None,
            'hhad_ai': hhad_ai,
            'date': str(v.get('verify_date') or v.get('date')
                        or v.get('matchDate') or v.get('match_date') or ''),
        })
    had_recs = [x for x in recs if x['p'] is not None]
    n = len(had_recs)
    if n < 10:
        return {'available': False, 'note': f'样本不足(n={n})'}

    def _block(items):
        had = [x for x in items if x['p'] is not None]
        m = len(had)
        if not m:
            return None
        cm = [[0] * 3 for _ in range(3)]
        for x in had:
            cm[x['pi']][x['ai']] += 1
        f1s = _macro_f1(cm)
        zero_pred = [DIRS[k] for k in range(3) if sum(cm[k]) == 0]
        hh = [x for x in items
              if x['hhad_hit'] is not None and x['hhad_ai'] in DIRS]
        hh_actuals = [x['hhad_ai'] for x in hh]
        actuals = [x['ai'] for x in had]
        maj_n = max(actuals.count(k) for k in range(3))
        clim = [actuals.count(k) / m for k in range(3)]
        rps_v = sum(_rps(x['p'], x['ai']) for x in had) / m
        clim_rps = sum(_rps(clim, x['ai']) for x in had) / m
        uni_rps = sum(_rps([1 / 3] * 3, x['ai']) for x in had) / m
        ceiling = (3 - len(zero_pred)) / 3
        return {
            'n': m,
            'had_hit_rate': round(sum(1 for x in had if x['pi'] == x['ai']) / m, 4),
            'majority_baseline': round(maj_n / m, 4),
            'hhad_n': len(hh),
            'hhad_coverage': round(len(hh) / len(items), 4),
            'hhad_hit_rate': round(sum(1 for x in hh if x['hhad_hit']) / len(hh), 4) if hh else None,
            'hhad_majority': (round(max(hh_actuals.count(k) for k in DIRS) / len(hh_actuals), 4)
                              if hh_actuals else None),
            'rps': round(rps_v, 4),
            'rpss_clim': round(1 - rps_v / clim_rps, 4) if clim_rps > 0 else None,
            'rpss_uniform': round(1 - rps_v / uni_rps, 4),
            'macro_f1': round(sum(f1s) / 3, 4),
            'per_class_f1': [round(x, 4) for x in f1s],
            'zero_pred_classes': zero_pred,
            'macro_f1_ceiling': round(ceiling, 4),
            'macro_f1_ceiling_ratio': round((sum(f1s) / 3) / ceiling, 4) if ceiling > 0 else None,
        }

    overall = _block(recs)
    # 多数类 macro-F1 基准(全猜多数类), 与 HAD 有效样本保持一致
    maj_idx = max(range(3), key=lambda k: sum(1 for x in had_recs if x['ai'] == k))
    cm_maj = [[0] * 3 for _ in range(3)]
    for x in had_recs:
        cm_maj[maj_idx][x['ai']] += 1
    maj_f1 = sum(_macro_f1(cm_maj)) / 3
    overall['macro_f1_majority_baseline'] = round(maj_f1, 4)
    overall['had_delta_majority_pp'] = round(
        (overall['had_hit_rate'] - overall['majority_baseline']) * 100, 2)
    if market_hit is not None:
        # 市场对比优先使用 McNemar 配对样本, 避免总体模型命中率与配对子样本市场命中率混比
        paired_model_hit = (market_model_hit if market_model_hit is not None
                            else overall['had_hit_rate'])
        overall['market_hit_rate'] = market_hit
        overall['market_model_hit_rate'] = paired_model_hit
        overall['market_n'] = market_n
        overall['had_delta_market_pp'] = round((paired_model_hit - market_hit) * 100, 2)
    if overall['hhad_hit_rate'] is not None and overall['hhad_majority'] is not None:
        overall['hhad_delta_majority_pp'] = round(
            (overall['hhad_hit_rate'] - overall['hhad_majority']) * 100, 2)

    # 时间趋势
    dated = [x for x in recs if x['date']]
    trend = {'available': False}
    rolling = []
    if len(dated) >= 20:
        dated.sort(key=lambda x: x['date'])
        dates = sorted(set(x['date'] for x in dated))
        split = dates[len(dates) // 2]
        first = _block([x for x in dated if x['date'] < split])
        second = _block([x for x in dated if x['date'] >= split])
        deltas = {}
        for k in ('had_hit_rate', 'hhad_hit_rate', 'rps', 'macro_f1'):
            a, b = (first or {}).get(k), (second or {}).get(k)
            if a is not None and b is not None:
                # RPS 越低越好, 其余越高越好; 无变化单独标为持平
                if k == 'rps':
                    direction = '改善' if b < a else ('退化' if b > a else '持平')
                else:
                    direction = '改善' if b > a else ('退化' if b < a else '持平')
                deltas[k] = {'first': a, 'second': b, 'delta': round(b - a, 4),
                             'direction': direction}
        trend = {'available': True, 'split_date': split,
                 'first': first, 'second': second, 'deltas': deltas}
        for i in range(0, len(dated), window):
            chunk = dated[i:i + window]
            if len(chunk) < max(10, window // 2):
                continue
            b = _block(chunk)
            if not b:
                continue
            rolling.append({'range': f'{chunk[0]["date"]}~{chunk[-1]["date"]}',
                            'n': b['n'], 'had': b['had_hit_rate'],
                            'hhad': b['hhad_hit_rate'], 'rps': b['rps'],
                            'macro_f1': b['macro_f1']})
    return {'available': True, 'n': n, 'total_n': len(recs), 'overall': overall,
            'trend': trend, 'rolling': rolling}


def _wilson_interval(hits, n, z=1.96):
    """Wilson 得分区间 — 小样本比例区间, 优于正态近似"""
    if n <= 0:
        return 0.0, 1.0
    p = hits / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


def _num(value, default=0.0):
    """宽松转float — 兼容 '', None, '58%', '1.85'"""
    if value is None or value == '':
        return default
    try:
        number = float(str(value).strip().rstrip('%'))
    except Exception:
        return default
    return number if math.isfinite(number) else default


def _primary_market(v):
    market = str(v.get('primary_market') or v.get('pb_market') or '').strip()
    if market in ('HAD', 'HHAD'):
        return market
    option = v.get('pb_option') or v.get('primary_bet') or ''
    if isinstance(option, str):
        option = option.strip().replace(' ', '')
        if option.startswith('HHAD'):
            return 'HHAD'
        if option.startswith('HAD'):
            return 'HAD'
    return ''


def recompute_primary_hit(v):
    """按最终保存的主推市场、选项和赛果重算三态命中。"""
    market = _primary_market(v)
    if market not in ('HAD', 'HHAD'):
        return None
    option = v.get('pb_option') or v.get('primary_bet')
    if not isinstance(option, str):
        return None
    body = option.strip().replace(' ', '')
    if body.startswith('HHAD'):
        prefix = 'HHAD'
    elif body.startswith('HAD'):
        prefix = 'HAD'
    else:
        prefix = ''
    if prefix and prefix != market:
        return None
    if prefix:
        body = body[len(prefix):]
    actual = v.get('actual_hhad') if market == 'HHAD' else v.get('actual_had')
    predicted = _norm_dir(body)
    result = _norm_dir(actual)
    if predicted is None or result is None:
        return None
    return predicted == result


def _primary_odds(v):
    return _num(v.get('pb_odds'), default=None)


def betting_roi_analysis(verified_matches, n_bootstrap=1000, seed=42):
    """本批 ROI / 最大回撤 / 比赛日聚类 Bootstrap 区间 — Ultra 18.0

    口径:
      固定 1 单位注额, 命中按欧洲赔率结算: 净收益 = 赔率-1, 未中 = -1。
      ROI = 净收益 / 总注额。按验证日期累计, 并计算最大回撤 (单位: 注)。
      Bootstrap 按比赛日整簇重采样, 同日多场不视为相互独立。

    同时输出赔率分档与主推层级分档, 用于定位亏损来源; 并与 Kelly 策略对照。
    """
    import random

    def _settle(items, odds_fn, hit_fn):
        bets = []
        for v in items:
            odds = _num(odds_fn(v))
            if odds <= 1.0:
                continue
            hit = hit_fn(v)
            if hit is None:
                continue
            hit = bool(hit)
            bets.append({
                'date': str(v.get('verify_date') or v.get('match_date')
                            or v.get('matchDate') or ''),
                'cluster_date': str(v.get('match_date') or v.get('matchDate')
                                    or v.get('verify_date') or ''),
                'key': str(v.get('key') or v.get('match_key') or ''),
                'odds': odds,
                'hit': hit,
                'ret': odds - 1.0 if hit else -1.0,
                'level': str(v.get('guide_level') or ''),
            })
        return bets

    def _summary(bets):
        n = len(bets)
        if not n:
            return {'available': False}
        hits = sum(1 for b in bets if b['hit'])
        net = sum(b['ret'] for b in bets)
        daily = {}
        for b in sorted(bets, key=lambda x: (x['date'], x['key'])):
            d = b['date'] or '未知'
            daily[d] = daily.get(d, 0.0) + b['ret']
        cum = peak = max_dd = 0.0
        curve = []
        for d in sorted(daily):
            cum += daily[d]
            peak = max(peak, cum)
            max_dd = max(max_dd, peak - cum)
            curve.append({'date': d, 'net': round(daily[d], 2), 'cum': round(cum, 2)})

        day_returns = {}
        for b in bets:
            day_returns.setdefault(b['cluster_date'] or '未知', []).append(b['ret'])
        n_days = len(day_returns)
        roi_ci95 = None
        if n_days >= 2 and n_bootstrap > 0:
            rng = random.Random(seed)
            days = list(day_returns.values())
            means = []
            for _ in range(n_bootstrap):
                sampled_days = [days[rng.randrange(n_days)] for _ in range(n_days)]
                sampled_returns = [ret for day in sampled_days for ret in day]
                means.append(sum(sampled_returns) / len(sampled_returns))
            means.sort()
            lo = means[max(0, int(0.025 * n_bootstrap) - 1)]
            hi = means[min(n_bootstrap - 1, int(0.975 * n_bootstrap))]
            roi_ci95 = [round(lo, 6), round(hi, 6)]

        bucket_defs = [(0.0, 1.5, '≤1.50'), (1.5, 2.0, '1.50-2.00'),
                       (2.0, 3.0, '2.00-3.00'), (3.0, 1e9, '>3.00')]
        by_odds = {}
        for low, high, label in bucket_defs:
            group = [b for b in bets if low < b['odds'] <= high]
            if group:
                by_odds[label] = {
                    'n': len(group),
                    'hits': sum(1 for b in group if b['hit']),
                    'roi': round(sum(b['ret'] for b in group) / len(group), 4),
                }
        by_level = {}
        for level in sorted({b['level'] for b in bets if b['level']}):
            group = [b for b in bets if b['level'] == level]
            by_level[level] = {
                'n': len(group),
                'hits': sum(1 for b in group if b['hit']),
                'rate': round(sum(1 for b in group if b['hit']) / len(group), 4),
                'roi': round(sum(b['ret'] for b in group) / len(group), 4),
            }

        return {
            'available': True, 'n': n, 'hits': hits,
            'hit_rate': round(hits / n, 4),
            'net': round(net, 4), 'roi': round(net / n, 6),
            'roi_ci95': roi_ci95,
            'roi_ci_method': 'match_date_cluster_bootstrap', 'n_days': n_days,
            'max_drawdown': round(max_dd, 4),
            'avg_odds': round(sum(b['odds'] for b in bets) / n, 4),
            'curve': curve, 'by_odds': by_odds, 'by_level': by_level,
        }

    def _guide_odds(v):
        bet = str(v.get('guide_bet') or '')
        return (v.get('pred_hhad_odds') if bet.startswith(('让', '受让'))
                else v.get('pred_had_odds'))

    had = _summary(_settle(verified_matches, lambda v: v.get('pred_had_odds'),
                           lambda v: v.get('had_hit')))
    primary = _summary(_settle(verified_matches, _primary_odds, recompute_primary_hit))
    guide = _summary(_settle(verified_matches, _guide_odds, lambda v: v.get('guide_hit')))

    kelly = verify_kelly_bets(verified_matches)

    parts = []
    for label, out in (('HAD', had), ('PDF主推', primary), ('四档引导', guide)):
        if out.get('available'):
            parts.append(f"{label} ROI={out['roi']*100:+.2f}% "
                         f"(净{out['net']:+.2f}单位/回撤{out['max_drawdown']:.2f})")
    interp = '; '.join(parts) if parts else '无可结算注单(缺少有效赔率)'

    return {
        'available': bool(had.get('available') or primary.get('available')
                          or guide.get('available')),
        'scope': 'batch',
        'had': had, 'primary': primary, 'guide': guide,
        'kelly': kelly, 'interpretation': interp,
    }


def primary_direction_analysis(verified_matches, min_bin=8):
    """主推方向: 覆盖率 / 命中 / 概率校准 / 动态门槛 — Ultra 18.0

    主推 = PDF 给出的 primary_bet。除了命中率, 这里检查"声称概率是否可信":
    以 1/赔率 作为市场隐含胜率分箱, 对比实际命中率; 并给出建议下注门槛。
    """
    total = len(verified_matches)
    primary_candidates = [v for v in verified_matches
                          if v.get('pb_option') or v.get('primary_bet')]
    primary = []
    pb = []
    for v in verified_matches:
        hit = recompute_primary_hit(v)
        if hit is None:
            continue
        market = _primary_market(v)
        row = dict(v)
        row['primary_hit'] = hit
        row['_pb_hit_calc'] = hit
        row['primary_market'] = market
        primary.append(row)
        pb.append(row)
    guide = [v for v in verified_matches if v.get('guide_hit') is not None]

    def _rate(rows, key):
        if not rows:
            return {'n': 0, 'hits': 0, 'rate': None, 'ci95': None}
        hits = sum(1 for v in rows if v.get(key))
        lo, hi = _wilson_interval(hits, len(rows))
        return {'n': len(rows), 'hits': hits, 'rate': round(hits / len(rows), 4),
                'ci95': [round(lo, 4), round(hi, 4)]}

    by_level = {}
    for level in sorted({str(v.get('guide_level') or '') for v in guide} - {''}):
        by_level[level] = _rate([v for v in guide if str(v.get('guide_level') or '') == level],
                                'guide_hit')

    by_market = {}
    for market in sorted({str(v.get('primary_market') or '') for v in primary} - {''}):
        by_market[market] = _rate(
            [v for v in primary if str(v.get('primary_market') or '') == market], '_pb_hit_calc')

    # 概率校准: 市场隐含胜率分箱 vs 实际命中
    bins = [(0.0, 0.33, '<33%'), (0.33, 0.45, '33-45%'),
            (0.45, 0.60, '45-60%'), (0.60, 1.01, '≥60%')]
    calibration = []
    for low, high, label in bins:
        group = []
        for v in primary:
            odds = _primary_odds(v)
            if odds is None or odds <= 1.0:
                continue
            if low < (1.0 / odds) <= high:
                group.append(v)
        if not group:
            continue
        hits = sum(1 for v in group if v.get('_pb_hit_calc'))
        implied = sum(1.0 / _primary_odds(v) for v in group) / len(group)
        avg_odds = sum(_primary_odds(v) for v in group) / len(group)
        lo_w, _ = _wilson_interval(hits, len(group))
        calibration.append({
            'bin': label, 'n': len(group), 'hits': hits,
            'actual': round(hits / len(group), 4),
            'implied': round(implied, 4),
            'avg_odds': round(avg_odds, 4),
            'ev_lower': round(lo_w * avg_odds - 1, 4),
        })

    # 动态门槛: 从高隐含胜率往下, 找到 Wilson 下界仍为正期望的最低分箱
    threshold = {'recommended_min_implied': None, 'reason': '样本不足, 不建议设门槛'}
    usable = [c for c in calibration if c['n'] >= min_bin]
    if usable:
        threshold['reason'] = '各隐含胜率档的正期望下界均 ≤0, 建议观望'
        for c in reversed(usable):
            if c['ev_lower'] > 0:
                threshold = {
                    'recommended_min_implied': c['implied'],
                    'bin': c['bin'],
                    'ev_lower': c['ev_lower'],
                    'reason': (f"{c['bin']} 区间 n={c['n']}, "
                               f"Wilson下界EV={c['ev_lower']:+.3f} > 0"),
                }
            else:
                break

    overall_p = _rate(primary, '_pb_hit_calc')
    unresolved = len(primary_candidates) - len(primary)
    if primary:
        interp = (f"主推候选 {len(primary_candidates)}/{total} 场, "
                  f"可判定 {len(primary)} 场, 命中 {(overall_p['rate'] or 0)*100:.1f}% "
                  f"(95%CI {(overall_p['ci95'] or [0, 0])[0]*100:.0f}-"
                  f"{(overall_p['ci95'] or [0, 0])[1]*100:.0f}%)")
        if unresolved:
            interp += f"; {unresolved} 场不可判定, 不计入分母"
        if threshold['recommended_min_implied'] is not None:
            interp += f"; 建议仅投隐含胜率≥{threshold['recommended_min_implied']*100:.0f}% 的主推"
        else:
            interp += '; 各档均未跑出正期望, 建议观望'
    else:
        interp = (f"主推候选 {len(primary_candidates)}/{total} 场, "
                  "暂无可判定赛果, 不计入命中率分母")

    return {
        'available': bool(primary_candidates),
        'n': total,
        'primary': overall_p,
        'pb': _rate(pb, '_pb_hit_calc'),
        'guide': _rate(guide, 'guide_hit'),
        'primary_candidates': len(primary_candidates),
        'primary_unresolved': unresolved,
        'coverage': round(len(primary) / total, 4) if total else 0.0,
        'candidate_coverage': round(len(primary_candidates) / total, 4) if total else 0.0,
        'resolved_coverage': round(len(primary) / total, 4) if total else 0.0,
        'guide_coverage': round(len(guide) / total, 4) if total else 0.0,
        'by_level': by_level, 'by_market': by_market,
        'calibration': calibration, 'threshold': threshold,
        'interpretation': interp,
    }


def _poisson_pmf(lam, k):
    if lam <= 0:
        return 1.0 if k == 0 else 0.0
    return math.exp(-lam) * (lam ** k) / math.factorial(k)


def _poisson_nll(lam, y):
    """Poisson 负对数似然 (省略 log(y!) 常数项, 各口径可比)"""
    lam = max(0.05, lam)
    return lam - y * math.log(lam)


def xg_lambda_analysis(verified_matches, max_goal=8):
    """xG/λ 质量评估 — Ultra 20.1

    对每场已验证比赛, 用赛前滚动统计 (fetch_xg_rolling_stats) 重算
    xG 口径 λ, 与真实比分比较, 输出 proper scoring 指标:
      nll  — Poisson 负对数似然 (越低越好)
      mae  — 场均 |λ-实际进球|
      bias — 场均 (λ-实际进球), 正=高估; 等于"水平偏差/2", 会掩盖主客倾斜
      rps  — 由 λ 推出的 1X2 概率与实际赛果的 Ranked Probability Score

    Ultra 20.1 口径修正 (对齐生产链路):
      λ = 中性λ × 主场优势 (engine/lambda_model.py 的 home_adv 乘除法)。
      旧口径只用中性 λ, 会稳定报出"主队低估/客队高估"的假缺口。
      同时把 bias 拆成两项:
        level_bias — 水平偏差 (总λ-总进球), 反映进球总量口径
        tilt_bias  — 倾角偏差 ((λ主-λ客)-(实际主-实际客)), 反映主客分配
      恒等式: bias_home = level/2 + tilt/2, bias_away = level/2 - tilt/2。

    同时统计 xG 数据来源: real(team_xg) vs proxy(实际进球代理), 用于
    判断"真实 xG 是否已落地"。全部计算只读, 不写库。
    """
    from v215_e2e import fetch_xg_rolling_stats
    from engine.lambda_model import opponent_adjusted_lambdas
    try:
        from v215_e2e import LEAGUE_AVG_GF_MAP, LEAGUE_HOME_ADV
    except Exception:
        LEAGUE_AVG_GF_MAP, LEAGUE_HOME_ADV = {}, {}

    acc = {'n': 0, 'nll': 0.0, 'ae': 0.0, 'bias': 0.0, 'rps': 0.0,
           'lam_h': 0.0, 'lam_a': 0.0, 'goals_h': 0, 'goals_a': 0,
           'lam_h0': 0.0, 'lam_a0': 0.0, 'bias_neutral': 0.0,
           'bias_h': 0.0, 'bias_a': 0.0, 'ha': 0.0}
    by_league = {}
    real_n = proxy_n = missing = 0
    for v in verified_matches or []:
        score = str(v.get('actual_score') or '')
        m = re.match(r'^\s*(\d+)\s*[:：-]\s*(\d+)\s*$', score)
        if not m:
            continue
        hs, as_ = int(m.group(1)), int(m.group(2))
        date = str(v.get('match_date') or v.get('verify_date') or '')
        league = str(v.get('league') or '')
        home = str(v.get('home') or '')
        away = str(v.get('away') or '')
        if not (date and home and away):
            continue
        xg_h = fetch_xg_rolling_stats(home, date, league)
        xg_a = fetch_xg_rolling_stats(away, date, league)
        if not xg_h or not xg_a:
            missing += 1
            continue
        base = LEAGUE_AVG_GF_MAP.get(league, 1.3)
        lam_h0, lam_a0, _ = opponent_adjusted_lambdas(xg_h, xg_a, base)
        lam_h0 = max(0.05, min(lam_h0, 5.0))
        lam_a0 = max(0.05, min(lam_a0, 5.0))
        # Ultra 20.1 (口径对齐生产): 生产链路在 engine/lambda_model.py 才乘主场优势,
        # 评估若只用中性 λ, 会稳定报出"主队低估/客队高估"的假缺口 —
        # 大样本实测(1,456 场): 中性口径 bias 主 -0.175(5.2 SE)/客 +0.132,
        # 乘 HA 后收敛到 主 -0.038(1.1 SE)/客 +0.008, 即 HA 本身是校准的。
        _ha = LEAGUE_HOME_ADV.get(league, 1.15)
        lam_h = max(0.05, min(lam_h0 * _ha, 5.0))
        lam_a = max(0.05, min(lam_a0 / _ha, 5.0))
        # 1X2 概率 (独立 Poisson)
        ph = [_poisson_pmf(lam_h, k) for k in range(max_goal + 1)]
        pa = [_poisson_pmf(lam_a, k) for k in range(max_goal + 1)]
        p_h = p_d = p_a = 0.0
        for i in range(max_goal + 1):
            for j in range(max_goal + 1):
                p = ph[i] * pa[j]
                if i > j:
                    p_h += p
                elif i == j:
                    p_d += p
                else:
                    p_a += p
        tot = p_h + p_d + p_a
        p_h, p_d, p_a = p_h / tot, p_d / tot, p_a / tot
        outcome = 0 if hs > as_ else (1 if hs == as_ else 2)
        o1 = 1.0 if outcome <= 0 else 0.0
        o2 = 1.0 if outcome <= 1 else 0.0
        rps_v = ((p_h - o1) ** 2 + (p_h + p_d - o2) ** 2) / 2.0

        is_real = bool(xg_h.get('has_xg') and xg_a.get('has_xg'))
        if is_real:
            real_n += 1
        else:
            proxy_n += 1

        acc['n'] += 1
        acc['nll'] += _poisson_nll(lam_h, hs) + _poisson_nll(lam_a, as_)
        acc['ae'] += abs(lam_h - hs) + abs(lam_a - as_)
        acc['bias'] += (lam_h - hs) + (lam_a - as_)
        acc['rps'] += rps_v
        acc['lam_h'] += lam_h
        acc['lam_a'] += lam_a
        acc['lam_h0'] += lam_h0
        acc['lam_a0'] += lam_a0
        acc['bias_neutral'] += (lam_h0 - hs) + (lam_a0 - as_)
        acc['bias_h'] += lam_h - hs
        acc['bias_a'] += lam_a - as_
        acc['ha'] += _ha
        acc['goals_h'] += hs
        acc['goals_a'] += as_

        lb = by_league.setdefault(league or '未知', {'n': 0, 'nll': 0.0, 'ae': 0.0, 'rps': 0.0})
        lb['n'] += 1
        lb['nll'] += _poisson_nll(lam_h, hs) + _poisson_nll(lam_a, as_)
        lb['ae'] += abs(lam_h - hs) + abs(lam_a - as_)
        lb['rps'] += rps_v

    n = acc['n']
    if not n:
        return {'available': False, 'n': 0, 'missing': missing,
                'real_n': real_n, 'proxy_n': proxy_n,
                'note': '无可评估场次 (缺赛前球队统计或比分)'}
    out = {
        'available': True,
        'n': n,
        'nll': round(acc['nll'] / (2 * n), 6),
        'mae': round(acc['ae'] / (2 * n), 6),
        # bias = 两侧均值 = 水平偏差/2 (含主场优势的生产口径)
        'bias': round(acc['bias'] / (2 * n), 6),
        'bias_neutral': round(acc['bias_neutral'] / (2 * n), 6),
        'bias_home': round(acc['bias_h'] / n, 6),
        'bias_away': round(acc['bias_a'] / n, 6),
        'level_bias': round((acc['lam_h'] + acc['lam_a']
                             - acc['goals_h'] - acc['goals_a']) / n, 6),
        'tilt_bias': round((acc['lam_h'] - acc['lam_a']
                            - acc['goals_h'] + acc['goals_a']) / n, 6),
        'home_adv_mean': round(acc['ha'] / n, 4),
        'rps': round(acc['rps'] / n, 6),
        'lam_mean_home': round(acc['lam_h'] / n, 4),
        'lam_mean_away': round(acc['lam_a'] / n, 4),
        'lam_mean_home_neutral': round(acc['lam_h0'] / n, 4),
        'lam_mean_away_neutral': round(acc['lam_a0'] / n, 4),
        'goals_mean_home': round(acc['goals_h'] / n, 4),
        'goals_mean_away': round(acc['goals_a'] / n, 4),
        'real_n': real_n, 'proxy_n': proxy_n,
        'real_share': round(real_n / n, 4),
        'missing': missing,
        'by_league': {},
    }
    for lg, d in sorted(by_league.items(), key=lambda kv: -kv[1]['n'])[:8]:
        out['by_league'][lg] = {
            'n': d['n'],
            'nll': round(d['nll'] / (2 * d['n']), 4),
            'mae': round(d['ae'] / (2 * d['n']), 4),
            'rps': round(d['rps'] / d['n'], 4),
        }
    if real_n:
        out['note'] = f"xG 来源: 真实 {real_n} 场 / 代理 {proxy_n} 场"
    else:
        out['note'] = ('xG 全为实际进球代理 (team_xg 无数据): '
                       'overperformance/PPDA 两段修正未生效, 结果仅反映攻防口径')
    return out


__all__ = [
    '_CAL_DIRS',
    '_CAL_HDIRS',
    '_wilson_ci',
    '_exact_binom_sf',
    '_power_at',
    '_min_detectable_effect',
    'calculate_significance',
    '_bh_fdr',
    'stratified_significance',
    '_shin_probs',
    'mcnemar_vs_market',
    '_betacf',
    '_beta_cdf',
    '_beta_ppf',
    'bayesian_hit_rate',
    '_logit',
    '_sigmoid',
    '_cal_parse_probs',
    '_cal_bin_stats',
    '_hosmer_lemeshow',
    '_calibration_slope_intercept',
    '_spiegelhalter_z',
    '_fit_platt',
    '_platt_logloss',
    '_recalibration_check',
    '_iso_predict',
    'evaluate_conf_calibrator',
    '_calibration_samples',
    '_calibration_core',
    'load_calibration_history',
    'calibration_analysis',
    'confusion_matrix_analysis',
    'confusion_matrix_stratified',
    '_aggregate_stats_by_date',
    'cusum_drift_detection',
    'cusum_metric_drift',
    '_norm_cdf',
    '_gamma_p_series',
    '_gamma_q_cf',
    '_chi2_sf',
    '_norm_ppf',
    '_percentile_ci',
    '_bca_ci',
    'bootstrap_confidence_interval',
    'bootstrap_metrics',
    'logistic_factor_analysis',
    'calculate_brier_score',
    'verify_kelly_bets',
    'metric_skill_analysis',
    '_wilson_interval',
    '_num',
    'recompute_primary_hit',
    'betting_roi_analysis',
    'primary_direction_analysis',
    '_poisson_pmf',
    '_poisson_nll',
    'xg_lambda_analysis',
]

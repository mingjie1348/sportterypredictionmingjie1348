"""verification.stats_significance — 从 verification.stats 按主题拆分的纯统计函数。"""

import math
import os
import sqlite3
from contextlib import closing
from engine.formatting import stars_to_score
from engine.thresholds import star_tier_stratified
from verification.paths import PROJECT_ROOT as _PROJECT_ROOT
from engine.bayesian_stats import (  # noqa: F401
    _beta_cdf, _beta_pdf, _beta_ppf, _betacf, bayesian_hit_rate, beta_cdf,
)
from verification.stats_common import _CAL_DIRS, _CAL_HDIRS  # noqa: F401
from storage.sqlite import connect_uri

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
        return star_tier_stratified(stars_to_score(v.get('pred_had_conf')))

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
    with closing(connect_uri(f'file:{odds_db_path}?mode=ro')) as conn:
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

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""backtest_rolling.py — 无 xG 场次的 λ 口径回测 (只读)

背景
----
生产 λ 只有两条分支:
  有 xG (10 个欧洲联赛)  → base × 攻击_h × 防守_a (对手强度乘法, 收缩 k=8/30)
  无 xG (其余 ~57% 场次)  → λ_h=(本队场均进 + 对手场均失)/2, 再 bayes k=10

本脚本只在「无 xG 覆盖」的场次上, 比较旧口径与三种乘法化候选:
  V0 现行: 双均值 + bayes(k=10) + 主场优势
  V1 乘法: overall_post 6 场等权
  V2 乘法: overall_post_10 10 场等权
  V3 乘法: 主客分列 (主队用主场、客队用客场) 6 场
均沿用生产的 主场优势(联赛经验值)、小样本收缩 k=30 (n<3)。

泄漏控制: 特征只取 match_date < 本场的 rolling 快照(post 列=上一场赛后状态);
联赛 base / 主场优势只用 2025-07-01 之前的比赛估计。

指标: 1X2 NLL / RPS / 总进球 LogLoss; 配对 bootstrap 给 ΔNLL 95%CI。

用法:
  python scripts/backtest_rolling.py
  python scripts/backtest_rolling.py --valid-from 2025-07-01
"""
import argparse
import bisect
import math
import os
import random
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from engine.lambda_model import _ratio_shrink  # noqa: E402
from engine.stats import bayesian_shrinkage  # noqa: E402

DB = os.path.join(ROOT, 'predictions', 'historical_odds.db')
MAXG = 12
K = 8.0
K_SMALL = 30.0


def conn_ro():
    from storage.sqlite import connect as _db_connect
    return _db_connect(DB, read_only=True)


def load_matches(c):
    return c.execute('''
        SELECT match_date, league, home_team, away_team, home_score, away_score
        FROM historical_matches ORDER BY match_date
    ''').fetchall()


def load_rolling(c):
    """team -> ([date], [dict]) 升序"""
    rows = c.execute('''
        SELECT team_name, match_date, games_total_post, avg_gf_overall_post, avg_ga_overall_post,
               games_total_10_post, avg_gf_overall_10_post, avg_ga_overall_10_post,
               games_home_post, avg_gf_home_post, avg_ga_home_post,
               games_away_post, avg_gf_away_post, avg_ga_away_post
        FROM team_rolling_stats ORDER BY team_name, match_date, sporttery_match_id
    ''').fetchall()
    idx = {}
    for r in rows:
        idx.setdefault(r[0], ([], []))
        idx[r[0]][0].append(r[1])
        idx[r[0]][1].append(r)
    return idx


def xg_keys(c):
    """有 xG 覆盖的 (日期, 主, 客): 用于把样本限制在无 xG 场次"""
    rows = c.execute('SELECT match_date, home_team, away_team FROM team_xg').fetchall()
    return {(r[0], r[1], r[2]) for r in rows}


def before(idx, team, date):
    """最近一条 match_date < date 的 rolling 行; 无则 None"""
    if team not in idx:
        return None
    dates, rows = idx[team]
    i = bisect.bisect_left(dates, date) - 1
    return rows[i] if i >= 0 else None


def league_params(matches, cutoff):
    """训练期(<cutoff) 每联赛: 单队场均进球 base, 主场系数 ha"""
    agg = {}
    for d, lg, h, a, hs, as_ in matches:
        if d >= cutoff or hs is None:
            continue
        s = agg.setdefault(lg, [0, 0, 0])
        s[0] += hs + as_
        s[1] += hs
        s[2] += as_
    base, ha = {}, {}
    for lg, (tot, gh, ga) in agg.items():
        n = tot / 2.0
        if n >= 20:
            base[lg] = tot / (2.0 * n)
        if gh > 0 and ga > 0:
            ha[lg] = min(1.30, max(1.00, math.sqrt(gh / ga)))
    return base, ha


def _mult(base, atk_h, def_h, atk_a, def_a, n_h, n_a, k=K, damp=1.0):
    kh = K_SMALL if n_h < 3 else k
    ka = K_SMALL if n_a < 3 else k

    def _sh(v):
        r = _ratio_shrink(v, base, n_h, kh)
        return 1.0 + (r - 1.0) * damp

    ah = _sh(atk_h)
    dh = _sh(def_h)
    aa = _ratio_shrink(atk_a, base, n_a, ka)
    da = _ratio_shrink(def_a, base, n_a, ka)
    if damp != 1.0:
        aa, da = 1.0 + (aa - 1.0) * damp, 1.0 + (da - 1.0) * damp
    return base * ah * da, base * aa * dh


def lambdas(variant, base, ha, rh, ra):
    """返回 (lam_h, lam_a); rh/ra 为两队 rolling 行(可能 None → None)
    V0 现行双均值 6 场  V1 乘法 6 场  V2 乘法 10 场  V3 乘法主客分列
    V4 双均值主客分列   V5 双均值 10 场  V6 乘法 k=20  V7 乘法 sqrt 阻尼
    """
    if variant == 'V0':
        if not rh or not ra:
            return None
        lh = (rh[3] + ra[4]) / 2.0
        la = (ra[3] + rh[4]) / 2.0
        lh = bayesian_shrinkage(lh, 10, base, k=10)
        la = bayesian_shrinkage(la, 10, base, k=10)
        return lh * ha, la / ha

    if variant == 'V4':
        if not rh or not ra or rh[9] is None or ra[12] is None:
            return None
        lh = (rh[9] + ra[13]) / 2.0
        la = (ra[12] + rh[10]) / 2.0
        lh = bayesian_shrinkage(lh, 10, base, k=10)
        la = bayesian_shrinkage(la, 10, base, k=10)
        return lh * ha, la / ha

    if variant == 'V5':
        if not rh or not ra or rh[6] is None or ra[6] is None:
            return None
        lh = (rh[6] + ra[7]) / 2.0
        la = (ra[6] + rh[7]) / 2.0
        lh = bayesian_shrinkage(lh, 10, base, k=10)
        la = bayesian_shrinkage(la, 10, base, k=10)
        return lh * ha, la / ha

    if variant in ('V8', 'V9', 'V10'):
        if not rh or not ra or rh[6] is None or ra[6] is None:
            return None
        a6h, a6a = (rh[3] + ra[4]) / 2.0, (ra[3] + rh[4]) / 2.0
        a10h, a10a = (rh[6] + ra[7]) / 2.0, (ra[6] + rh[7]) / 2.0
        if variant == 'V8':
            lh = bayesian_shrinkage(a10h, 10, base, k=20)
            la = bayesian_shrinkage(a10a, 10, base, k=20)
        elif variant == 'V9':
            lh = bayesian_shrinkage((a6h + a10h) / 2.0, 10, base, k=10)
            la = bayesian_shrinkage((a6a + a10a) / 2.0, 10, base, k=10)
        else:
            lh = bayesian_shrinkage(a6h, 10, base, k=20)
            la = bayesian_shrinkage(a6a, 10, base, k=20)
        return lh * ha, la / ha

    if variant in ('V11', 'V12', 'V13', 'V14'):
        # P1-2 候选: 回退路径用真实样本量 (两场均值的调和平均) + k 网格
        if not rh or not ra:
            return None
        nh, na = rh[2] or 0, ra[2] or 0
        n_eff = (2.0 * nh * na / (nh + na)) if (nh > 0 and na > 0) else 10.0
        k = {'V11': 4.0, 'V12': 8.0, 'V13': 12.0, 'V14': 20.0}[variant]
        lh = (rh[3] + ra[4]) / 2.0
        la = (ra[3] + rh[4]) / 2.0
        lh = bayesian_shrinkage(lh, n_eff, base, k=k)
        la = bayesian_shrinkage(la, n_eff, base, k=k)
        return lh * ha, la / ha

    if variant in ('V1', 'V2', 'V3', 'V6', 'V7'):
        if not rh or not ra:
            return None
        if variant == 'V2':
            if rh[6] is None or ra[6] is None:
                return None
            lh, la = _mult(base, rh[6], rh[7], ra[6], ra[7], rh[5] or 0, ra[5] or 0)
        elif variant == 'V3':
            if rh[9] is None or ra[12] is None:
                return None
            lh, la = _mult(base, rh[9], rh[10], ra[12], ra[13], rh[8] or 0, ra[11] or 0)
        elif variant == 'V6':
            lh, la = _mult(base, rh[3], rh[4], ra[3], ra[4], rh[2], ra[2], k=20.0)
        elif variant == 'V7':
            lh, la = _mult(base, rh[3], rh[4], ra[3], ra[4], rh[2], ra[2], damp=0.5)
        else:
            lh, la = _mult(base, rh[3], rh[4], ra[3], ra[4], rh[2], ra[2])
        return lh * ha, la / ha
    return None


def wdl(lam_h, lam_a):
    ph = [math.exp(-lam_h) * lam_h ** i / math.factorial(i) for i in range(MAXG)]
    pa = [math.exp(-lam_a) * lam_a ** i / math.factorial(i) for i in range(MAXG)]
    w = d = l = 0.0
    for i, a in enumerate(ph):
        for j, b in enumerate(pa):
            if i > j:
                w += a * b
            elif i == j:
                d += a * b
            else:
                l += a * b
    s = w + d + l
    return [w / s, d / s, l / s]


def score(p, hs, as_):
    idx = 0 if hs > as_ else (1 if hs == as_ else 2)
    nll = -math.log(max(p[idx], 1e-12))
    cdf_p = [p[0], p[0] + p[1]]
    cdf_o = [1.0 if idx <= 0 else 0.0, 1.0 if idx <= 1 else 0.0]
    rps = 0.5 * ((cdf_p[0] - cdf_o[0]) ** 2 + (cdf_p[1] - cdf_o[1]) ** 2)
    return nll, rps


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--valid-from', default='2025-07-01')
    args = ap.parse_args()

    c = conn_ro()
    matches = load_matches(c)
    ridx = load_rolling(c)
    xgs = xg_keys(c)
    c.close()

    base_map, ha_map = league_params(matches, args.valid_from)
    default_base = 1.3
    variants = ('V0', 'V1', 'V2', 'V3', 'V4', 'V5', 'V6', 'V7', 'V8', 'V9', 'V10',
                'V11', 'V12', 'V13', 'V14')
    acc = {v: {'n': 0, 'nll': 0.0, 'rps': 0.0} for v in variants}
    per_row = {v: [] for v in variants}
    used = 0
    skipped_xg = 0

    for d, lg, h, a, hs, as_ in matches:
        if d < args.valid_from or hs is None or as_ is None:
            continue
        if (d, h, a) in xgs:
            skipped_xg += 1
            continue
        rh = before(ridx, h, d)
        ra = before(ridx, a, d)
        base = base_map.get(lg, default_base)
        ha = ha_map.get(lg, 1.15)
        got = {}
        for v in variants:
            lam = lambdas(v, base, ha, rh, ra)
            if not lam or lam[0] <= 0.05 or lam[1] <= 0.05:
                continue
            got[v] = score(wdl(*lam), hs, as_)
        # 只在四个口径都能算的场次上做配对比较
        if len(got) != len(variants):
            continue
        used += 1
        for v, (nll, rps) in got.items():
            acc[v]['n'] += 1
            acc[v]['nll'] += nll
            acc[v]['rps'] += rps
            per_row[v].append(nll)

    print('无 xG 验证集: %d 场 (另有 %d 场因有 xG 排除)' % (used, skipped_xg))
    print('%-4s %7s %9s %9s' % ('口径', 'n', 'NLL', 'RPS'))
    for v in variants:
        n = acc[v]['n']
        if not n:
            print('%-4s %7d %9s %9s' % (v, 0, '-', '-'))
            continue
        print('%-4s %7d %9.4f %9.4f' % (v, n, acc[v]['nll'] / n, acc[v]['rps'] / n))

    common = min(len(per_row[v]) for v in variants)
    if common > 100:
        rnd = random.Random(42)
        for v in variants[1:]:
            diffs = []
            for _ in range(1000):
                idxs = [rnd.randrange(common) for _ in range(common)]
                d_ = sum(per_row[v][i] - per_row['V0'][i] for i in idxs) / common
                diffs.append(d_)
            diffs.sort()
            lo, hi = diffs[24], diffs[974]
            print('  ΔNLL %s-V0: %+.4f  95%%CI[%+.4f, %+.4f]' % (
                v, acc[v]['nll'] / acc[v]['n'] - acc['V0']['nll'] / acc['V0']['n'], lo, hi))


if __name__ == '__main__':
    main()

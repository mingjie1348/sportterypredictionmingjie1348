#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""backtest_xg_value.py — 量化 xG 分支相对无 xG 回退的增益 (只读)

目的
----
P4 想扩 xG 覆盖, 但先要回答: 在已有 xG 的场次上, 「走 xG 分支」比「走实际进球
回退」到底好多少? 若差值很小, 扩覆盖的收益就不值得投入抓取工程。

口径 (两侧完全相同, 只切换球队强度来源)
  V_xg : opponent_adjusted_lambdas —— base × 攻击_h × 防守_a (base=联赛单队场均进球,
         收缩 k=8, n<3 时 k=30), 攻击/防守来自 team_xg 的混合 xG
  V_fb : 生产回退 —— λ_h=(本队场均进 + 对手场均失)/2, bayes k=10
两者都乘/除同一个联赛主场优势; 不叠加超额回调、PPDA、O/U 缩放 (那些是共有后处理)。

泄漏控制: 球队强度只用 match_date < 本场的记录; 联赛 base / 主场优势只用
--valid-from 之前的比赛估计。

用法:
  python scripts/backtest_xg_value.py
  python scripts/backtest_xg_value.py --valid-from 2025-07-01 --by-league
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

from engine.lambda_model import opponent_adjusted_lambdas  # noqa: E402
from engine.stats import bayesian_shrinkage  # noqa: E402

DB = os.path.join(ROOT, 'predictions', 'historical_odds.db')
MAXG = 12


def conn_ro():
    uri = 'file:%s?mode=ro&immutable=1' % DB.replace('\\', '/')
    return sqlite3.connect(uri, uri=True)


def load_matches(c):
    return c.execute('''
        SELECT match_date, league, home_team, away_team, home_score, away_score
        FROM historical_matches ORDER BY match_date
    ''').fetchall()


def load_rolling(c):
    rows = c.execute('''
        SELECT team_name, match_date, avg_gf_overall_post, avg_ga_overall_post
        FROM team_rolling_stats ORDER BY team_name, match_date, sporttery_match_id
    ''').fetchall()
    idx = {}
    for r in rows:
        idx.setdefault(r[0], ([], []))
        idx[r[0]][0].append(r[1])
        idx[r[0]][1].append(r)
    return idx


def load_xg(c):
    """(date,h,a) -> (hg,ag,hxg,axg); 以及 team -> 升序序列"""
    rows = c.execute('''
        SELECT match_date, home_team, away_team, home_goals, away_goals,
               home_xg, away_xg
        FROM team_xg WHERE home_xg IS NOT NULL AND away_xg IS NOT NULL
        ORDER BY match_date
    ''').fetchall()
    key, seq = {}, {}
    for d, h, a, hg, ag, hx, ax in rows:
        key[(d, h, a)] = (hg, ag, hx, ax)
        for team, f, agst, gf, ga in ((h, hx, ax, hg, ag), (a, ax, hx, ag, hg)):
            seq.setdefault(team, ([], []))
            seq[team][0].append(d)
            seq[team][1].append((f, agst, gf, ga))
    return key, seq


def league_params(matches, cutoff):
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


def prior(seq, team, date):
    """match_date < date 的累计 (n, xg_for, xg_against, goals_for, goals_against)"""
    if team not in seq:
        return None
    dates, rows = seq[team]
    i = bisect.bisect_left(dates, date)
    if i <= 0:
        return None
    n = i
    sf = sum(r[0] for r in rows[:i])
    sa = sum(r[1] for r in rows[:i])
    gf = sum(r[2] for r in rows[:i])
    ga = sum(r[3] for r in rows[:i])
    return n, sf / n, sa / n, gf / n, ga / n


def xg_stats(p, base):
    n, xf, xa, gf, _ga = p
    return {
        'n_games': n,
        'avg_xg_for': xf,
        'avg_xg_against': xa,
        'overperformance': gf - xf,
        'avg_ppda': None,
    }


def rolling_before(idx, team, date):
    if team not in idx:
        return None
    dates, rows = idx[team]
    i = bisect.bisect_left(dates, date) - 1
    return rows[i] if i >= 0 else None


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


def ci(diffs, rnd):
    n = len(diffs)
    boots = []
    for _ in range(1000):
        boots.append(sum(diffs[rnd.randrange(n)] for _ in range(n)) / n)
    boots.sort()
    return boots[24], boots[974]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--valid-from', default='2025-07-01')
    ap.add_argument('--leagues', nargs='*', default=None,
                    help='只评估指定联赛, 如 --leagues 欧冠 欧罗巴')
    ap.add_argument('--by-league', action='store_true')
    args = ap.parse_args()

    c = conn_ro()
    matches = load_matches(c)
    ridx = load_rolling(c)
    xkey, xseq = load_xg(c)
    c.close()

    base_map, ha_map = league_params(matches, args.valid_from)
    acc = {'xg': [0, 0.0, 0.0], 'fb': [0, 0.0, 0.0]}
    pairs, league_acc = [], {}
    used = 0

    for d, lg, h, a, hs, as_ in matches:
        if d < args.valid_from or hs is None or as_ is None:
            continue
        if args.leagues and lg not in args.leagues:
            continue
        if (d, h, a) not in xkey:
            continue
        ph, pa = prior(xseq, h, d), prior(xseq, a, d)
        rh, ra = rolling_before(ridx, h, d), rolling_before(ridx, a, d)
        if not ph or not pa or not rh or not ra:
            continue
        if rh[2] is None or ra[2] is None:
            continue
        base = base_map.get(lg, 1.3)
        ha = ha_map.get(lg, 1.15)

        lam_xh, lam_xa, _ = opponent_adjusted_lambdas(
            xg_stats(ph, base), xg_stats(pa, base), base)
        lam_fh = bayesian_shrinkage((rh[2] + ra[3]) / 2.0, 10, base, k=10)
        lam_fa = bayesian_shrinkage((ra[2] + rh[3]) / 2.0, 10, base, k=10)

        lam_xh, lam_xa = lam_xh * ha, lam_xa / ha
        lam_fh, lam_fa = lam_fh * ha, lam_fa / ha
        if min(lam_xh, lam_xa, lam_fh, lam_fa) <= 0.05:
            continue

        sx = score(wdl(lam_xh, lam_xa), hs, as_)
        sf = score(wdl(lam_fh, lam_fa), hs, as_)
        used += 1
        acc['xg'][0] += 1
        acc['xg'][1] += sx[0]
        acc['xg'][2] += sx[1]
        acc['fb'][0] += 1
        acc['fb'][1] += sf[0]
        acc['fb'][2] += sf[1]
        pairs.append((sx[0], sf[0], lg))

    if not used:
        print('无可比较场次')
        return

    nx, nf = acc['xg'][0], acc['fb'][0]
    print('验证集: %d 场 (holdout %s 起, 仅取有 xG 的场次)' % (used, args.valid_from))
    print('%-6s %7s %9s %9s' % ('口径', 'n', 'NLL', 'RPS'))
    for k, lab in (('xg', 'V_xg'), ('fb', 'V_fb')):
        v = acc[k]
        print('%-6s %7d %9.4f %9.4f' % (lab, v[0], v[1] / v[0], v[2] / v[0]))

    diffs = [p[0] - p[1] for p in pairs]
    lo, hi = ci(diffs, random.Random(42))
    print('  ΔNLL V_xg-V_fb: %+.4f  95%%CI[%+.4f, %+.4f]' % (
        sum(diffs) / len(diffs), lo, hi))

    if args.by_league:
        agg = {}
        for dx, df, lg in pairs:
            s = agg.setdefault(lg, [0, 0.0, 0.0])
            s[0] += 1
            s[1] += dx
            s[2] += df
        print('\n%-10s %6s %9s %9s %9s' % ('联赛', 'n', 'NLL_xg', 'NLL_fb', 'Δ'))
        for lg, (n, sx, sf) in sorted(agg.items(), key=lambda kv: -kv[1][0]):
            print('%-10s %6d %9.4f %9.4f %+9.4f' % (
                lg, n, sx / n, sf / n, (sx - sf) / n))


if __name__ == '__main__':
    main()

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""backtest_xg.py — xG 输入口径回测（只读，不改库不改生产参数）

背景
----
team_xg 入库值 = W*射门回归xG + (1-W)*实际进球（P3，W=0.5 固定）。
纯射门xG 与 实际进球 都在库里，因此任意 W 的混合值可离线还原：
    xg(W) = goals + W * (shot_xg - goals)
窗口默认 40 场等权（2026-11-17 标定，原 10）。

本脚本回答两个问题（λ 链路与生产一致：同联赛优先、n<3 收缩、对手强度乘法、
超额回调保留生产口径）：
  Step 2  窗口等权 → 指数时间衰减，半衰期取多少？
  Step 3  W=0.5 固定 → 分联赛标定，哪些联赛真的该偏离 0.5？

结论（25/26 样本外 4,371 场）：
  Step 2 时间衰减全部劣于等权（hl=3/5/7/10 → NLL 1.0449/1.0401/1.0385/1.0375
         vs 等权 1.0362），不采用；真正有效的是把窗口从 10 拉到 40
         （NLL 1.0362→1.0215, RPS 0.2170→0.2119）。
  Step 3 全局 W 在 0.40/0.50 之间只差 1e-4（噪声）；分联赛选参后段确认
         NLL 仅改善 8e-4（<0.005 判定线），不采用。

指标：胜平负 NLL / RPS，总进球(0..6,7+) LogLoss。
Step 3 用「前段选参 / 后段确认」两段切分，避免在同一批数据上既调参又评估。

用法
----
  python scripts/backtest_xg.py                # 全部分析
  python scripts/backtest_xg.py --window 10
"""
import argparse
import bisect
import math
import os
import sqlite3
import sys
from collections import defaultdict

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from engine.lambda_model import opponent_adjusted_lambdas  # noqa: E402

DEFAULT_DB = os.path.join(ROOT, 'predictions', 'historical_odds.db')
MAXG = 8
W_GRID = (0.30, 0.40, 0.50, 0.60, 0.70)
HL_GRID = (0, 3, 5, 7, 10)
MIN_LEAGUE_N = 200     # 分联赛选参的最小样本(前段约 8 个月, 单联赛约 230~350 场)


def connect_ro(path):
    uri = 'file:%s?mode=ro&immutable=1' % path.replace('\\', '/')
    return sqlite3.connect(uri, uri=True)


def load_rows(conn):
    return conn.cursor().execute('''
        SELECT match_date, league, home_team, away_team, home_goals, away_goals,
               home_xg, away_xg, home_xg_shot, away_xg_shot
        FROM team_xg
        WHERE home_xg IS NOT NULL AND away_xg IS NOT NULL
          AND home_xg_shot IS NOT NULL AND away_xg_shot IS NOT NULL
          AND home_goals IS NOT NULL AND away_goals IS NOT NULL
        ORDER BY match_date
    ''').fetchall()


def build_timeline(rows):
    """每队按日期排序: (date, league, gf, ga, shot_for, shot_against)"""
    tl = defaultdict(list)
    for d, lg, h, a, hg, ag, _hxb, _axb, hxs, axs in rows:
        tl[h].append((d, lg, hg, ag, hxs, axs))
        tl[a].append((d, lg, ag, hg, axs, hxs))
    out = {}
    for t, seq in tl.items():
        seq.sort(key=lambda r: r[0])
        out[t] = (seq, [r[0] for r in seq])
    return out


def team_stats(timeline, team, date, league, window, halflife):
    """近 window 场加权统计; 同联赛不足 3 场回退全赛事 (与生产一致)

    halflife=0 → 等权 (生产现状); 否则权重 = 0.5 ** (age / halflife), age=0 为最近一场。
    """
    item = timeline.get(team)
    if not item:
        return None
    seq, dates = item
    end = bisect.bisect_left(dates, date)
    pool = seq[max(0, end - window):end]
    lg_pool = [r for r in pool if r[1] == league]
    if len(lg_pool) >= 3:
        pool = lg_pool
    if not pool:
        return None
    n = len(pool)
    if halflife:
        ws = [0.5 ** (age / halflife) for age in range(n - 1, -1, -1)]
    else:
        ws = [1.0] * n
    tw = sum(ws)
    wmean = lambda i: sum(w * r[i] for w, r in zip(ws, pool)) / tw  # noqa: E731
    return {
        'avg_goals_for': wmean(2), 'avg_goals_against': wmean(3),
        'avg_shot_for': wmean(4), 'avg_shot_against': wmean(5),
        'n_games': n,
    }


def blend(stats, w):
    """任意 W 的混合 xG: goals + W*(shot-goals) — 与库内 W=0.5 完全一致"""
    gf = stats['avg_goals_for'] + w * (stats['avg_shot_for'] - stats['avg_goals_for'])
    ga = stats['avg_goals_against'] + w * (stats['avg_shot_against'] - stats['avg_goals_against'])
    return round(gf, 4), round(ga, 4)


def apply_overperf(lam, op, th=0.3, extra=0.05):
    """复刻 lambda_model 超额回调 (生产口径, 保持不变)"""
    if op <= th:
        return lam
    adj = min(0.10, op * 0.05)
    if op > th + 0.2:
        adj += extra
    return lam * (1 - adj)


def poisson_pmf(lam):
    ps = [math.exp(-lam) * lam ** k / math.factorial(k) for k in range(MAXG + 1)]
    return ps, max(0.0, 1.0 - sum(ps))


def wdl_ttg(lam_h, lam_a):
    ph, rh = poisson_pmf(lam_h)
    pa, ra = poisson_pmf(lam_a)
    ph.append(rh)
    pa.append(ra)
    pw = pd = 0.0
    ttg = [0.0] * 8
    for i, pi in enumerate(ph):
        for j, pj in enumerate(pa):
            p = pi * pj
            if i > j:
                pw += p
            elif i == j:
                pd += p
            s = i + j
            ttg[7 if s >= 7 else s] += p
    total = pw + pd + sum(ph[i] * pa[j] for i in range(len(ph)) for j in range(len(pa)) if i < j)
    return (pw / total, pd / total, 1 - (pw + pd) / total), ttg


def match_scores(probs, ttg, hg, ag):
    obs = 0 if hg > ag else (1 if hg == ag else 2)
    nll = -math.log(max(probs[obs], 1e-12))
    o1 = 1.0 if obs <= 0 else 0.0
    o2 = 1.0 if obs <= 1 else 0.0
    rps = ((probs[0] - o1) ** 2 + (probs[0] + probs[1] - o2) ** 2) / 2
    ll = -math.log(max(ttg[min(hg + ag, 7)], 1e-12))
    return nll, rps, ll


def evaluate(rows, timeline, league_base, d0, d1, window, halflife, w_of_league):
    """返回 (n, NLL, RPS, TTG-LL) 与分联赛明细"""
    tot = [0, 0.0, 0.0, 0.0]
    per_lg = defaultdict(lambda: [0, 0.0, 0.0, 0.0])
    for d, lg, h, a, hg, ag, *_ in rows:
        if not (d0 <= d < d1):
            continue
        sh = team_stats(timeline, h, d, lg, window, halflife)
        sa = team_stats(timeline, a, d, lg, window, halflife)
        if not sh or not sa:
            continue
        w = w_of_league.get(lg, 0.5)
        xfh, xga_h = blend(sh, w)
        xfa, xga_a = blend(sa, w)
        base = league_base.get(lg, 1.3)
        xh = {'avg_xg_for': xfh, 'avg_xg_against': xga_h, 'n_games': sh['n_games']}
        xa = {'avg_xg_for': xfa, 'avg_xg_against': xga_a, 'n_games': sa['n_games']}
        lam_h, lam_a, _ = opponent_adjusted_lambdas(xh, xa, base)
        lam_h = apply_overperf(lam_h, sh['avg_goals_for'] - xfh)
        lam_a = apply_overperf(lam_a, sa['avg_goals_for'] - xfa)
        probs, ttg = wdl_ttg(max(0.05, lam_h), max(0.05, lam_a))
        s = match_scores(probs, ttg, hg, ag)
        for i in range(3):
            tot[i + 1] += s[i]
            per_lg[lg][i + 1] += s[i]
        tot[0] += 1
        per_lg[lg][0] += 1
    return tot, per_lg


def show(tag, tot):
    n = tot[0]
    if not n:
        return None
    return '%-22s %6d %8.4f %8.4f %8.4f' % (tag, n, tot[1] / n, tot[2] / n, tot[3] / n)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--db', default=DEFAULT_DB)
    ap.add_argument('--window', type=int, default=10)
    ap.add_argument('--valid-from', default='2025-07-01')
    ap.add_argument('--split', default='2026-03-01', help='前段选参/后段确认的分界日')
    args = ap.parse_args()

    rows = load_rows(connect_ro(args.db))
    timeline = build_timeline(rows)
    base_acc = defaultdict(lambda: [0, 0.0])
    for d, lg, h, a, hg, ag, *_ in rows:
        if d < args.valid_from:
            base_acc[lg][0] += 2
            base_acc[lg][1] += hg + ag
    league_base = {lg: v[1] / v[0] for lg, v in base_acc.items() if v[0] > 0}
    print('样本 %d 场 | 验证集 >=%s | 分界 %s | window=%d' % (len(rows), args.valid_from, args.split, args.window))

    hdr = '%-22s %6s %8s %8s %8s' % ('口径', 'n', 'NLL', 'RPS', 'TTG-LL')
    print('\n== Step 2: 时间衰减 (W=0.5 固定) ==')
    print(hdr)
    hl_best, hl_best_nll = 0, None
    for hl in HL_GRID:
        tot, _ = evaluate(rows, timeline, league_base, args.valid_from, '9999', args.window, hl, {})
        line = show('半衰期=%s' % ('等权' if hl == 0 else hl), tot)
        if line:
            print(line)
            nll = tot[1] / tot[0]
            if hl_best_nll is None or nll < hl_best_nll:
                hl_best, hl_best_nll = hl, nll
    print('→ 半衰期选择: %s (NLL %.4f)' % ('等权' if hl_best == 0 else hl_best, hl_best_nll))

    print('\n== Step 3: 全局混合权重 W (半衰期=%s) ==' % ('等权' if hl_best == 0 else hl_best))
    print(hdr)
    w_best, w_best_nll = 0.5, None
    for w in W_GRID:
        tot, _ = evaluate(rows, timeline, league_base, args.valid_from, '9999', args.window, hl_best, {lg: w for lg in league_base})
        line = show('W=%.2f' % w, tot)
        if line:
            print(line)
            nll = tot[1] / tot[0]
            if w_best_nll is None or nll < w_best_nll:
                w_best, w_best_nll = w, nll
    print('→ 全局最优 W=%.2f (NLL %.4f)' % (w_best, w_best_nll))

    print('\n== Step 3: 分联赛 W (前段 %s~%s 选参, 后段确认) ==' % (args.valid_from, args.split))
    pick = {}
    for lg in sorted(league_base):
        best_w, best_nll, best_n = None, None, 0
        for w in W_GRID:
            tot, per_lg = evaluate(rows, timeline, league_base, args.valid_from, args.split,
                                   args.window, hl_best, {lg: w})
            n, nll = per_lg[lg][0], (per_lg[lg][1] / per_lg[lg][0] if per_lg[lg][0] else 0)
            if n and (best_nll is None or nll < best_nll):
                best_w, best_nll, best_n = w, nll, n
        if best_w is not None and best_n >= MIN_LEAGUE_N:
            pick[lg] = best_w
        print('  %-4s 前段n=%-4d 选 W=%-4s NLL=%.4f %s' % (
            lg, best_n, best_w, best_nll if best_nll else 0,
            '' if lg in pick else '(样本不足, 保持0.5)'))

    print('\n-- 后段确认: 分联赛W vs 全局W=0.50 --')
    print(hdr)
    tot_a, _ = evaluate(rows, timeline, league_base, args.split, '9999', args.window, hl_best, pick)
    tot_b, _ = evaluate(rows, timeline, league_base, args.split, '9999', args.window, hl_best, {})
    for tag, tot in (('分联赛W', tot_a), ('全局W=0.50', tot_b)):
        line = show(tag, tot)
        if line:
            print(line)
    print('\n判定线: 只有分联赛W 在后段 NLL 改善 >=0.005 且该联赛前段样本>=300 才落地。')


if __name__ == '__main__':
    main()

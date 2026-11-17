#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""backtest_elo.py — Elo 口径升级的样本外回测 (只读, 自行重算评分链)

不读 team_elo_history, 直接从 historical_matches 重算 Elo, 便于比较口径:
  V0 现行: K=30, 净胜球加权, 主场 +65, 全赛事统一, 无赛季回归
  V1 赛季回归 0.85: 跨赛季首场前 elo = 1500 + (elo-1500)*0.85
  V2 赛季回归 0.75
  V3 杯赛 K=15 (联赛仍 K=30)
  V4 杯赛 K=15 + 赛季回归 0.85

评分 → 概率: λ_h = base_lg * exp(θ*d/400), λ_a = base_lg * exp(-θ*d/400),
d = elo_h + 主场优势 - elo_a; θ 在训练期(<valid-from)网格选优, 再在验证期比较。
指标: 1X2 NLL / RPS; 配对 bootstrap 给 ΔNLL 95%CI。

用法: python scripts/backtest_elo.py
"""
import argparse
import math
import os
import random
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(ROOT, 'predictions', 'historical_odds.db')
MAXG = 10
HA = 65.0
BASE = 1500.0
CUP_KEYWORDS = ('杯', '欧冠', '欧罗巴', '欧协', '亚冠', '亚足联', '解放者', '南美',
                '超级杯', '预选', '资格', '世预', '欧国联', '友谊', '国际')

VARIANTS = {
    'V0': dict(k=30.0, cup_k=30.0, reg=1.0),
    'V1': dict(k=30.0, cup_k=30.0, reg=0.85),
    'V2': dict(k=30.0, cup_k=30.0, reg=0.75),
    'V3': dict(k=30.0, cup_k=15.0, reg=1.0),
    'V4': dict(k=30.0, cup_k=15.0, reg=0.85),
}


def is_cup(lg):
    return any(k in (lg or '') for k in CUP_KEYWORDS)


def season_of(date):
    y, m = int(date[:4]), int(date[5:7])
    return y if m >= 7 else y - 1


def expected(d):
    return 1.0 / (1.0 + 10 ** (-d / 400.0))


def gd_factor(gd):
    gd = abs(int(gd or 0))
    if gd <= 1:
        return 1.0
    if gd == 2:
        return 1.5
    return (11.0 + gd) / 8.0


def poisson_wdl(lh, la):
    ph = [math.exp(-lh) * lh ** i / math.factorial(i) for i in range(MAXG)]
    pa = [math.exp(-la) * la ** i / math.factorial(i) for i in range(MAXG)]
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


def nll_rps(p, hs, as_):
    k = 0 if hs > as_ else (1 if hs == as_ else 2)
    nll = -math.log(max(p[k], 1e-12))
    c1 = p[0]
    c2 = p[0] + p[1]
    o1 = 1.0 if k <= 0 else 0.0
    o2 = 1.0 if k <= 1 else 0.0
    return nll, 0.5 * ((c1 - o1) ** 2 + (c2 - o2) ** 2)


def run_variant(rows, cfg, bases):
    """返回 [(date, d, hs, as_, lg)] 的赛前 Elo 差"""
    elo, last_season = {}, {}
    out = []
    for d, lg, h, a, hs, as_ in rows:
        hk, ak = ('id', h[0]) if h[0] else ('name', h[1]), ('id', a[0]) if a[0] else ('name', a[1])
        se = season_of(d)
        if cfg['reg'] != 1.0:
            for key in (hk, ak):
                ls = last_season.get(key)
                if ls is not None and se != ls and key in elo:
                    elo[key] = BASE + (elo[key] - BASE) * cfg['reg']
                last_season[key] = se
        eh, ea = elo.get(hk, BASE), elo.get(ak, BASE)
        diff = eh + HA - ea
        out.append((d, lg, diff, hs, as_))
        # 赛后更新
        ex = expected(diff)
        s_home = 1.0 if hs > as_ else (0.5 if hs == as_ else 0.0)
        k = cfg['cup_k'] if is_cup(lg) else cfg['k']
        w = gd_factor(hs - as_)
        elo[hk] = eh + k * w * (s_home - ex)
        elo[ak] = ea + k * w * ((1 - s_home) - (1 - ex))
    return out


def eval_theta(samples, bases, theta):
    tot, rps = 0.0, 0.0
    for d, lg, diff, hs, as_ in samples:
        b = bases.get(lg, 1.3)
        e = math.exp(max(-1.5, min(1.5, theta * diff / 400.0)))
        lh, la = b * e, b / e
        if lh < 0.05 or la < 0.05:
            continue
        n, r = nll_rps(poisson_wdl(lh, la), hs, as_)
        tot += n
        rps += r
    n = len(samples)
    return tot / n, rps / n


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--valid-from', default='2025-07-01')
    args = ap.parse_args()

    uri = 'file:%s?mode=ro&immutable=1' % DB.replace('\\', '/')
    c = sqlite3.connect(uri, uri=True)
    raw = c.execute('''
        SELECT match_date, league, home_team_id, home_team, away_team_id, away_team,
               home_score, away_score
        FROM historical_matches
        WHERE home_score IS NOT NULL AND away_score IS NOT NULL
        ORDER BY match_date, sporttery_match_id
    ''').fetchall()
    c.close()
    rows = [(r[0], r[1], (r[2], r[3]), (r[4], r[5]), r[6], r[7]) for r in raw]

    agg = {}
    for d, lg, _h, _a, hs, as_ in rows:
        if d >= args.valid_from:
            continue
        s = agg.setdefault(lg, [0, 0])
        s[0] += hs + as_
        s[1] += 1
    bases = {lg: tot / (2.0 * n) for lg, (tot, n) in agg.items() if n >= 20}

    results = {}
    for name, cfg in VARIANTS.items():
        series = run_variant(rows, cfg, bases)
        train = [x for x in series if x[0] < args.valid_from]
        valid = [x for x in series if x[0] >= args.valid_from]
        best = min((eval_theta(train, bases, t / 20.0), t / 20.0) for t in range(4, 25))
        nll, rps = eval_theta(valid, bases, best[1])
        results[name] = (best[1], nll, rps, valid)
        print('%-3s theta=%.2f  valid n=%d  NLL=%.4f  RPS=%.4f' % (
            name, best[1], len(valid), nll, rps))

    base = results['V0']
    per = {}
    for name in VARIANTS:
        vals = []
        for x in results[name][3]:
            b = bases.get(x[1], 1.3)
            e = math.exp(max(-1.5, min(1.5, results[name][0] * x[2] / 400.0)))
            vals.append(nll_rps(poisson_wdl(b * e, b / e), x[3], x[4])[0])
        per[name] = vals
    rnd = random.Random(42)
    n = len(per['V0'])
    for name in list(VARIANTS)[1:]:
        diffs = []
        for _ in range(1000):
            idx = [rnd.randrange(n) for _ in range(n)]
            diffs.append(sum(per[name][i] - per['V0'][i] for i in idx) / n)
        diffs.sort()
        print('  ΔNLL %s-V0: %+.4f  95%%CI[%+.4f, %+.4f]' % (
            name, results[name][1] - base[1], diffs[24], diffs[974]))


if __name__ == '__main__':
    main()

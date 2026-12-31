#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""HHAD 让球线历史基率先验 walk-forward 消融 (B-P1-3, 只读)。

对 historical_odds.db 每场比赛, 仅用其之前 (match_date < 本场) 同联赛最多
1200 场历史, 分别计算:
  - old:  现行未加权口径 (exact 同线; 不足 60 场退同侧, 用各场自身盘口线)
  - new:  B-P1-3 口径 (时间半衰期加权; 同侧回退按当前盘口线判定覆盖)
以本场实际让球结果 (hs-as+gl 的 胜/平/负) 计算先验三向 Brier,
并统计 scope 分布、n_eff 与 pipeline 权重 w_prior 分布。
walk-forward 保证无未来信息 (训练行严格早于测试场次)。

用法:
  python scripts/backtest_hhad_prior.py
  python scripts/backtest_hhad_prior.py --half-lives 365,730,180,0
  (首个半衰期用于统计 scope / n_eff / w_prior 分布; 0=不衰减)
"""
import argparse
import math
import os
import sqlite3
import sys
from datetime import date

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from engine.bayesian_config import load_bayesian_params  # noqa: E402

MAX_HISTORY = 1200


def _load(db_path):
    conn = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True)
    rows = conn.execute(
        "SELECT league, match_date, home_score, away_score, sp_goal_line "
        "FROM historical_matches WHERE home_score IS NOT NULL AND away_score IS NOT NULL "
        "AND sp_goal_line IS NOT NULL AND league IS NOT NULL AND league != '' "
        "ORDER BY league, match_date, id").fetchall()
    conn.close()
    return rows


def _brier(probs, outcome):
    return sum((probs[j] - (1.0 if j == outcome else 0.0)) ** 2 for j in range(3))


def _prior(hist, line, half_life, decay_base_day=None):
    """hist: [(ordinal, hs, as, gl)], 已按日期升序且严格早于测试场。"""
    if not hist:
        return None
    exact = [r for r in hist if abs(r[3] - line) < 1e-6]
    scope = 'exact'
    selected = exact
    if len(exact) < 60:
        side = [r for r in hist if (r[3] > 0) == (line > 0)]
        if len(side) < 60:
            return None
        selected = side
        scope = 'side'

    def _w(r):
        if not half_life:
            return 1.0
        return 0.5 ** (max(0, decay_base_day - r[0]) / float(half_life))

    sw = hw = hd = hl = 0.0
    for r in selected:
        w = _w(r)
        sw += w
        gl_used = line if scope == 'exact' else r[3]
        margin = r[1] - r[2] + gl_used
        if margin > 0:
            hw += w
        elif margin == 0:
            hd += w
        else:
            hl += w
    if sw <= 0:
        return None
    return {'probs': [hw / sw, hd / sw, hl / sw], 'scope': scope,
            'n': len(selected), 'n_eff': sw}


def _old_prior(hist, line):
    if not hist:
        return None
    exact = [r for r in hist if abs(r[3] - line) < 1e-6]
    scope = 'exact'
    selected = exact
    if len(exact) < 60:
        side = [r for r in hist if (r[3] > 0) == (line > 0)]
        if len(side) < 60:
            return None
        selected = side
        scope = 'side'
    hw = hd = hl = 0
    for _o, hs, as_, gl in selected:
        gl_used = line if scope == 'exact' else gl
        margin = hs - as_ + gl_used
        if margin > 0:
            hw += 1
        elif margin == 0:
            hd += 1
        else:
            hl += 1
    n = hw + hd + hl
    if n <= 0:
        return None
    return {'probs': [hw / n, hd / n, hl / n], 'scope': scope, 'n': n, 'n_eff': float(n)}


def run(rows, half_lives, cfg):
    by_league = {}
    for lg, d, hs, as_, gl in rows:
        by_league.setdefault(lg, []).append((date.fromisoformat(str(d)[:10]).toordinal(),
                                             float(hs), float(as_), float(gl), str(d)[:10]))
    cap = float(cfg.get('weight_cap', 0.15))
    k_shrink = float(cfg.get('k_shrink', 150.0))
    side_disc = float(cfg.get('side_weight_discount', 0.5))

    acc = {'old': {'n': 0, 'brier': 0.0},
           'new': {'n': 0, 'brier': 0.0}}
    for hl in half_lives:
        acc[f'new_hl{hl}'] = {'n': 0, 'brier': 0.0}
    scopes = {'exact': 0, 'side': 0}
    weights = []
    neffs = []
    side_old = []
    side_new = []

    for lg, items in by_league.items():
        for i, (day_ord, hs, as_, gl, _d) in enumerate(items):
            # 严格早于本场日期的历史 (同一天的多场不作为本场历史)
            hist_end = i
            while hist_end > 0 and items[hist_end - 1][0] >= day_ord:
                hist_end -= 1
            hist = [(r[0], r[1], r[2], r[3]) for r in items[max(0, hist_end - MAX_HISTORY):hist_end]]
            if len(hist) < 60:
                continue
            margin = hs - as_ + gl
            outcome = 0 if margin > 0 else (1 if margin == 0 else 2)
            old = _old_prior(hist, gl)
            if old is not None:
                acc['old']['n'] += 1
                acc['old']['brier'] += _brier(old['probs'], outcome)
            for hl in half_lives:
                new = _prior(hist, gl, hl, day_ord)
                if new is None:
                    continue
                a = acc[f'new_hl{hl}']
                a['n'] += 1
                a['brier'] += _brier(new['probs'], outcome)
                if hl == half_lives[0]:
                    scopes[new['scope']] += 1
                    w = cap * new['n_eff'] / (new['n_eff'] + k_shrink)
                    if new['scope'] == 'side':
                        w *= side_disc
                    weights.append(min(cap, w))
                    neffs.append(new['n_eff'])
            main_hl = half_lives[0]
            new_main = _prior(hist, gl, main_hl, day_ord)
            if new_main is not None and old is not None and new_main['scope'] == 'side':
                side_old.append(_brier(old['probs'], outcome))
                side_new.append(_brier(new_main['probs'], outcome))
    summary = {}
    for key, a in acc.items():
        if a['n']:
            summary[key] = {'n': a['n'], 'brier': round(a['brier'] / a['n'], 5)}
    return {
        'summary': summary,
        'scopes': scopes,
        'weight_mean': round(sum(weights) / len(weights), 4) if weights else None,
        'weight_p10_p50_p90': (
            [round(sorted(weights)[int(p * (len(weights) - 1))], 4) for p in (0.1, 0.5, 0.9)]
            if weights else None),
        'neff_p10_p50_p90': (
            [round(sorted(neffs)[int(p * (len(neffs) - 1))], 1) for p in (0.1, 0.5, 0.9)]
            if neffs else None),
        'side_brier': {
            'n': len(side_old),
            'old': round(sum(side_old) / len(side_old), 5) if side_old else None,
            'new': round(sum(side_new) / len(side_new), 5) if side_new else None,
        },
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--db', default=os.path.join(ROOT, 'predictions', 'historical_odds.db'))
    ap.add_argument('--half-lives', default='0,730,365,180',
                    help='逗号分隔半衰期(0=不衰减); 首个用于统计权重分布')
    args = ap.parse_args()
    cfg = load_bayesian_params()['hhad_prior']
    hls = [int(x) for x in args.half_lives.split(',') if x.strip()]
    rows = _load(args.db)
    if not rows:
        print('[错误] 历史库无可用样本')
        return 1
    rep = run(rows, hls, cfg)
    print(f'样本联赛数={len({r[0] for r in rows})} 历史行={len(rows)} 配置半衰期={cfg.get("half_life_days")}')
    for k, v in rep['summary'].items():
        print(f'  {k:<14} n={v["n"]:5d} Brier={v["brier"]:.5f}')
    print(f'  scope 分布: {rep["scopes"]}')
    print(f'  n_eff p10/p50/p90: {rep["neff_p10_p50_p90"]}')
    print(f'  w_prior p10/p50/p90: {rep["weight_p10_p50_p90"]} mean={rep["weight_mean"]}')
    print(f'  side 回退Brier: {rep["side_brier"]}')
    return 0


if __name__ == '__main__':
    main()

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""贝叶斯层级 HAD 影子模型 walk-forward A/B (只读, 不接生产)

流程:
  每 28 天一个块: 用 cutoff 前 730 天 (半衰期 180 天) 拟合球队攻防后验,
  预测该块; κ (市场/模型精度权重) 只用此前块已结算残差估计, 不做同批自评。
对比:
  market   归一化 1/赔率 (市场先验)
  model    Gamma-Poisson 层级后验 (无市场)
  post     log λ 精度加权后验 (κ)
  anchor   0.6·model + 0.4·market 概率混合 (现行市场锚的代理, 非生产复算)
指标: Brier / RPS / NLL / 命中 / 平均置信 / top-label ECE / 逐类可靠性,
      配对 bootstrap 差 CI; 按年份与市场 p主 分层。

判定:
  n < --min-n 或 Brier 差 CI 跨 0 → 不给切换建议。
  本脚本不写库、不改生产参数。

用法:
  python scripts/shadow_bayes_had.py
  python scripts/shadow_bayes_had.py --json
  python scripts/shadow_bayes_had.py --start 2024-01-01 --min-n 2000
"""
import argparse
import json
import os
import sqlite3
import sys
from datetime import date

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from engine import bayes_had as bh  # noqa: E402
from verification.metrics import (  # noqa: E402
    class_reliability, ece_top, multiclass_metrics, paired_bootstrap,
    per_sample_losses,
)

HIST_DB = os.path.join(ROOT, 'predictions', 'historical_odds.db')
_OUT = {'H': 0, 'D': 1, 'A': 2}
MODELS = ('market', 'model', 'post', 'anchor')


def _ord(s):
    return date.fromisoformat(str(s)[:10]).toordinal()


def _load(since, until):
    if not os.path.isfile(HIST_DB):
        return None, f'库不存在: {HIST_DB}'
    conn = sqlite3.connect(f'file:{HIST_DB}?mode=ro', uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            'SELECT match_date, league, home_team, away_team, home_score, '
            'away_score, result, sp_had_h, sp_had_d, sp_had_a '
            'FROM historical_matches WHERE result IN (?,?,?) '
            'AND home_score IS NOT NULL AND away_score IS NOT NULL '
            'AND sp_had_h>1 AND sp_had_d>1 AND sp_had_a>1 '
            'AND match_date>=? AND match_date<=? '
            'ORDER BY match_date, id', ('H', 'D', 'A', since, until)).fetchall()
    finally:
        conn.close()
    out = []
    for r in rows:
        out.append({
            'date': r['match_date'], 'league': r['league'] or '?',
            'home': (r['home_team'] or '').strip(),
            'away': (r['away_team'] or '').strip(),
            'yh': int(r['home_score']), 'ya': int(r['away_score']),
            'home_score': int(r['home_score']), 'away_score': int(r['away_score']),
            'y': _OUT[r['result']],
            'h': float(r['sp_had_h']), 'd': float(r['sp_had_d']),
            'a': float(r['sp_had_a']),
        })
    return out, None


class _MarketCache:
    def __init__(self):
        self.cache = {}

    def get(self, m):
        key = (round(m['h'], 2), round(m['d'], 2), round(m['a'], 2))
        if key not in self.cache:
            self.cache[key] = bh.implied_market_lambdas(*key)
        return self.cache[key]


def _norm(p):
    s = sum(p)
    return tuple(x / s for x in p) if s > 0 else None


def run_walk_forward(matches, start, step_days, window_days, half_life,
                     prior_strength, min_train, rho_sample=600, log=None):
    if not matches:
        return [], []
    end = _ord(matches[-1]['date'])
    cut = _ord(start)
    all_ord = [_ord(m['date']) for m in matches]
    market = _MarketCache()
    records, blocks, res_hist = [], [], []
    while cut <= end:
        nxt = cut + step_days
        train = [m for m, d in zip(matches, all_ord)
                 if cut - window_days <= d < cut]
        if len(train) < min_train:
            cut = nxt
            continue
        model = bh.fit_hierarchical(
            train, date.fromordinal(cut), window_days=window_days,
            half_life_days=half_life, prior_strength=prior_strength,
            iterations=5)
        model['rho'] = bh.fit_rho(
            [(m.get('league'), m['home'], m['away'], m['yh'], m['ya'],
              0.5 ** ((cut - d) / half_life), d)
             for m, d in zip(matches, all_ord) if cut - window_days <= d < cut],
            model, sample=rho_sample)
        kappa = bh.precision_kappa(res_hist) if len(res_hist) >= 200 else 0.5
        block_n = 0
        lam_sum = 0.0
        for m, d in zip(matches, all_ord):
            if not (cut <= d < nxt):
                continue
            mkt = market.get(m)
            if mkt is None:
                continue
            lkh, lka, p_mkt = mkt
            lmh, lma = bh.predict_lambdas(model, m['league'], m['home'], m['away'])
            lph, lpa = bh.blend_lambdas(lmh, lma, lkh, lka, kappa)
            p_mod = bh.matrix_to_had(bh.score_matrix(lmh, lma, model['rho']))
            p_post = bh.matrix_to_had(bh.score_matrix(lph, lpa, model['rho']))
            if p_mod is None or p_post is None:
                continue
            p_anchor = _norm(tuple(0.6 * p_mod[i] + 0.4 * p_mkt[i]
                                   for i in range(3)))
            records.append({
                'date': m['date'], 'league': m['league'], 'y': m['y'],
                'p': {'market': p_mkt, 'model': p_mod, 'post': p_post,
                      'anchor': p_anchor},
                'lam_model': lmh + lma, 'lam_market': lkh + lka,
                'lam_post': lph + lpa, 'goals': m['yh'] + m['ya'],
                'lam_model_h': lmh, 'lam_model_a': lma,
                'lam_market_h': lkh, 'lam_market_a': lka,
                'rho': model['rho'],
            })
            res_hist.append((lmh + lma, lkh + lka, m['yh'] + m['ya']))
            block_n += 1
            lam_sum += lmh + lma
        blocks.append({'cutoff': str(date.fromordinal(cut)), 'n': block_n,
                       'n_train': model['n_train'], 'kappa': round(kappa, 4),
                       'rho': round(model['rho'], 3),
                       'lam_model_mean': round(lam_sum / block_n, 3)
                       if block_n else None})
        if log:
            log(f"  {blocks[-1]['cutoff']}: n={block_n} train={model['n_train']} "
                f"κ={kappa:.3f} ρ={model['rho']:+.3f}")
        cut = nxt
    return records, blocks


def _metrics(items):
    out = multiclass_metrics(items)
    out['ece'] = ece_top(items)['ece']
    out['reliability'] = class_reliability(items)
    return out


def summarize(records, min_n, reps):
    n = len(records)
    by_model = {m: _metrics([(r['p'][m], r['y']) for r in records])
                for m in MODELS}
    diffs = {}
    for a, b in (('market', 'post'), ('market', 'model'), ('model', 'post')):
        db = dr = dn = 0.0
        per = []
        for r in records:
            d = per_sample_losses(r['p'][a], r['p'][b], r['y'])
            if not d:
                continue
            db += d[0]; dr += d[1]; dn += d[2]
            per.append(d[0])
        m, lo, hi = paired_bootstrap(per, reps=reps)
        diffs[f'{b}_vs_{a}'] = {
            'dbrier': round(db / n, 6) if n else None,
            'drps': round(dr / n, 6) if n else None,
            'dnll': round(dn / n, 6) if n else None,
            'dbrier_mean': m,
            'dbrier_ci': [lo, hi],
        }
    by_year = {}
    for y in sorted({r['date'][:4] for r in records}):
        sub = [r for r in records if r['date'][:4] == y]
        by_year[y] = {m: _metrics([(r['p'][m], r['y']) for r in sub])
                      for m in MODELS}
    bands = {'<.25': (0.0, 0.25), '.25-.40': (0.25, 0.40),
             '.40-.55': (0.40, 0.55), '>=.55': (0.55, 1.01)}
    by_band = {}
    for label, (lo, hi) in bands.items():
        sub = [r for r in records if lo <= r['p']['market'][0] < hi]
        if sub:
            by_band[label] = {m: _metrics([(r['p'][m], r['y']) for r in sub])
                              for m in MODELS}
    lam = {
        'model': sum(r['lam_model'] for r in records) / n if n else None,
        'market': sum(r['lam_market'] for r in records) / n if n else None,
        'post': sum(r['lam_post'] for r in records) / n if n else None,
        'actual': sum(r['goals'] for r in records) / n if n else None,
    }
    sweep = {}
    if n:
        for k in (0.0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0):
            items = []
            for r in records:
                lh, la = bh.blend_lambdas(
                    r['lam_model_h'], r['lam_model_a'],
                    r['lam_market_h'], r['lam_market_a'], k)
                p = bh.matrix_to_had(bh.score_matrix(lh, la, r['rho']))
                if p is not None:
                    items.append((p, r['y']))
            sweep[f'{k:.1f}'] = multiclass_metrics(items)
    league_kappa = {}
    for lg in sorted({r['league'] for r in records}):
        sub = [r for r in records if r['league'] == lg]
        if len(sub) < 150:
            continue
        league_kappa[lg] = {
            'n': len(sub),
            'kappa': round(bh.precision_kappa(
                [(r['lam_model'], r['lam_market'], r['goals']) for r in sub]), 4),
        }
    d = diffs.get('post_vs_market', {})
    mean = d.get('dbrier_mean')
    lo, hi = d.get('dbrier_ci') or (None, None)
    verdict = _verdict(n, by_model, d, mean, lo, hi, min_n)
    return {
        'n': n, 'models': by_model, 'diffs': diffs,
        'by_year': by_year, 'by_band': by_band,
        'lam_total': lam, 'kappa_sweep': sweep, 'league_kappa': league_kappa,
        'verdict': verdict,
    }


def _verdict(n, by_model, diff, mean, lo, hi, min_n):
    if n == 0:
        return {'status': 'no_data', 'text': '无可用样本'}
    if n < min_n:
        return {'status': 'insufficient',
                'text': f'样本不足 n={n}<{min_n}: 只记录, 不给切换建议'}
    if lo is None or hi is None:
        return {'status': 'no_variance', 'text': 'Brier 差无方差, 无法估计 CI'}
    ece_gain = (by_model['market']['ece'] or 0) - (by_model['post']['ece'] or 0)
    if hi < 0:
        status = 'post_better'
        text = (f'后验 Brier 优于市场 (Δ={mean:+.4f}, CI[{lo:+.4f},{hi:+.4f}], '
                f'ECE 改善 {ece_gain * 100:+.2f}pp)')
        if ece_gain < 0:
            status = 'mixed'
            text += ', 但 ECE 变差 → 仅影子保留'
    elif lo > 0:
        status = 'market_better'
        text = f'市场更优 (Δ={mean:+.4f}, CI[{lo:+.4f},{hi:+.4f}])'
    else:
        status = 'no_diff'
        text = f'Brier 无显著差异 (Δ={mean:+.4f}, CI[{lo:+.4f},{hi:+.4f}])'
    return {'status': status, 'text': text}


def _pct(x):
    return 'n/a' if x is None else f'{x * 100:.1f}%'


def main():
    ap = argparse.ArgumentParser(description='贝叶斯层级 HAD 影子 walk-forward A/B (只读)')
    ap.add_argument('--since', default='2023-01-01', help='建模数据起点')
    ap.add_argument('--start', default='2024-04-01', help='评估起点 (之前只训练)')
    ap.add_argument('--end', default='9999-12-31')
    ap.add_argument('--step', type=int, default=28, help='每块天数')
    ap.add_argument('--window', type=int, default=730, help='训练窗口天数')
    ap.add_argument('--half-life', type=int, default=180, help='时间衰减半衰期')
    ap.add_argument('--prior', type=float, default=12.0, help='Gamma 先验强度')
    ap.add_argument('--min-train', type=int, default=800)
    ap.add_argument('--min-n', type=int, default=1000)
    ap.add_argument('--reps', type=int, default=400)
    ap.add_argument('--json', action='store_true')
    args = ap.parse_args()

    matches, err = _load(args.since, args.end)
    if err:
        print(f'[错误] {err}')
        return 1
    if not matches:
        print('[错误] 无可用历史比赛')
        return 1

    if not args.json:
        print('=== 贝叶斯层级 HAD 影子 walk-forward (只读) ===')
        print(f'数据 {len(matches)} 场 | 评估起点 {args.start} | 块 {args.step} 天')
    records, blocks = run_walk_forward(
        matches, args.start, args.step, args.window, args.half_life,
        args.prior, args.min_train,
        log=None if args.json else (lambda s: print(s)))
    rep = summarize(records, args.min_n, args.reps)
    rep['blocks'] = blocks
    if blocks:
        rep['kappa_range'] = [min(b['kappa'] for b in blocks),
                              max(b['kappa'] for b in blocks)]
        rep['rho_range'] = [min(b['rho'] for b in blocks),
                            max(b['rho'] for b in blocks)]
    rep['start'] = args.start
    rep['step_days'] = args.step

    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=1, default=str))
        return 0

    print(f"\n块数 {len(blocks)} | κ 区间 {rep.get('kappa_range')} "
          f"| ρ 区间 {rep.get('rho_range')}")
    print(f"评估样本 n={rep['n']} | λ总 市场 {rep['lam_total']['market']:.3f} "
          f"模型 {rep['lam_total']['model']:.3f} 后验 {rep['lam_total']['post']:.3f} "
          f"实际 {rep['lam_total']['actual']:.3f}")
    print('\n[总体]')
    print(f"  {'模型':<7} {'Brier':>8} {'RPS':>8} {'NLL':>8} {'ECE':>7} "
          f"{'命中':>7} {'置信':>7}")
    for m in MODELS:
        x = rep['models'][m]
        print(f"  {m:<7} {x['brier']:>8.4f} {x['rps']:>8.4f} {x['nll']:>8.4f} "
              f"{_pct(x['ece']):>7} {_pct(x['hit']):>7} {_pct(x['conf']):>7}")
    for k, d in rep['diffs'].items():
        lo, hi = d['dbrier_ci']
        ci = (f'CI[{lo:+.4f},{hi:+.4f}]' if lo is not None
              else 'CI[n/a]')
        print(f"  ΔBrier {k}: {d['dbrier']:+.4f} {ci} "
              f"| ΔRPS {d['drps']:+.4f} | ΔNLL {d['dnll']:+.4f}")
    post = rep['models']['post']['reliability']
    mkt = rep['models']['market']['reliability']
    print(f"  平局: 市场 {_pct(mkt[1]['pred'])}→实际 {_pct(mkt[1]['actual'])} | "
          f"后验 {_pct(post[1]['pred'])}→实际 {_pct(post[1]['actual'])}")
    print('\n[按年 Brier]')
    for y, b in rep['by_year'].items():
        print(f"  {y}: n={b['post']['n']} " + ' '.join(
            f"{m}={b[m]['brier']:.4f}" for m in MODELS))
    print('\n[按市场 p主 分层 Brier]')
    for label, b in rep['by_band'].items():
        print(f"  {label}: n={b['post']['n']} " + ' '.join(
            f"{m}={b[m]['brier']:.4f}" for m in MODELS))
    if rep.get('kappa_sweep'):
        print('\n[κ 扫描 Brier]  (0=纯模型, 1=纯市场)')
        print('  ' + ' '.join(
            f"{k}:{v['brier']:.4f}" for k, v in rep['kappa_sweep'].items()))
    if rep.get('league_kappa'):
        top = sorted(rep['league_kappa'].items(),
                     key=lambda kv: kv[1]['n'], reverse=True)[:10]
        print('\n[按联赛精度权重 κ]')
        for lg, v in top:
            print(f"  {lg}: n={v['n']} κ={v['kappa']:.3f}")
    print('\n  ' + rep['verdict']['text'])
    return 0


if __name__ == '__main__':
    sys.exit(main())

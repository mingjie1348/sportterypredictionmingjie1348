#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""选场评分口径影子 A/B (只读): 星级 vs 历史命中率 vs 概率

现状 engine/bet_decision.py 的选场以星级 (conf, SWOT 前/后混读) 为主;
本脚本在已结算场次上离线复算三种"同一场在 HAD/HHAD 之间取哪边"的口径:
  A 星级: 直接复用 build_candidates 的现行逻辑 (生产口径)
  B 历史命中率: 同门槛(赔率>1、★≥2、HAD 已开盘)下取 conf_hit_rate 高者
  C 概率: 同门槛下取该市场主方向概率高者
命中按 verify_history 的 actual_had / actual_hhad 判定。

只在 A 与替代口径都给出候选的同一批比赛上做配对比较;
同时按实际选项赔率计算平注 ROI, 置信区间按比赛日聚类 bootstrap。
n<min-n 时只记录, 不给上线建议 (生产选场不变)。

用法:
  python scripts/shadow_selection.py
  python scripts/shadow_selection.py --min-n 50 --json
"""
import argparse
import glob
import json
import math
import os
import random
import re
import sqlite3
import sys
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from engine.bet_decision import build_candidates, stars_to_score  # noqa: E402
from verification.db_utils import latest_verified_history_filter  # noqa: E402
from verification.directions import cmp_dir  # noqa: E402
from verification.metrics import paired_bootstrap  # noqa: E402
from verification.paths import DB_PATH as REG_DB  # noqa: E402
from verification.stats import _wilson_ci, recompute_primary_hit  # noqa: E402

PRED_DIR = os.path.join(os.environ.get('SPORTTERY_WORKSPACE') or ROOT, 'predictions')
MIN_STAR = 2.0


def _f(v):
    try:
        f = float(v)
        return f if f > 0 and math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _payoff(odds, hit):
    odds = _f(odds)
    if odds is None or odds <= 1.0 or hit is None:
        return None
    return odds - 1.0 if hit else -1.0


def _cluster_mean_ci(day_values, reps=1000, seed=42):
    if not day_values or not any(day_values):
        return None, None, None
    n = sum(len(values) for values in day_values)
    mean = sum(sum(values) for values in day_values) / n
    flat = [value for values in day_values for value in values]
    if len(day_values) < 2 or n < 2 or max(flat) - min(flat) < 1e-12:
        return mean, None, None
    rng = random.Random(seed)
    means = []
    for _ in range(reps):
        sampled = [day_values[rng.randrange(len(day_values))]
                   for _ in range(len(day_values))]
        values = [value for day in sampled for value in day]
        means.append(sum(values) / len(values))
    means.sort()
    return mean, means[int(0.025 * reps)], means[min(reps - 1, int(0.975 * reps))]


def _flat_return_summary(records):
    valid = []
    for rec in records:
        payoff = _payoff(rec.get('odds'), rec.get('hit'))
        if payoff is not None:
            valid.append((rec.get('date') or 'unknown', payoff))
    by_date = {}
    for date, payoff in valid:
        by_date.setdefault(date, []).append(payoff)
    n = len(valid)
    net = sum(payoff for _, payoff in valid)
    mean, lo, hi = _cluster_mean_ci(list(by_date.values()))
    return {
        'n': n, 'hits': sum(payoff > 0 for _, payoff in valid),
        'hit_rate': round(sum(payoff > 0 for _, payoff in valid) / n, 4) if n else None,
        'net': round(net, 4) if n else None, 'roi': round(mean, 4) if mean is not None else None,
        'roi_ci': [round(lo, 4), round(hi, 4)] if lo is not None else None,
        'n_days': len(by_date),
    }


def _paired_return_summary(pairs):
    a_days, b_days, delta_days = {}, {}, {}
    for a, b in pairs:
        a_ret = _payoff(a.get('odds'), a.get('hit'))
        b_ret = _payoff(b.get('odds'), b.get('hit'))
        if a_ret is None or b_ret is None:
            continue
        date = a.get('date') or b.get('date') or 'unknown'
        a_days.setdefault(date, []).append(a_ret)
        b_days.setdefault(date, []).append(b_ret)
        delta_days.setdefault(date, []).append(b_ret - a_ret)
    a_mean, a_lo, a_hi = _cluster_mean_ci(list(a_days.values()))
    b_mean, b_lo, b_hi = _cluster_mean_ci(list(b_days.values()))
    delta, lo, hi = _cluster_mean_ci(list(delta_days.values()))
    return {
        'n': sum(len(values) for values in delta_days.values()),
        'a_roi': round(a_mean, 4) if a_mean is not None else None,
        'b_roi': round(b_mean, 4) if b_mean is not None else None,
        'a_roi_ci': [round(a_lo, 4), round(a_hi, 4)] if a_lo is not None else None,
        'b_roi_ci': [round(b_lo, 4), round(b_hi, 4)] if b_lo is not None else None,
        'delta_roi': round(delta, 4) if delta is not None else None,
        'roi_ci': [round(lo, 4), round(hi, 4)] if lo is not None else None,
        'n_days': len(delta_days),
    }


def _roi_verdict(stat, min_n, label):
    if stat['n'] < min_n:
        return f'样本不足 n={stat["n"]}<{min_n}: 只记录, 不改生产'
    ci = stat.get('roi_ci')
    if ci is None:
        return '回报差无方差或无法估计: 不据此切换'
    if ci[0] > 0 and stat['delta_roi'] >= 0.03:
        return f'{label} ROI 增益显著且≥3pp: 仍需独立前向复核后人工批准'
    if ci[1] < 0:
        return f'{label} ROI 显著劣于现行口径: 维持现状'
    return 'ROI 差异未形成显著增益: 维持现状'


def _stored_primary_summary(rows):
    valid = []
    for r in rows:
        hit = recompute_primary_hit(r)
        if _payoff(r.get('pb_odds'), hit) is None:
            continue
        valid.append({
            'date': r.get('match_date') or r.get('date'),
            'odds': r.get('pb_odds'), 'hit': hit,
            'pb_hit': r.get('pb_hit'), 'primary_market': r.get('primary_market'),
        })
    saved_pb = [dict(r, hit=r.get('pb_hit')) for r in valid]
    out = _flat_return_summary(valid)
    saved_pb_summary = _flat_return_summary(saved_pb)
    out['saved_pb_n'] = saved_pb_summary['n']
    out['saved_pb_roi'] = saved_pb_summary['roi']
    out['saved_pb_hit_mismatches'] = sum(
        r.get('pb_hit') is not None and bool(r['hit']) != bool(r['pb_hit'])
        for r in valid)
    out['by_market'] = {
        market: _flat_return_summary([r for r in valid if r.get('primary_market') == market])
        for market in ('HAD', 'HHAD')
    }
    out['note'] = 'verify_history 已保存主推及实际选项赔率; 非当前方案 B 候选重放'
    return out


def _max_prob(p):
    vals = re.findall(r'(\d+(?:\.\d+)?)\s*%', p or '')
    return max(float(v) for v in vals) if len(vals) == 3 else None


def _dir_of(market, option):
    opt = (option or '').replace('双选', '')
    if market == 'HHAD':
        opt = opt[4:] if opt.startswith('HHAD') else opt
        return opt.replace('受让', '让')
    opt = opt[3:] if opt.startswith('HAD') else opt
    return opt


def _hit(market, option, row):
    d = _dir_of(market, option)
    actual = row.get('actual_had') if market == 'HAD' else row.get('actual_hhad')
    return cmp_dir(d, actual)


def _meets_min_stars(conf):
    score = stars_to_score(conf)
    return score is not None and score >= MIN_STAR


def _alt_pick(r, field):
    """同门槛下按 conf_hit_rate / prob 在 HAD、HHAD 之间取高者"""
    had, hhad = r.get('HAD') or {}, r.get('HHAD') or {}
    picks = []
    if had.get('had_open') is not False and _f(had.get('odds')) and \
            _meets_min_stars(had.get('conf')) and had.get('dir'):
        v = (had.get('conf_hit_rate') if field == 'conf_hit_rate'
             else _max_prob(had.get('p')))
        if v is not None:
            picks.append(('HAD', f"HAD{had['dir']}", float(v)))
    if _f(hhad.get('odds')) and _meets_min_stars(hhad.get('conf')) \
            and hhad.get('dir'):
        v = (hhad.get('conf_hit_rate') if field == 'conf_hit_rate'
             else _max_prob(hhad.get('p')))
        if v is not None:
            picks.append(('HHAD', f"HHAD{hhad['dir']}", float(v)))
    if not picks:
        return None
    return max(picks, key=lambda x: x[2])


def _pred_index():
    idx = {}
    for f in glob.glob(os.path.join(PRED_DIR, 'pred_*.json')):
        try:
            with open(f, encoding='utf-8') as fh:
                d = json.load(fh)
        except (OSError, ValueError):
            continue
        saved = d.get('saved_at') or ''
        results, meta = d.get('results') or {}, d.get('meta') or {}
        for key, r in results.items():
            m = meta.get(key) or {}
            date = m.get('match_date')
            if not date or not isinstance(r, dict):
                continue
            cur = idx.get((date, key))
            if cur is None or saved >= cur[0]:
                idx[(date, key)] = (saved, r, m)
    return idx


def _mcnemar_exact(b, c):
    n = b + c
    if n == 0:
        return None
    k = min(b, c)
    tail = sum(math.comb(n, i) for i in range(k + 1)) / (2 ** n)
    return min(1.0, 2 * tail)


def _summary(pairs):
    n = len(pairs)
    a = sum(1 for _, x, _ in pairs if x)
    b = sum(1 for _, _, y in pairs if y)
    a_only = sum(1 for _, x, y in pairs if x and not y)
    b_only = sum(1 for _, x, y in pairs if y and not x)
    lo, hi = _wilson_ci(a, n) if n else (None, None)
    lb, hb = _wilson_ci(b, n) if n else (None, None)
    return {
        'n': n, 'a_hits': a, 'b_hits': b,
        'a_ci': [round(lo, 4), round(hi, 4)] if n else None,
        'b_ci': [round(lb, 4), round(hb, 4)] if n else None,
        'a_only': a_only, 'b_only': b_only,
        'mcnemar_p': (round(_mcnemar_exact(a_only, b_only), 4)
                      if (a_only + b_only) else None),
    }


def _verdict(stat, min_n, label):
    if stat['n'] < min_n:
        return f'样本不足 n={stat["n"]}<{min_n}: 只记录, 不上线'
    if not stat['a_only'] and not stat['b_only']:
        return '逐场完全一致: 无需切换'
    p = stat['mcnemar_p']
    if p is not None and p < 0.05:
        better = label if stat['b_hits'] > stat['a_hits'] else '现行星级'
        return f'discordant 显著 (p={p}): 数据倾向 {better}, 仍需人工复核'
    return f'discordant 不显著 (p={p}): 维持现行星级'


def collect(rows, idx, ranked=None, picks=None, alt_ranked=None):
    """返回 A(星级)/B(命中率)/C(概率) 的逐场 (label, hit) 或 None"""
    out = {'A': {}, 'B': {}, 'C': {}}
    for row in rows:
        key = (row['match_date'], row['match_key'])
        item = idx.get(key)
        if not item:
            continue
        _, r, m = item
        label = f"{row['match_date']} {row['match_key']}"
        cands = build_candidates({row['match_key']: r}, {row['match_key']: m})
        if cands:
            c = cands[0]
            hit = _hit(c['market'], c['option'], row)
            out['A'][label] = hit
            if picks is not None:
                picks['A'][label] = dict(c, date=row['match_date'], hit=hit)
            if ranked is not None and hit is not None:
                ranked.append({'date': row['match_date'], 'candidate': c, 'hit': hit})
        for slot, field in (('B', 'conf_hit_rate'), ('C', 'prob')):
            alt = _alt_pick(r, field)
            if alt:
                market, option, score = alt
                hit = _hit(market, option, row)
                out[slot][label] = hit
                if picks is not None:
                    picks[slot][label] = {
                        'date': row['match_date'], 'market': market, 'option': option,
                        'odds': _f((r.get(market) or {}).get('odds')),
                        'score': score, 'hit': hit,
                    }
                if alt_ranked is not None and hit is not None:
                    alt_ranked[slot].append({
                        'date': row['match_date'], 'hit': hit,
                        'candidate': {field: score, 'option': option,
                                      'odds': _f((r.get(market) or {}).get('odds'))},
                    })
    return out


def _daily_rank_comparison(records, top_k, field, alt_records=None):
    star_by_date = {}
    for rec in records:
        star_by_date.setdefault(rec['date'], []).append(rec)
    if alt_records is None:
        alt_by_date = star_by_date
    else:
        alt_by_date = {}
        for rec in alt_records:
            alt_by_date.setdefault(rec['date'], []).append(rec)
    deltas, star_hits, alt_day_hits = [], [], []
    star_return_days, alt_return_days, delta_return_days = [], [], []
    alt_hits = n_days = 0
    for date in sorted(set(star_by_date) & set(alt_by_date)):
        star_ranked = sorted(
            (r for r in star_by_date[date] if r['candidate'].get('star_score') is not None),
            key=lambda r: (r['candidate']['star_score'], r['candidate'].get('option') or ''),
            reverse=True)
        alt_ranked = sorted(
            (r for r in alt_by_date[date] if r['candidate'].get(field) is not None),
            key=lambda r: (r['candidate'][field], r['candidate'].get('option') or ''),
            reverse=True)
        if len(star_ranked) < top_k or len(alt_ranked) < top_k:
            continue
        star_top = star_ranked[:top_k]
        alt_top = alt_ranked[:top_k]
        a = sum(r['hit'] for r in star_top)
        b = sum(r['hit'] for r in alt_top)
        star_hits.append(a)
        alt_day_hits.append(b)
        alt_hits += b
        deltas.append((b - a) / top_k)
        star_returns = [_payoff(r['candidate'].get('odds'), r['hit']) for r in star_top]
        alt_returns = [_payoff(r['candidate'].get('odds'), r['hit']) for r in alt_top]
        if all(value is not None for value in star_returns + alt_returns):
            star_return_days.append(star_returns)
            alt_return_days.append(alt_returns)
            delta_return_days.append([y - x for x, y in zip(star_returns, alt_returns)])
        n_days += 1
    mean, lo, hi = paired_bootstrap(deltas) if deltas else (None, None, None)
    star_mean, _, _ = _cluster_mean_ci(star_return_days)
    alt_mean, _, _ = _cluster_mean_ci(alt_return_days)
    roi_delta, roi_lo, roi_hi = _cluster_mean_ci(delta_return_days)
    a_total = sum(star_hits)
    if top_k == 1 and deltas:
        a_only = sum(1 for a, b in zip(star_hits, alt_day_hits) if a and not b)
        b_only = sum(1 for a, b in zip(star_hits, alt_day_hits) if b and not a)
        p_value = _mcnemar_exact(a_only, b_only)
    else:
        p_value = None
    n_picks = n_days * top_k
    return {
        'n_days': n_days, 'n_picks': n_picks,
        'star_hits': a_total, 'alt_hits': alt_hits,
        'star_rate': round(a_total / n_picks, 4) if n_picks else None,
        'alt_rate': round(alt_hits / n_picks, 4) if n_picks else None,
        'alt_minus_star': round(mean, 4) if mean is not None else None,
        'ci_low': round(lo, 4) if lo is not None else None,
        'ci_high': round(hi, 4) if hi is not None else None,
        'mcnemar_p': round(p_value, 4) if p_value is not None else None,
        'n_roi_days': len(delta_return_days),
        'star_roi': round(star_mean, 4) if star_mean is not None else None,
        'alt_roi': round(alt_mean, 4) if alt_mean is not None else None,
        'roi_delta': round(roi_delta, 4) if roi_delta is not None else None,
        'roi_ci_low': round(roi_lo, 4) if roi_lo is not None else None,
        'roi_ci_high': round(roi_hi, 4) if roi_hi is not None else None,
    }


def _rank_verdict(stats, min_n, label):
    if not stats or stats[0]['n_days'] < min_n:
        n = stats[0]['n_days'] if stats else 0
        return f'样本不足 n_days={n}<{min_n}: 只记录, 不改生产排序'
    stable = all(s['ci_low'] is not None and s['ci_low'] > 0
                 and s['alt_minus_star'] >= 0.03 for s in stats)
    if stable:
        return f'{label}在 top1/top2/top3 均稳定改善: 仍需独立前向复核后人工批准'
    worse = all(s['ci_high'] is not None and s['ci_high'] < 0 for s in stats)
    if worse:
        return f'{label}在 top1/top2/top3 均显著劣于现行星级: 维持现行排序'
    return '未形成 top1/top2/top3 一致显著增益: 维持现行星级排序'


def _rank_roi_verdict(stats, min_n, label):
    if not stats or stats[0]['n_roi_days'] < min_n:
        n = stats[0]['n_roi_days'] if stats else 0
        return f'ROI 样本不足 n_days={n}<{min_n}: 只记录, 不改生产排序'
    stable = all(s['roi_ci_low'] is not None and s['roi_ci_low'] > 0
                 and s['roi_delta'] >= 0.03 for s in stats)
    if stable:
        return f'{label}在 top1/top2/top3 均稳定改善 ROI: 仍需独立前向复核后人工批准'
    worse = all(s['roi_ci_high'] is not None and s['roi_ci_high'] < 0 for s in stats)
    if worse:
        return f'{label}在 top1/top2/top3 均显著劣于现行 ROI: 维持现行排序'
    return '未形成 top1/top2/top3 一致显著 ROI 增益: 维持现行星级排序'


def _fmt_pct(value):
    return 'NA' if value is None else f'{value * 100:+.1f}%'


def _fmt_roi(stat):
    if not stat.get('n'):
        return 'n=0'
    ci = stat.get('roi_ci')
    ci_text = 'CI不可估计' if ci is None else f"CI[{_fmt_pct(ci[0])},{_fmt_pct(ci[1])}]"
    label = 'ROI' if 'roi' in stat else 'ΔROI'
    value = stat.get('roi') if 'roi' in stat else stat.get('delta_roi')
    return f"n={stat['n']} {label}={_fmt_pct(value)} {ci_text}"


def main(argv=None):
    ap = argparse.ArgumentParser(description='选场评分口径影子 A/B (只读)')
    ap.add_argument('--min-n', type=int, default=50)
    ap.add_argument('--json', action='store_true')
    args = ap.parse_args(argv)

    if not os.path.isfile(REG_DB):
        print(f'库不存在: {REG_DB}', file=sys.stderr)
        return 1
    uri = Path(REG_DB).resolve().as_uri() + '?mode=ro'
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        latest_history = latest_verified_history_filter()
        rows = [dict(r) for r in conn.execute(
            'SELECT match_date, match_key, actual_had, actual_hhad, '
            'primary_market, primary_bet, pb_option, pb_odds, primary_hit, pb_hit '
            'FROM verify_history WHERE (actual_had IS NOT NULL '
            'OR actual_hhad IS NOT NULL) AND ' + latest_history)]
    finally:
        conn.close()

    ranked = []
    picks = {'A': {}, 'B': {}, 'C': {}}
    alt_ranked = {'B': [], 'C': []}
    got = collect(rows, _pred_index(), ranked, picks, alt_ranked)
    result = {
        'matches': len(rows),
        'stored_primary': _stored_primary_summary(rows),
        'ranking_note': 'A/B/C 各自完整候选池按比赛日聚合的探索性 top-k 对比; '
                        '未预注册, 不直接改变生产排序',
        'roi_note': '平注 1 单位、净回报 odds-1/-1; CI 按比赛日聚类 bootstrap; '
                    '候选重放为落盘 JSON 的 HAD post_swot/HHAD pre_swot 混读口径',
    }
    for slot, field in (('B', 'conf_hit_rate'), ('C', 'prob')):
        common = sorted(set(got['A']) & set(got[slot]))
        pairs = [(l, got['A'][l], got[slot][l]) for l in common
                 if got['A'][l] is not None and got[slot][l] is not None]
        stat = _summary(pairs)
        name = {'B': '历史命中率', 'C': '概率'}[slot]
        stat['name'] = name
        stat['verdict'] = _verdict(stat, args.min_n, name)
        roi_pairs = [(picks['A'][label], picks[slot][label]) for label in common]
        stat['roi'] = _paired_return_summary(roi_pairs)
        stat['roi_verdict'] = _roi_verdict(stat['roi'], args.min_n, name)
        result[slot] = stat
    result['rankings'] = {}
    for slot, field, name in (('B', 'conf_hit_rate', '历史命中率'),
                              ('C', 'prob', '概率')):
        stats = {f'top{k}': _daily_rank_comparison(ranked, k, field, alt_ranked[slot])
                 for k in (1, 2, 3)}
        result['rankings'][name] = {
            **stats, 'verdict': _rank_verdict(list(stats.values()), args.min_n, name),
            'roi_verdict': _rank_roi_verdict(list(stats.values()), args.min_n, name)}

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    print(f'== 选场口径影子 A/B (已结算 n={len(rows)}) ==')
    stored = result['stored_primary']
    stored_rate = (f"{stored['hit_rate'] * 100:.1f}%"
                   if stored['hit_rate'] is not None else 'N/A')
    print(f"  已保存主推: {stored['hits']}/{stored['n']}={stored_rate}"
          f" | {_fmt_roi(stored)} | 比赛日={stored['n_days']}"
          f" | pb_hit 口径差异={stored['saved_pb_hit_mismatches']}/{stored['saved_pb_n']}")
    for market, item in stored['by_market'].items():
        print(f"    {market}: {item['hits']}/{item['n']} | {_fmt_roi(item)}")
    print(f"  A 星级给出候选: {len(got['A'])} 场")
    for slot in ('B', 'C'):
        s = result[slot]
        print(f"  A vs {s['name']}: n={s['n']} | A {s['a_hits']}"
              f" | {s['name']} {s['b_hits']}"
              f" | only A{s['a_only']}/{s['name']}{s['b_only']}"
              f" | p={s['mcnemar_p']} | {s['verdict']}")
        roi = s['roi']
        print(f"    ROI: A {_fmt_pct(roi['a_roi'])} | {s['name']} {_fmt_pct(roi['b_roi'])}"
              f" | Δ {_fmt_pct(roi['delta_roi'])} {_fmt_roi(roi)} | {s['roi_verdict']}")
    for name, item in result['rankings'].items():
        print(f'  日度排序 vs {name}: {item["verdict"]}')
        print(f'    ROI: {item["roi_verdict"]}')
        for k in (1, 2, 3):
            s = item[f'top{k}']
            print(f"    top{k}: 天数={s['n_days']} | 星级 {s['star_hits']}/{s['n_picks']}"
                  f" | {name} {s['alt_hits']}/{s['n_picks']}"
                  f" | Δ={s['alt_minus_star']} CI[{s['ci_low']},{s['ci_high']}]"
                  f" | p={s['mcnemar_p']}"
                  f" | ROI Δ={_fmt_pct(s['roi_delta'])}"
                  f" CI[{_fmt_pct(s['roi_ci_low'])},{_fmt_pct(s['roi_ci_high'])}]")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

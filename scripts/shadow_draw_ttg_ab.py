#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""平局校准 / TTG 前向影子 A/B (只读, 不改生产)

数据来源:
  predictions/pred_snapshots.db  star_snapshots.star_inputs
    - had_draw_calib_in / had_draw_calib_out   (融合后平局校准前/后)
    - had_lambda_pre_ttg / had_lambda_post_ttg / had_lambda_after_bias
    - market_goal_line
  predictions/historical_odds.db historical_matches
    - result / home_score / away_score (仅已结算场次)

口径:
  HAD  A = 平局校准关 (draw_calib_in), B = 平局校准开 (draw_calib_out)
       比较 NLL / Brier / RPS / 命中 / P平, 配对 bootstrap dNLL。
  HAD锚 A = 锚前 (model_pre_anchor), B = 锚后 (had_probs)
       锚只做市场概率混合, 此处量化其对 P平 与整体 NLL 的净影响, 并统计
       λ模型 的贴底/贴顶占比 (锚回撤过多时 λ 会停在边界)。
  TTG  A = TTG前, B = TTG后, C = 在线偏差后
       用 Poisson(λ总) 作为总进球分布代理 (生产为 NegBin/Skellam, 此处只做
       同口径相对比较), 对实际总进球算 NLL 与 |λ总-实际|, 配对 bootstrap。
       按 market_goal_line 是否有值分层, 避免把"补 O/U 缺失"误判为 TTG 收益。

判定:
  n < --min-n 或配对 CI 跨 0 时不给切换建议。字段为 None 的旧快照自动跳过。

用法:
  python scripts/shadow_draw_ttg_ab.py
  python scripts/shadow_draw_ttg_ab.py --json
  python scripts/shadow_draw_ttg_ab.py --min-n 200
"""
import argparse
import json
import math
import os
import random
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from engine.rule_gates import FORWARD_MIN_N  # noqa: E402
from storage.sqlite import connect_uri

SNAP_DB = os.path.join(ROOT, 'predictions', 'pred_snapshots.db')
HIST_DB = os.path.join(ROOT, 'predictions', 'historical_odds.db')

_OUT = {'H': 0, 'D': 1, 'A': 2}
TG_KMAX = 12
BOOT_REPS = 1000


def _connect(path, required):
    if not os.path.isfile(path):
        return None, f'库不存在: {path}'
    conn = connect_uri(f'file:{path}?mode=ro')
    conn.row_factory = sqlite3.Row
    tables = {r['name'] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    missing = [t for t in required if t not in tables]
    if missing:
        conn.close()
        return None, f'缺少表 {missing}: {path}'
    return conn, None


def _load_results():
    conn, err = _connect(HIST_DB, ['historical_matches'])
    if err:
        return None, err
    try:
        rows = conn.execute(
            'SELECT match_date, home_team, away_team, result, home_score, away_score '
            "FROM historical_matches WHERE result IN ('H','D','A') "
            'AND home_score IS NOT NULL AND away_score IS NOT NULL').fetchall()
    finally:
        conn.close()
    out = {}
    for r in rows:
        key = (r['match_date'], (r['home_team'] or '').strip(), (r['away_team'] or '').strip())
        out[key] = {'idx': _OUT[r['result']],
                    'total': int(r['home_score']) + int(r['away_score'])}
    return out, None


def _load_had_snapshots():
    conn, err = _connect(SNAP_DB, ['star_snapshots'])
    if err:
        return None, err
    try:
        rows = conn.execute(
            "SELECT id, match_date, match_key, home, away, star_inputs "
            "FROM star_snapshots WHERE market='HAD' AND star_inputs IS NOT NULL "
            'ORDER BY id').fetchall()
    finally:
        conn.close()
    latest = {}
    for r in rows:
        latest[(r['match_date'], r['match_key'])] = r
    return list(latest.values()), None


def _vec(v):
    if not isinstance(v, (list, tuple)) or len(v) != 3:
        return None
    try:
        out = [float(x) for x in v]
    except (TypeError, ValueError):
        return None
    if any(x < 0 for x in out) or sum(out) <= 0:
        return None
    return out


def _nll(p, idx):
    return -math.log(max(p[idx], 1e-12))


def _brier(p, idx):
    return sum((x - (1.0 if i == idx else 0.0)) ** 2 for i, x in enumerate(p))


def _rps(p, idx):
    cp = co = s = 0.0
    for k in range(2):
        cp += p[k]
        co += 1.0 if idx <= k else 0.0
        s += (cp - co) ** 2
    return s / 2.0


def _poisson_pmf(lam):
    ps = [math.exp(-lam) * lam ** k / math.factorial(k) for k in range(TG_KMAX)]
    ps.append(max(0.0, 1.0 - sum(ps)))
    return ps


def _tg_nll(lam_total, goals):
    k = min(goals, TG_KMAX)
    return -math.log(max(_poisson_pmf(lam_total)[k], 1e-12))


def _bootstrap_ci(diffs, reps=BOOT_REPS, seed=42):
    n = len(diffs)
    if n == 0:
        return None, None, None
    mean = sum(diffs) / n
    # 所有配对差完全一致时没有抽样方差, 百分位 bootstrap 会给出退化 CI,
    # 不能据此宣称显著; 返回 None 交给 _verdict 标记"无法估计"。
    if max(diffs) - min(diffs) < 1e-12:
        return mean, None, None
    rng = random.Random(seed)
    means = []
    for _ in range(reps):
        s = 0.0
        for _ in range(n):
            s += diffs[rng.randrange(n)]
        means.append(s / n)
    means.sort()
    lo = means[int(0.025 * reps)]
    hi = means[min(reps - 1, int(0.975 * reps))]
    return mean, lo, hi


def _verdict(n, mean, lo, hi, min_n, a_name, b_name, metric):
    if n == 0:
        return '无可用样本 (等待新字段积累)'
    if n < max(2, min_n):
        return f'样本不足 n={n}<{max(2, min_n)}: 只记录, 不给切换建议'
    if lo is None or hi is None:
        return '配对差无方差, 无法估计 CI: 只记录, 不给切换建议'
    if lo < 0 < hi:
        return f'{metric} 无显著差异 (Δ={mean:+.4f})'
    better = b_name if mean < 0 else a_name
    return f'{metric} 倾向 {better} (Δ={mean:+.4f}, CI[{lo:+.4f},{hi:+.4f}]), 仍需人工复核'


def _wdl_stats(pairs):
    """pairs: [{'a': vec, 'b': vec, 'idx': out}] -> 三向概率配对指标"""
    n = len(pairs)
    dnll = [_nll(p['b'], p['idx']) - _nll(p['a'], p['idx']) for p in pairs]
    drps = [_rps(p['b'], p['idx']) - _rps(p['a'], p['idx']) for p in pairs]
    m_nll, lo_nll, hi_nll = _bootstrap_ci(dnll)
    m_rps, lo_rps, hi_rps = _bootstrap_ci(drps)
    return {
        'n': n,
        'nll_a': sum(_nll(p['a'], p['idx']) for p in pairs) / n,
        'nll_b': sum(_nll(p['b'], p['idx']) for p in pairs) / n,
        'brier_a': sum(_brier(p['a'], p['idx']) for p in pairs) / n,
        'brier_b': sum(_brier(p['b'], p['idx']) for p in pairs) / n,
        'rps_a': sum(_rps(p['a'], p['idx']) for p in pairs) / n,
        'rps_b': sum(_rps(p['b'], p['idx']) for p in pairs) / n,
        'hit_a': sum(1 for p in pairs if p['a'].index(max(p['a'])) == p['idx']) / n,
        'hit_b': sum(1 for p in pairs if p['b'].index(max(p['b'])) == p['idx']) / n,
        'pd_a': sum(p['a'][1] for p in pairs) / n,
        'pd_b': sum(p['b'][1] for p in pairs) / n,
        'act_d': sum(1 for p in pairs if p['idx'] == 1) / n,
        'dnll': m_nll, 'dnll_ci': [lo_nll, hi_nll],
        'drps': m_rps, 'drps_ci': [lo_rps, hi_rps],
    }


def _load_pairs(snapshots, results, key_a, key_b, with_market=False):
    pairs, skipped = [], 0
    for r in snapshots:
        try:
            d = json.loads(r['star_inputs'])
        except (TypeError, ValueError):
            skipped += 1
            continue
        a = _vec(d.get(key_a))
        b = _vec(d.get(key_b))
        res = results.get((r['match_date'], (r['home'] or '').strip(),
                           (r['away'] or '').strip()))
        if not a or not b or not res:
            skipped += 1
            continue
        item = {'a': a, 'b': b, 'idx': res['idx']}
        if with_market:
            item['mkt'] = _vec(d.get('had_market_probs'))
            lam = d.get('had_lambda_model')
            item['lam'] = float(lam) if isinstance(lam, (int, float)) else None
        pairs.append(item)
    return pairs, skipped


def had_ab(snapshots, results, min_n):
    pairs, skipped = _load_pairs(
        snapshots, results, 'had_draw_calib_in', 'had_draw_calib_out', with_market=True)
    if not pairs:
        return {'n': 0, 'skipped': skipped, 'verdict': _verdict(
            0, None, None, None, min_n, '校准关', '校准开', 'dNLL'), 'bands': {}}
    out = _wdl_stats(pairs)
    out.update({
        'skipped': skipped,
        'verdict': _verdict(out['n'], out['dnll'], out['dnll_ci'][0],
                            out['dnll_ci'][1], min_n, '校准关', '校准开', 'dNLL'),
        'bands': {},
    })
    bands = [(0.0, 0.25, '<.25'), (0.25, 0.40, '.25-.40'),
             (0.40, 0.55, '.40-.55'), (0.55, 1.01, '>=.55')]
    for lo, hi, label in bands:
        bd = [p for p in pairs if p['mkt'] and lo <= p['mkt'][0] < hi]
        if not bd:
            continue
        out['bands'][label] = {
            'n': len(bd),
            'pd_a': sum(p['a'][1] for p in bd) / len(bd),
            'pd_b': sum(p['b'][1] for p in bd) / len(bd),
            'act_d': sum(1 for p in bd if p['idx'] == 1) / len(bd),
        }
    return out


def anchor_ab(snapshots, results, min_n):
    """A=锚前(had_model_pre_anchor) B=锚后(had_probs); 规则只改方向不改概率。"""
    pairs, skipped = _load_pairs(
        snapshots, results, 'had_model_pre_anchor', 'had_probs', with_market=True)
    if not pairs:
        return {'n': 0, 'skipped': skipped, 'verdict': _verdict(
            0, None, None, None, min_n, '无锚', '有锚', 'dNLL')}
    out = _wdl_stats(pairs)
    lam = [p['lam'] for p in pairs if p['lam'] is not None]
    mkt = [p['mkt'] for p in pairs if p['mkt']]
    out.update({
        'skipped': skipped,
        'lambda_mean': (sum(lam) / len(lam)) if lam else None,
        'lambda_floor_share': (sum(1 for x in lam if x <= 0.26) / len(lam)) if lam else None,
        'lambda_cap_share': (sum(1 for x in lam if x >= 0.64) / len(lam)) if lam else None,
        'pd_market': (sum(v[1] for v in mkt) / len(mkt)) if mkt else None,
        'verdict': _verdict(out['n'], out['dnll'], out['dnll_ci'][0],
                            out['dnll_ci'][1], min_n, '无锚', '有锚', 'dNLL'),
    })
    return out


def _ttg_rows(snapshots, results, line_filter):
    rows = []
    for r in snapshots:
        try:
            d = json.loads(r['star_inputs'])
        except (TypeError, ValueError):
            continue
        a = d.get('had_lambda_pre_ttg')
        b = d.get('had_lambda_post_ttg')
        c = d.get('had_lambda_after_bias')
        res = results.get((r['match_date'], (r['home'] or '').strip(),
                           (r['away'] or '').strip()))
        if not _vec2(a) or not _vec2(b) or not res:
            continue
        gl = d.get('market_goal_line')
        has_line = gl is not None
        if line_filter is not None and has_line != line_filter:
            continue
        rows.append({'a': float(a[0]) + float(a[1]),
                     'b': float(b[0]) + float(b[1]),
                     'c': (float(c[0]) + float(c[1])) if _vec2(c) else None,
                     'goals': res['total']})
    return rows


def _vec2(v):
    if not isinstance(v, (list, tuple)) or len(v) != 2:
        return None
    try:
        [float(x) for x in v]
    except (TypeError, ValueError):
        return None
    return v


def ttg_ab(snapshots, results, min_n, label, line_filter):
    rows = _ttg_rows(snapshots, results, line_filter)
    n = len(rows)
    if n == 0:
        return {'label': label, 'n': 0,
                'verdict': _verdict(0, None, None, None, min_n, 'TTG前', 'TTG后', 'dNLL')}
    dnll = [_tg_nll(r['b'], r['goals']) - _tg_nll(r['a'], r['goals']) for r in rows]
    m, lo, hi = _bootstrap_ci(dnll)
    out = {
        'label': label, 'n': n,
        'lam_a': sum(r['a'] for r in rows) / n,
        'lam_b': sum(r['b'] for r in rows) / n,
        'lam_c': (sum(r['c'] for r in rows if r['c'] is not None)
                  / max(1, sum(1 for r in rows if r['c'] is not None))),
        'nll_a': sum(_tg_nll(r['a'], r['goals']) for r in rows) / n,
        'nll_b': sum(_tg_nll(r['b'], r['goals']) for r in rows) / n,
        'mae_a': sum(abs(r['a'] - r['goals']) for r in rows) / n,
        'mae_b': sum(abs(r['b'] - r['goals']) for r in rows) / n,
        'goals_mean': sum(r['goals'] for r in rows) / n,
        'dnll': m, 'dnll_ci': [lo, hi],
        'verdict': _verdict(n, m, lo, hi, min_n, 'TTG前', 'TTG后', 'dNLL'),
    }
    c_rows = [r for r in rows if r['c'] is not None]
    if c_rows:
        dnll_c = [_tg_nll(r['c'], r['goals']) - _tg_nll(r['b'], r['goals'])
                  for r in c_rows]
        mc, loc, hic = _bootstrap_ci(dnll_c)
        out['dnll_c_vs_b'] = mc
        out['dnll_c_vs_b_ci'] = [loc, hic]
    return out


def _pct(x):
    return 'n/a' if x is None else f'{x * 100:.1f}%'


def _num(x, digits=3):
    return 'n/a' if x is None else f'{x:.{digits}f}'


def main():
    ap = argparse.ArgumentParser(description='平局校准 / TTG 前向影子 A/B (只读)')
    ap.add_argument('--min-n', type=int, default=FORWARD_MIN_N,
                    help=f'给出切换建议所需的最小样本 (默认 {FORWARD_MIN_N})')
    ap.add_argument('--json', action='store_true')
    args = ap.parse_args()

    results, err = _load_results()
    if err:
        print(f'[错误] {err}')
        return 1
    snapshots, err = _load_had_snapshots()
    if err:
        print(f'[错误] {err}')
        return 1

    had = had_ab(snapshots, results, args.min_n)
    anchor = anchor_ab(snapshots, results, args.min_n)
    all_ttg = ttg_ab(snapshots, results, args.min_n, '全部', None)
    line_ttg = ttg_ab(snapshots, results, args.min_n, '有O/U线', True)
    noline_ttg = ttg_ab(snapshots, results, args.min_n, '无O/U线/缺失', False)
    report = {'had_draw_calib': had, 'had_market_anchor': anchor,
              'ttg_all': all_ttg, 'ttg_with_line': line_ttg,
              'ttg_without_line': noline_ttg}

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=1, default=str))
        return 0

    print('=== 平局校准 / TTG 前向影子 A/B (只读, 不改变生产) ===')
    print(f"\n[HAD 平局校准] A=关(draw_calib_in) B=开(draw_calib_out) n={had['n']}")
    if had['n']:
        print(f"  NLL  A {had['nll_a']:.4f}  B {had['nll_b']:.4f}  "
              f"ΔB-A {had['dnll']:+.4f} CI[{had['dnll_ci'][0]:+.4f},{had['dnll_ci'][1]:+.4f}]")
        print(f"  Brier A {had['brier_a']:.4f} B {had['brier_b']:.4f} | "
              f"RPS A {had['rps_a']:.4f} B {had['rps_b']:.4f} "
              f"Δ {had['drps']:+.4f} CI[{had['drps_ci'][0]:+.4f},{had['drps_ci'][1]:+.4f}]")
        print(f"  命中 A {_pct(had['hit_a'])} B {_pct(had['hit_b'])} | "
              f"P平 A {_pct(had['pd_a'])} B {_pct(had['pd_b'])} 实际 {_pct(had['act_d'])}")
        for k, v in had['bands'].items():
            print(f"  市场p_h {k}: n={v['n']} P平 {_pct(v['pd_a'])}→{_pct(v['pd_b'])} "
                  f"实际 {_pct(v['act_d'])}")
    print('  ' + had['verdict'])
    if had.get('skipped'):
        print(f"  跳过(字段缺失/未结算): {had['skipped']}")

    print(f"\n[市场锚] A=锚前(had_model_pre_anchor) B=锚后(had_probs) n={anchor['n']}")
    if anchor['n']:
        print(f"  NLL  A {anchor['nll_a']:.4f}  B {anchor['nll_b']:.4f}  "
              f"ΔB-A {anchor['dnll']:+.4f} "
              f"CI[{anchor['dnll_ci'][0]:+.4f},{anchor['dnll_ci'][1]:+.4f}]")
        print(f"  Brier A {anchor['brier_a']:.4f} B {anchor['brier_b']:.4f} | "
              f"RPS A {anchor['rps_a']:.4f} B {anchor['rps_b']:.4f} "
              f"Δ {anchor['drps']:+.4f} "
              f"CI[{anchor['drps_ci'][0]:+.4f},{anchor['drps_ci'][1]:+.4f}]")
        print(f"  命中 A {_pct(anchor['hit_a'])} B {_pct(anchor['hit_b'])} | "
              f"P平 A {_pct(anchor['pd_a'])} B {_pct(anchor['pd_b'])} "
              f"市场 {_pct(anchor['pd_market'])} 实际 {_pct(anchor['act_d'])}")
        print(f"  λ模型 均值 {_num(anchor['lambda_mean'])} "
              f"贴底(<0.26) {_pct(anchor['lambda_floor_share'])} "
              f"贴顶(>=0.64) {_pct(anchor['lambda_cap_share'])}")
    print('  ' + anchor['verdict'])
    if anchor.get('skipped'):
        print(f"  跳过(字段缺失/未结算): {anchor['skipped']}")

    print('\n[TTG 总进球修正] A=前 B=后 C=在线偏差后 (Poisson总进球代理)')
    for blk in (all_ttg, line_ttg, noline_ttg):
        print(f"  {blk['label']}: n={blk['n']}")
        if blk['n']:
            print(f"    λ总 A {blk['lam_a']:.3f} B {blk['lam_b']:.3f} C {blk['lam_c']:.3f} "
                  f"| 实际均 {blk['goals_mean']:.3f}")
            print(f"    NLL A {blk['nll_a']:.4f} B {blk['nll_b']:.4f} "
                  f"ΔB-A {blk['dnll']:+.4f} CI[{blk['dnll_ci'][0]:+.4f},{blk['dnll_ci'][1]:+.4f}] "
                  f"| MAE A {blk['mae_a']:.3f} B {blk['mae_b']:.3f}")
        print('    ' + blk['verdict'])
    return 0


if __name__ == '__main__':
    sys.exit(main())

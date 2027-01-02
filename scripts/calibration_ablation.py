#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""HAD 级联校准离线消融 (只读, 不自动改生产)

数据: predictions/regression.db verify_history 已结算行 +
      pred_file 指向的 predictions/pred_*.json 内 prob_state.had 阶段快照。
口径:
  gain = loss(前) - loss(后); 正=该环节降低损失, 负=该环节有害。
  指标 Brier / RPS / LogLoss 用配对 bootstrap 95%CI, 命中率用百分点差 (pp)。
  时间一致性: 按比赛日排序拆前半/后半, 检查 Brier gain 符号是否一致。
判定:
  n<MIN_N 或 CI 跨 0 → 只记录, 不改生产; 仅 CI 排除 0 的方向才给出支持结论。

用法:
  python scripts/calibration_ablation.py
  python scripts/calibration_ablation.py --json
  python scripts/calibration_ablation.py --emit predictions/calibration_ablation.json
"""
import argparse
import json
import math
import os
import sys
from datetime import datetime
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from engine.stats import ensemble_fuse  # noqa: E402
from verification.metrics import paired_bootstrap, per_sample_losses  # noqa: E402
from storage.sqlite import connect_uri

PRED_DIR = os.path.join(ROOT, 'predictions')
VERIFY_DB = os.path.join(PRED_DIR, 'regression.db')
MIN_N = 150
CLIP = 1e-4
DIRS = ('胜', '平', '负')

# (key, before_stage, after_stage, 说明)
COMPARISONS = (
    ('mid_cascade', 'raw_fuse', 'draw_calib_in',
     '中段校准链: 2026-12-31 起 odds_calibration 已停用, advanced/odds_change 受 TTL 门禁; 本段当前应≈0(历史期间含三者)'),
    ('post_fusion_draw_calib', 'draw_calib_in', 'draw_calib_out',
     '融合后平局校准 (post_fusion_draw_calibration)'),
    ('home_bias_rule', 'draw_calib_out', 'model_pre_anchor',
     'HAD 主场偏差修正 (Ultra 8.0)'),
    ('full_calibration_chain', 'raw_fuse', 'model_pre_anchor',
     '级联校准链总效应 (市场锚之前)'),
    ('market_anchor', 'model_pre_anchor', 'market_mix',
     '市场锚 λ 混合 (market_first)'),
    ('model_calibration', 'market_mix', 'final',
     '分桶残差校准 (apply_model_calibration)'),
    ('full_end_to_end', 'raw_fuse', 'final',
     '全链总效应 (含市场锚与分桶校准)'),
)


def _vec3(v):
    if not isinstance(v, (list, tuple)) or len(v) != 3:
        return None
    try:
        out = [float(x) for x in v]
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(x) and x >= 0 for x in out):
        return None
    s = sum(out)
    return [x / s for x in out] if s > 0 else None


def _norm(v):
    s = sum(v)
    return [x / s for x in v] if s > 0 else [1 / 3] * 3


def _load_rows():
    if not os.path.isfile(VERIFY_DB):
        raise FileNotFoundError(VERIFY_DB)
    conn = connect_uri(Path(VERIFY_DB).resolve().as_uri() + '?mode=ro')
    try:
        rows = conn.execute(
            'SELECT match_date, match_key, had_result, pred_file '
            'FROM verify_history WHERE had_result IS NOT NULL '
            'ORDER BY match_date, match_key').fetchall()
    finally:
        conn.close()
    cache = {}
    out = []
    for date, key, result, pred_file in rows:
        y = DIRS.index(result) if result in DIRS else None
        if y is None or not pred_file:
            continue
        path = os.path.join(PRED_DIR, pred_file)
        if path not in cache:
            cache[path] = (json.load(open(path, encoding='utf-8'))
                           if os.path.isfile(path) else None)
        doc = cache[path]
        item = ((doc or {}).get('results') or {}).get(key) if isinstance(doc, dict) else None
        had = ((item or {}).get('prob_state') or {}).get('had') or {}
        stages = {}
        src = had.get('sources') or {}
        wraw = had.get('weights_raw')
        w_ok = (isinstance(wraw, (list, tuple)) and len(wraw) == 4
                and all(isinstance(x, (int, float)) and math.isfinite(x) and x > 0
                        for x in wraw))
        if all(_vec3(src.get(k)) for k in ('market', 'power', 'poisson', 'elo')) and w_ok:
            sources = [_vec3(src[k]) for k in ('market', 'power', 'poisson', 'elo')]
            stages['raw_fuse'] = ensemble_fuse(sources, weights=wraw)[0]
        for k in ('draw_calib_in', 'draw_calib_out', 'model_pre_anchor',
                  'market_anchor', 'final'):
            v = _vec3(had.get(k))
            if v:
                stages[k] = v
        anchor = _vec3(had.get('model_pre_anchor'))
        mkt = _vec3(had.get('market_anchor'))
        lam = had.get('anchor_lambda_model')
        if anchor and mkt and isinstance(lam, (int, float)) and math.isfinite(lam):
            lam = max(0.0, min(1.0, float(lam)))
            stages['market_mix'] = _norm([lam * a + (1 - lam) * b
                                          for a, b in zip(anchor, mkt)])
        if stages:
            out.append({'date': date, 'key': key, 'y': y, 'stages': stages})
    return out


def _strata(pairs):
    """按消融前最大概率分低/中/高置信档, 只统计样本>=20的档位 (纯诊断)。"""
    buckets = {'low_lt45': [], 'mid_45_60': [], 'high_ge60': []}
    for date, a, b, y in pairs:
        conf = max(a)
        key = 'low_lt45' if conf < 0.45 else 'mid_45_60' if conf < 0.60 else 'high_ge60'
        dbrier, _, _ = per_sample_losses(a, b, y)
        if dbrier is not None:
            buckets[key].append(-dbrier)
    out = {}
    for key, vals in buckets.items():
        if len(vals) < 20:
            continue
        mean, lo, hi = paired_bootstrap(vals)
        out[key] = {'n': len(vals), 'brier_gain': round(mean, 6),
                    'ci_low': round(lo, 6) if lo is not None else None,
                    'ci_high': round(hi, 6) if hi is not None else None}
    return out


def _metrics_entry(name, before, after, desc, pairs):
    """pairs: [(date, probs_before, probs_after, y)]"""
    n = len(pairs)
    if n == 0:
        return None
    gains = {k: [] for k in ('brier', 'rps', 'logloss')}
    hit_gain = []
    for _date, a, b, y in pairs:
        dbrier, drps, dnll = per_sample_losses(a, b, y)
        if dbrier is None:
            continue
        gains['brier'].append(-dbrier)
        gains['rps'].append(-drps)
        gains['logloss'].append(-dnll)
        hit_a = 1.0 if max(range(3), key=lambda i: a[i]) == y else 0.0
        hit_b = 1.0 if max(range(3), key=lambda i: b[i]) == y else 0.0
        hit_gain.append((hit_b - hit_a) * 100.0)
    n = len(gains['brier'])
    if n == 0:
        return None
    metrics = {}
    for k, vals in gains.items():
        mean, lo, hi = paired_bootstrap(vals)
        metrics[k] = {'gain': round(mean, 6),
                      'ci_low': round(lo, 6) if lo is not None else None,
                      'ci_high': round(hi, 6) if hi is not None else None}
    hit_mean, hit_lo, hit_hi = paired_bootstrap(hit_gain)
    metrics['hit_pp'] = {'gain': round(hit_mean, 3),
                         'ci_low': round(hit_lo, 3) if hit_lo is not None else None,
                         'ci_high': round(hit_hi, 3) if hit_hi is not None else None}
    # 时间前后半段一致性 (Brier gain)
    ordered = sorted(zip([p[0] for p in pairs], gains['brier']))
    m = len(ordered)
    mid = m // 2
    half = ([sum(g for _, g in ordered[:mid]) / mid] if mid else []) + (
        [sum(g for _, g in ordered[mid:]) / (m - mid)] if m - mid else [])
    half_consistent = (half[0] > 0) == (half[1] > 0) if len(half) == 2 else None
    br = metrics['brier']
    if n < MIN_N:
        verdict = 'insufficient_sample'
    elif br['ci_low'] is None or br['ci_low'] <= 0 <= br['ci_high']:
        verdict = 'inconclusive'
    elif br['gain'] > 0:
        verdict = 'supports_keep'
    else:
        verdict = 'supports_disable'
    return {
        'name': name, 'description': desc, 'n': n,
        'stages': [before, after], 'metrics': metrics,
        'half_brier_gain': [round(x, 6) for x in half],
        'half_consistent': half_consistent,
        'strata': _strata(pairs),
        'verdict': verdict,
    }


def evaluate(rows):
    out = []
    for name, before, after, desc in COMPARISONS:
        pairs = [(r['date'], r['stages'][before], r['stages'][after], r['y'])
                 for r in rows if before in r['stages'] and after in r['stages']]
        entry = _metrics_entry(name, before, after, desc, pairs)
        if entry:
            out.append(entry)
    return out


def _fmt(v, width=9, prec=4):
    return f'{v:>{width}.{prec}f}' if v is not None else ' ' * (width - 1) + '—'


def main():
    ap = argparse.ArgumentParser(description='HAD 级联校准离线消融 (只读)')
    ap.add_argument('--json', action='store_true', help='输出结构化 JSON')
    ap.add_argument('--emit', help='将结果写入指定 JSON 文件 (默认不写)')
    ap.add_argument('--min-n', type=int, default=MIN_N, help='给结论所需最少样本')
    args = ap.parse_args()

    rows = _load_rows()
    results = evaluate(rows)
    payload = {
        'schema': 'calibration.ablation.v1',
        'generated_at': datetime.now().isoformat(timespec='seconds'),
        'source': 'regression.db.verify_history + pred_*.json.prob_state.had',
        'n_verified': len(rows),
        'min_n': args.min_n,
        'convention': 'gain = loss(before) - loss(after); 正=环节降低损失',
        'comparisons': results,
    }
    for e in results:
        if e['n'] < args.min_n and e['verdict'] in ('supports_keep', 'supports_disable'):
            e['verdict'] = 'insufficient_sample'
    if args.emit:
        atomic = os.path.join(ROOT, args.emit) if not os.path.isabs(args.emit) else args.emit
        Path(atomic).parent.mkdir(parents=True, exist_ok=True)
        with open(atomic, 'w', encoding='utf-8') as f:
            json.dump(payload, f, ensure_ascii=False, indent=1)
        print(f'已写入: {atomic}')
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=1))
    else:
        print(f'=== HAD 级联校准消融 (只读) | 已结算 {len(rows)} 场 ===')
        print('  环节                           n    ΔBrier    CI95              ΔRPS   ΔNLL    Δ命中pp  前后一致  判定')
        for e in results:
            m = e['metrics']
            br, rps, nll, hit = m['brier'], m['rps'], m['logloss'], m['hit_pp']
            ci = f"[{br['ci_low']:+.4f},{br['ci_high']:+.4f}]" if br['ci_low'] is not None else '—'
            print(f"  {e['name']:<28}{e['n']:>4} {br['gain']:>+9.4f}  {ci:<17}"
                  f"{rps['gain']:>+7.4f}{nll['gain']:>+7.4f}{hit['gain']:>+9.2f}"
                  f"   {'是' if e['half_consistent'] else ('否' if e['half_consistent'] is False else '—')}       {e['verdict']}")
        print('\n  --- 置信分层 ΔBrier (仅诊断, 不下门控结论) ---')
        for e in results:
            if not e['strata'] or e['name'] not in (
                    'mid_cascade', 'full_calibration_chain', 'market_anchor', 'full_end_to_end'):
                continue
            parts = [f"{k}: {v['brier_gain']:+.4f} (n={v['n']})"
                     for k, v in e['strata'].items()]
            print(f"  {e['name']:<28} " + ' | '.join(parts))
        print('  说明: 无显著方向 (样本不足/CI 跨0) 一律保持现状, 不自动改生产。')
    return 0


if __name__ == '__main__':
    sys.exit(main())

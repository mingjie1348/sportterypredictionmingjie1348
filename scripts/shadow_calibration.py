#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""影子概率校准评估 (只读, 不写生产校准/不产出修正因子)

口径:
  - 数据来自 verify_history 已结算行, 概率取 pred_had_probs / pred_hhad_probs
    ("28%/34%/38%" → 胜/平/负 或 让胜/让平/让负), 缺失/解析失败一律跳过, 不补 0。
  - 时间外样本: 按比赛日排序, 用当日之前的样本拟合, 只评估之后的日子
    (expanding walk-forward), 避免同批自评。
  - 候选校准: Platt (逐类 logit 线性) 与 isotonic (逐类 PAV), 校准后按类归一。
  - 重点诊断: 4★+ 高估 (星级≥4 的 mean max P vs 实际命中) 与平局/让平偏差。
  - n<--min-n 或 logloss 改进 < 0.005 时只记录, 不给出上线建议。
  - 本脚本不写 DB、不生成 model_calibration.json; 生产校准仍由 recalibrate_model 决定。

用法:
  python scripts/shadow_calibration.py
  python scripts/shadow_calibration.py --market had --json
  python scripts/shadow_calibration.py --min-train 80 --min-n 50
"""
import argparse
import json
import math
import os
import re
import sys
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from engine.formatting import normalize_pct_triple, stars_to_score  # noqa: E402
from verification.db_utils import latest_verified_history_filter  # noqa: E402
from verification.paths import DB_PATH  # noqa: E402
from storage.sqlite import connect_uri

LABELS = {
    'had': ('胜', '平', '负'),
    'hhad': ('让胜', '让平', '让负'),
}
COLUMNS = {
    'had': ('actual_had', 'pred_had_probs', 'pred_had_conf'),
    'hhad': ('actual_hhad', 'pred_hhad_p', 'pred_hhad_conf'),
}
MIN_NLL_GAIN = 0.005
HIGH_CONF = 0.75
_CLIP = 1e-4


def _parse_probs(text):
    if not text:
        return None
    vals = [float(x) for x in re.findall(r'(\d+(?:\.\d+)?)\s*%', str(text))]
    out = normalize_pct_triple(vals)
    return tuple(out) if out is not None else None


def _stars(text):
    return stars_to_score(text)


def _logit(p):
    p = min(1 - _CLIP, max(_CLIP, p))
    return math.log(p / (1 - p))


def _sigmoid(z):
    if z >= 0:
        return 1 / (1 + math.exp(-z))
    e = math.exp(z)
    return e / (1 + e)


def _norm(probs):
    s = sum(probs)
    if s <= 0:
        k = len(probs)
        return tuple(1 / k for _ in probs)
    probs = [min(1 - _CLIP, max(_CLIP, p / s)) for p in probs]
    s = sum(probs)
    return tuple(p / s for p in probs)


def _metrics(items):
    """items: [(probs, y)] → Brier/LogLoss/RPS/命中率/平均置信。"""
    n = len(items)
    if n == 0:
        return {'n': 0, 'brier': None, 'logloss': None, 'rps': None,
                'hit': None, 'conf': None}
    k = len(items[0][0])
    brier = nll = rps = 0.0
    hit = conf = 0.0
    for probs, y in items:
        brier += sum((p - (1.0 if i == y else 0.0)) ** 2 for i, p in enumerate(probs))
        nll -= math.log(max(_CLIP, probs[y]))
        cum_p = cum_y = 0.0
        for i in range(k - 1):
            cum_p += probs[i]
            cum_y += 1.0 if i == y else 0.0
            rps += (cum_p - cum_y) ** 2 / (k - 1)
        pred = max(range(k), key=lambda i: probs[i])
        hit += 1.0 if pred == y else 0.0
        conf += probs[pred]
    return {'n': n, 'brier': round(brier / n, 4), 'logloss': round(nll / n, 4),
            'rps': round(rps / n, 4), 'hit': round(hit / n, 4),
            'conf': round(conf / n, 4)}


def _pav(points):
    """保序回归: [(p, y)] → [(x, fitted)] 单调不减, 同 p 合并。"""
    blocks = []
    for p, y in sorted(points):
        blocks.append([p, p, 1, float(y)])
        while len(blocks) > 1 and blocks[-2][3] / blocks[-2][2] > blocks[-1][3] / blocks[-1][2]:
            b = blocks.pop()
            a = blocks[-1]
            a[1], a[2], a[3] = b[1], a[2] + b[2], a[3] + b[3]
    return [((a[0] + a[1]) / 2, a[3] / a[2]) for a in blocks]


def _iso_value(curve, p):
    if not curve:
        return None
    if p <= curve[0][0]:
        return curve[0][1]
    if p >= curve[-1][0]:
        return curve[-1][1]
    for (x0, y0), (x1, y1) in zip(curve, curve[1:]):
        if x0 <= p <= x1:
            if x1 == x0:
                return y1
            return y0 + (y1 - y0) * (p - x0) / (x1 - x0)
    return curve[-1][1]


def _fit_platt(samples):
    """逐类 Platt: sigmoid(a*logit(p)+b), 网格粗搜 + 局部细化。"""
    xs = [(_logit(p), y) for p, y in samples]
    if not xs:
        return 1.0, 0.0

    def nll(a, b):
        total = 0.0
        for x, y in xs:
            z = a * x + b
            total += math.log1p(math.exp(-z)) if y else math.log1p(math.exp(z))
        return total / len(xs)

    best = (1.0, 0.0, nll(1.0, 0.0))
    a = 0.1
    while a <= 3.001:
        b = -1.5
        while b <= 1.501:
            v = nll(a, b)
            if v < best[2]:
                best = (a, b, v)
            b += 0.1
        a += 0.1
    a, b = best[0], best[1]
    for step in (0.05, 0.01, 0.002):
        improved = True
        while improved:
            improved = False
            for da, db in ((step, 0), (-step, 0), (0, step), (0, -step)):
                na, nb = a + da, b + db
                if not 0.05 <= na <= 4.0 or not -3.0 <= nb <= 3.0:
                    continue
                v = nll(na, nb)
                if v < best[2] - 1e-12:
                    a, b, best = na, nb, (na, nb, v)
                    improved = True
    return a, b


def _fit(rows, classes=3):
    """rows: [(probs, y)] → {'platt': [(a,b)...], 'isotonic': [curve...]}"""
    platt, iso = [], []
    for k in range(classes):
        samples = [(probs[k], 1 if y == k else 0) for probs, y in rows]
        platt.append(_fit_platt(samples))
        iso.append(_pav(samples))
    return {'platt': platt, 'isotonic': iso}


def _apply(model, probs, method):
    if method == 'raw':
        return tuple(probs)
    if method == 'platt':
        qs = [_sigmoid(a * _logit(p) + b) for p, (a, b) in zip(probs, model['platt'])]
    else:
        qs = [_iso_value(curve, p) for p, curve in zip(probs, model['isotonic'])]
    return _norm(qs)


def _load_rows(market, conn):
    label_col, prob_col, star_col = COLUMNS[market]
    labels = LABELS[market]
    idx = {v: i for i, v in enumerate(labels)}
    rows = []
    latest_history = latest_verified_history_filter()
    for r in conn.execute(
            f'SELECT match_date, match_key, {label_col}, {prob_col}, {star_col} '
            f'FROM verify_history WHERE ' + latest_history
            + ' ORDER BY match_date, match_key'):
        probs = _parse_probs(r[3])
        y = idx.get(r[2])
        if probs is None or y is None or not r[0]:
            continue
        rows.append({'date': r[0], 'key': r[1], 'probs': probs, 'y': y,
                     'stars': _stars(r[4])})
    return rows


def _walk_forward(rows, min_train):
    """扩展窗口: 用当日之前样本拟合, 只对之后日期出 OOS 预测。"""
    by_date = {}
    for r in rows:
        by_date.setdefault(r['date'], []).append(r)
    train, fitted = [], []
    oos = {m: [] for m in ('raw', 'platt', 'isotonic')}
    dates = sorted(by_date)
    for date in dates:
        day = by_date[date]
        if len(train) >= min_train:
            model = _fit([(r['probs'], r['y']) for r in train])
            fitted.append(date)
            for r in day:
                for method in oos:
                    oos[method].append((_apply(model, r['probs'], method),
                                        r['y'], r['stars']))
        train.extend(day)
    return oos, fitted, {
        'dates_total': len(dates),
        'dates_train_only': len(dates) - len(fitted),
        'oos_dates': fitted,
    }


def _diag(rows_oos, threshold=HIGH_CONF):
    """OOS 高分/平局诊断: rows_oos: [(probs, y, stars)]"""
    high = [(p, y) for p, y, s in rows_oos if max(p) >= threshold]
    stars4 = [(p, y) for p, y, s in rows_oos if s is not None and s >= 4.0]
    out = {'high_n': len(high), 'stars4_n': len(stars4)}
    for name, part in (('high', high), ('stars4', stars4)):
        if part:
            out[name + '_mean_conf'] = round(sum(max(p) for p, _ in part) / len(part), 4)
            out[name + '_hit'] = round(
                sum(1 for p, y in part if max(range(len(p)), key=lambda i: p[i]) == y)
                / len(part), 4)
        else:
            out[name + '_mean_conf'] = None
            out[name + '_hit'] = None
    if rows_oos:
        out['draw_mean_p'] = round(sum(p[1] for p, _, _ in rows_oos) / len(rows_oos), 4)
        out['draw_actual'] = round(sum(1 for _, y, _ in rows_oos if y == 1) / len(rows_oos), 4)
    else:
        out['draw_mean_p'] = out['draw_actual'] = None
    return out


def _verdict(m, min_n):
    raw = m['raw']
    if raw['n'] < min_n:
        return f"样本不足 n={raw['n']}<{min_n}: 仅记录, 不采纳"
    cal = [(name, m[name]) for name in ('platt', 'isotonic') if m[name]['logloss'] is not None]
    if not cal:
        return '无可评估的校准方案'
    name, best = min(cal, key=lambda kv: kv[1]['logloss'])
    if raw['logloss'] <= best['logloss']:
        return (f"无显著改进 (raw 原始概率最优 logloss {raw['logloss']:.4f} ≤ "
                f"最佳候选 {name} {best['logloss']:.4f}, 阈值 {MIN_NLL_GAIN}); 保持原概率")
    if best['logloss'] <= raw['logloss'] - MIN_NLL_GAIN and best['brier'] <= raw['brier']:
        return (f"候选 {name}: OOS logloss {raw['logloss']:.4f}→{best['logloss']:.4f}, "
                f"Brier {raw['brier']:.4f}→{best['brier']:.4f}; 仅继续影子观察, 不自动上线")
    return (f"无显著改进 (最佳候选 {name} logloss {raw['logloss']:.4f}→"
            f"{best['logloss']:.4f}, 阈值 {MIN_NLL_GAIN}); 保持原概率")


def evaluate(market, min_train, min_n, conn):
    rows = _load_rows(market, conn)
    oos, fitted, meta = _walk_forward(rows, min_train)
    result = {'market': market, 'n_rows': len(rows), **meta,
              'fitted_dates': fitted, 'methods': {}}
    for method in ('raw', 'platt', 'isotonic'):
        result['methods'][method] = _metrics([(p, y) for p, y, _ in oos[method]])
        result['methods'][method]['diag'] = _diag(oos[method])
    result['verdict'] = _verdict(result['methods'], min_n)
    return result


def _print_result(res):
    print(f"\n=== 影子校准 [{res['market'].upper()}] === 样本 {res['n_rows']} 行 | "
          f"日期 {res['dates_total']} 个 (进OOS {len(res['fitted_dates'])} 个)")
    if res['n_rows'] == 0:
        print('  无可解析的已结算概率行, 跳过')
        return
    print(f"  {'方案':<9}{'n':>5}{'Brier':>8}{'LogLoss':>9}{'RPS':>8}{'命中':>8}{'均置信':>8}")
    for name in ('raw', 'platt', 'isotonic'):
        m = res['methods'][name]
        print(f"  {name:<9}{m['n']:>5}{m['brier']:>8.4f}{m['logloss']:>9.4f}"
              f"{m['rps']:>8.4f}{m['hit']:>8.1%}{m['conf']:>8.1%}")
    raw = res['methods']['raw']['diag']
    print(f"  高置信(max P≥75%): n={raw['high_n']} 均P={_pct(raw['high_mean_conf'])} "
          f"实际={_pct(raw['high_hit'])} | 4★+: n={raw['stars4_n']} "
          f"均P={_pct(raw['stars4_mean_conf'])} 实际={_pct(raw['stars4_hit'])}")
    print(f"  平均P(平/让平)={_pct(raw['draw_mean_p'])} vs 实际={_pct(raw['draw_actual'])}")
    print(f"  结论: {res['verdict']}")


def _pct(v):
    return '—' if v is None else f'{v:.1%}'


def main():
    ap = argparse.ArgumentParser(description='影子概率校准评估 (只读, 不写生产)')
    ap.add_argument('--market', choices=('had', 'hhad', 'both'), default='both')
    ap.add_argument('--min-train', type=int, default=50, help='进入 OOS 前最少训练样本')
    ap.add_argument('--min-n', type=int, default=50, help='给结论所需最少 OOS 样本')
    ap.add_argument('--json', action='store_true')
    args = ap.parse_args()

    if not os.path.isfile(DB_PATH):
        print(f'库不存在: {DB_PATH}', file=sys.stderr)
        return 1
    conn = connect_uri(Path(DB_PATH).resolve().as_uri() + '?mode=ro')
    try:
        markets = ('had', 'hhad') if args.market == 'both' else (args.market,)
        out = [evaluate(m, args.min_train, args.min_n, conn) for m in markets]
    finally:
        conn.close()
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=1))
    else:
        for res in out:
            _print_result(res)
    return 0


if __name__ == '__main__':
    sys.exit(main())

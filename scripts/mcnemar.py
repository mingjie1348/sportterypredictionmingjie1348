#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""mcnemar.py — 配对显著性检验 (McNemar), 用于同场两套预测结果 A/B 对比

对象: 同一场比赛的两套命中结果 (0/1), 例如
  HHAD vs HHAD_NOPULL            (可靠性降权开关)
  HHAD/TTG/CRS/HAFU vs *_OLDGRID (λ 冲突重建网格前后)
  HAD vs 任意其它主推口径

口径: 只比较同一 (match_date, match_key) 上两套都有可判定 hit 的配对样本;
一方缺失或 hit=NULL (如 HAFU 无半场比分) 的场次不计入配对 (缺失不补 0)。

输出: 2x2 表 (都中/仅A中/仅B中/都失)、不一致对数 b+c、p 值、差异方向;
  另附:
    - 命中率差 (base - alt) 及 Newcombe 配对比例差 95% 置信区间;
    - 效应量 OR=b/c 及 Clopper-Pearson 精确 95% 置信区间 (零格返回 NULL 并注明);
    - 多重比较校正 (Holm / BH) 后的 p 值, 默认 Holm;
  样本不足 (不一致对 < --min-discordant, 默认 10) 时明确标注, 不给结论。

p 值:
  b+c <= 50 → 精确二项检验 (双侧, p=0.5)
  b+c >  50 → McNemar 卡方 (连续性校正, 1 自由度)

落库: --save 写入 pred_snapshots.db 的 mcnemar_results 表 (唯一键
  base/alt/日期范围/min_discordant/校正方法, 重跑同参数覆盖更新)。

复用:
  from mcnemar import compare_hits, mcnemar_p
  compare_hits({'2026-11-19|周四004': 1}, {'2026-11-19|周四004': 0})

用法:
  python scripts/mcnemar.py                          # 自动对比库内已有 A/B 对
  python scripts/mcnemar.py --pair HHAD:HHAD_NOPULL  # 指定一对 (可重复)
  python scripts/mcnemar.py --start 2026-01-01 --end 2026-12-31
  python scripts/mcnemar.py --min-discordant 15 --correction holm --save --json
"""
import argparse
import json
import math
import os
import sys
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from data.pred_log import db_path  # noqa: E402
from storage.sqlite import connect_uri

BASE_MARKETS = ('HAD', 'HHAD', 'TTG', 'CRS', 'HAFU')


def _binom_two_sided(b, c):
    """精确二项检验 (H0: p=0.5) 双侧 p 值"""
    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    tail = sum(math.comb(n, i) for i in range(k + 1)) / (2 ** n)
    return min(1.0, 2.0 * tail)


def _chi2_two_sided(b, c):
    """McNemar 卡方 (连续性校正) 双侧 p 值, 1 自由度"""
    n = b + c
    if n == 0:
        return 1.0
    chi2 = (abs(b - c) - 1) ** 2 / n
    return math.erfc(math.sqrt(max(0.0, chi2) / 2.0))


def mcnemar_p(b, c):
    """返回 (p, method): 不一致对数 b/c -> 双侧 p 值与所用方法"""
    if b + c <= 50:
        return _binom_two_sided(b, c), '精确二项(双侧)'
    return _chi2_two_sided(b, c), 'McNemar卡方(连续性校正)'


_Z95 = 1.959963984540054


def _wilson(k, n, z=_Z95):
    """Wilson 得分区间 (单比例), 供 Newcombe 配对差 CI 使用"""
    if n <= 0:
        return None, None
    p = k / n
    denom = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(0.0, center - half), min(1.0, center + half)


def paired_diff_ci(b, c, n, z=_Z95):
    """Newcombe 配对比例差 (base-alt) 置信区间

    差异 = (b-c)/n; 区间由 b/n 与 c/n 各自的 Wilson 区间合成, 不依赖大样本近似。
    n=0 返回 (None, None, None)。
    """
    if n <= 0:
        return None, None, None
    d = (b - c) / n
    l1, u1 = _wilson(b, n, z)
    l2, u2 = _wilson(c, n, z)
    lo = d - math.sqrt((b / n - l1) ** 2 + (u2 - c / n) ** 2)
    hi = d + math.sqrt((u1 - b / n) ** 2 + (c / n - l2) ** 2)
    return d, max(-1.0, lo), min(1.0, hi)


def _binom_cdf(k, n, p):
    """P(X <= k), X~Bin(n,p); 用于 Clopper-Pearson 二分求解"""
    if k < 0:
        return 0.0
    if k >= n:
        return 1.0
    if p <= 0.0:
        return 1.0
    if p >= 1.0:
        return 0.0
    q = 1.0 - p
    term = q ** n
    total = term
    for i in range(1, k + 1):
        term *= (n - i + 1) / i * p / q
        total += term
    return min(1.0, max(0.0, total))


def _bisect_p(fn, target, increasing):
    """在 (0,1) 上二分求 fn(p)=target; increasing 表示 fn 随 p 单调递增"""
    lo, hi = 0.0, 1.0
    for _ in range(80):
        mid = (lo + hi) / 2.0
        above = fn(mid) > target
        if above == increasing:
            hi = mid
        else:
            lo = mid
    return (lo + hi) / 2.0


def clopper_pearson(k, n, alpha=0.05):
    """二项比例 Clopper-Pearson 精确区间; n=0 返回 (None, None)"""
    if n <= 0:
        return None, None
    lo = 0.0 if k <= 0 else _bisect_p(
        lambda p: 1 - _binom_cdf(k - 1, n, p), alpha / 2, increasing=True)
    hi = 1.0 if k >= n else _bisect_p(
        lambda p: _binom_cdf(k, n, p), alpha / 2, increasing=False)
    return lo, hi


def odds_ratio_ci(b, c, alpha=0.05):
    """效应量 OR=b/c 与 Clopper-Pearson 精确 CI (对 π=b/(b+c))

    零格 (b=0 或 c=0) 时 OR 本身不可定义, 返回 None 并给出原因, 不做 +0.5 修正。
    """
    n = b + c
    if n <= 0:
        return None, None, None, 'b+c=0, 无不一致对'
    lo, hi = clopper_pearson(b, n, alpha)
    if b == 0 or c == 0:
        return None, None, None, f'零格(b={b}, c={c}), OR 不可定义, 未做连续性修正'
    return (b / c,
            lo / (1 - lo) if 0 < lo < 1 else None,
            hi / (1 - hi) if 0 < hi < 1 else None,
            None)


def adjust_pvalues(pvals, method='holm'):
    """多重比较校正: none/holm/bh, 返回与输入同序的调整后 p 值"""
    m = len(pvals)
    if m == 0 or method == 'none':
        return list(pvals)
    order = sorted(range(m), key=lambda i: pvals[i])
    adj = [0.0] * m
    if method == 'holm':
        running = 0.0
        for rank, i in enumerate(order):
            running = max(running, (m - rank) * pvals[i])
            adj[i] = min(1.0, running)
    elif method == 'bh':
        running = 1.0
        for rank in range(m - 1, -1, -1):
            i = order[rank]
            running = min(running, pvals[i] * m / (rank + 1))
            adj[i] = min(1.0, running)
    else:
        raise ValueError(f'未知校正方法: {method}')
    return adj


def compare_hits(base_hits, alt_hits, min_discordant=10, base='base', alt='alt'):
    """同场两套 hit -> 2x2 与检验结果 (可复用入口)

    base_hits/alt_hits: {(match_date, match_key): 0/1}
    只对两套都存在的场次配对; 返回 dict 含 a/b/c/d、p、direction、insufficient。
    """
    common = sorted(set(base_hits) & set(alt_hits))
    a = b = c = d = 0
    for k in common:
        bh, ah = base_hits[k], alt_hits[k]
        if bh == 1 and ah == 1:
            a += 1
        elif bh == 1 and ah == 0:
            b += 1
        elif bh == 0 and ah == 1:
            c += 1
        else:
            d += 1
    n = len(common)
    discordant = b + c
    p, method = mcnemar_p(b, c)
    diff, diff_lo, diff_hi = paired_diff_ci(b, c, n)
    odds_ratio, or_lo, or_hi, or_note = odds_ratio_ci(b, c)
    if discordant == 0:
        direction = '无差异'
    elif b > c:
        direction = f'{base}更优'
    elif c > b:
        direction = f'{alt}更优'
    else:
        direction = '无差异'
    insufficient = discordant < min_discordant
    significant = (not insufficient) and p < 0.05
    if insufficient:
        verdict = f'样本不足 (不一致对 {discordant} < {min_discordant}), 不作结论'
    elif significant:
        verdict = f'显著: {direction} (p={p:.4f} < 0.05)'
    else:
        verdict = f'不显著: 无足够证据判定优劣 (p={p:.4f} >= 0.05)'
    return {
        'base': base, 'alt': alt, 'n_paired': n, 'a': a, 'b': b, 'c': c, 'd': d,
        'discordant': discordant, 'p': round(p, 6), 'method': method,
        'diff': None if diff is None else round(diff, 6),
        'diff_ci_low': None if diff_lo is None else round(diff_lo, 6),
        'diff_ci_high': None if diff_hi is None else round(diff_hi, 6),
        'odds_ratio': None if odds_ratio is None else round(odds_ratio, 6),
        'or_ci_low': None if or_lo is None else round(or_lo, 6),
        'or_ci_high': None if or_hi is None else round(or_hi, 6),
        'or_note': or_note,
        'direction': direction, 'significant': significant,
        'insufficient': insufficient, 'min_discordant': min_discordant,
        'verdict': verdict,
        'only_base': len(set(base_hits) - set(alt_hits)),
        'only_alt': len(set(alt_hits) - set(base_hits)),
    }


def load_hits(start=None, end=None):
    """从 pred_snapshots 读取已结算 hit -> (逐场命中 dict{market: {key: hit}}, 市场集合)

    只读; 库不存在/无表返回 ({}, set())。
    """
    p = db_path()
    if not os.path.exists(p):
        return {}, set()
    sql = ("SELECT match_date, match_key, market, hit FROM pred_snapshots "
           "WHERE hit IS NOT NULL AND match_date IS NOT NULL")
    params = []
    if start:
        sql += " AND match_date >= ?"
        params.append(start)
    if end:
        sql += " AND match_date <= ?"
        params.append(end)
    by_market = {}
    try:
        conn = connect_uri(f'file:{p}?mode=ro')
        try:
            for md, mk, market, hit in conn.execute(sql, params):
                by_market.setdefault(market, {})[(md, mk)] = int(hit)
        finally:
            conn.close()
    except Exception as e:
        print(f"读取 pred_snapshots 失败: {e}")
        return {}, set()
    return by_market, set(by_market)


def auto_pairs(markets):
    """库内已有市场的默认 A/B 对 (生产 vs 影子/旧网格)"""
    pairs = []
    for base in BASE_MARKETS:
        if base not in markets:
            continue
        if base == 'HHAD' and 'HHAD_NOPULL' in markets:
            pairs.append(('HHAD', 'HHAD_NOPULL'))
        if base == 'HHAD' and 'HHAD_ARGMAX' in markets:
            pairs.append(('HHAD', 'HHAD_ARGMAX'))
        if base == 'HAD' and 'HAD_MODELDIR' in markets:
            pairs.append(('HAD', 'HAD_MODELDIR'))
        if f'{base}_OLDGRID' in markets:
            pairs.append((base, f'{base}_OLDGRID'))
    return pairs


def _print_one(r):
    print(f"\n=== {r['base']} vs {r['alt']} ===")
    print(f"配对场次: {r['n_paired']}"
          f" (仅{r['base']}有 {r['only_base']} 场 / 仅{r['alt']}有 {r['only_alt']} 场, 未配对不计)")
    print(f"2x2: 都中 a={r['a']} | 仅{r['base']}中 b={r['b']} | "
          f"仅{r['alt']}中 c={r['c']} | 都失 d={r['d']}")
    print(f"不一致对 b+c={r['discordant']} | p={r['p']:.4f} ({r['method']})")
    if r.get('diff') is not None:
        print(f"命中率差({r['base']}-{r['alt']}): {r['diff'] * 100:+.1f}pp "
              f"| 95%CI [{r['diff_ci_low'] * 100:+.1f}, {r['diff_ci_high'] * 100:+.1f}]pp "
              f"(Newcombe 配对)")
    else:
        print("命中率差: NULL (无可配对样本)")
    if r.get('odds_ratio') is not None:
        lo = 'NULL' if r['or_ci_low'] is None else f"{r['or_ci_low']:.3f}"
        hi = 'NULL' if r['or_ci_high'] is None else f"{r['or_ci_high']:.3f}"
        print(f"效应量 OR=b/c={r['odds_ratio']:.3f} | 95%CI [{lo}, {hi}] (Clopper-Pearson 精确)")
    else:
        print(f"效应量 OR: NULL ({r.get('or_note') or '不可计算'})")
    if r.get('correction') and r['correction'] != 'none':
        print(f"多重比较校正({r['correction']}): p_adj={r.get('p_adjusted'):.4f}"
              f" | 校正后显著={'是' if r.get('significant_adjusted') else '否'}")
    if r['insufficient']:
        print(f"方向(描述): {r['direction']}")
    print(f"结论: {r['verdict']}")


_MCN_SCHEMA = """
CREATE TABLE IF NOT EXISTS mcnemar_results(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    computed_at TEXT,
    base TEXT NOT NULL,
    alt TEXT NOT NULL,
    range_start TEXT NOT NULL,       -- match_date 起 (无则空串)
    range_end TEXT NOT NULL,         -- match_date 止 (无则空串)
    min_discordant INTEGER NOT NULL,
    correction TEXT NOT NULL,
    n_paired INTEGER, a INTEGER, b INTEGER, c INTEGER, d INTEGER,
    discordant INTEGER,
    p_value REAL, method TEXT,
    diff REAL, diff_ci_low REAL, diff_ci_high REAL,
    odds_ratio REAL, or_ci_low REAL, or_ci_high REAL, or_note TEXT,
    p_adjusted REAL, significant INTEGER, significant_adjusted INTEGER,
    insufficient INTEGER, direction TEXT, verdict TEXT,
    UNIQUE(base, alt, range_start, range_end, min_discordant, correction)
)
"""

_MCN_COLS = ('computed_at, base, alt, range_start, range_end, min_discordant, correction, '
             'n_paired, a, b, c, d, discordant, p_value, method, diff, diff_ci_low, '
             'diff_ci_high, odds_ratio, or_ci_low, or_ci_high, or_note, p_adjusted, '
             'significant, significant_adjusted, insufficient, direction, verdict')


def save_results(results, start=None, end=None, min_discordant=10):
    """把检验结果写入 pred_snapshots.db 的 mcnemar_results (同参数重跑覆盖更新)

    缺失值一律写 NULL, 不用 0/均值兜底。
    """
    p = db_path()
    from storage.sqlite import connect as _connect, transaction as _transaction
    conn = _connect(p)
    try:
        conn.executescript(_MCN_SCHEMA)
        now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        rows = 0
        with _transaction(conn, immediate=True):
            for r in results:
                vals = (now, r['base'], r['alt'], start or '', end or '', min_discordant,
                        r.get('correction') or 'none', r['n_paired'], r['a'], r['b'], r['c'],
                        r['d'], r['discordant'], r['p'], r['method'], r.get('diff'),
                        r.get('diff_ci_low'), r.get('diff_ci_high'), r.get('odds_ratio'),
                        r.get('or_ci_low'), r.get('or_ci_high'), r.get('or_note'),
                        r.get('p_adjusted'), int(bool(r['significant'])),
                        int(bool(r.get('significant_adjusted'))), int(bool(r['insufficient'])),
                        r['direction'], r['verdict'])
                conn.execute(
                    f"INSERT INTO mcnemar_results({_MCN_COLS}) "
                    f"VALUES({', '.join(['?'] * len(vals))}) "
                    "ON CONFLICT(base, alt, range_start, range_end, min_discordant, correction) "
                    "DO UPDATE SET computed_at=excluded.computed_at, n_paired=excluded.n_paired, "
                    "a=excluded.a, b=excluded.b, c=excluded.c, d=excluded.d, "
                    "discordant=excluded.discordant, p_value=excluded.p_value, "
                    "method=excluded.method, diff=excluded.diff, diff_ci_low=excluded.diff_ci_low, "
                    "diff_ci_high=excluded.diff_ci_high, odds_ratio=excluded.odds_ratio, "
                    "or_ci_low=excluded.or_ci_low, or_ci_high=excluded.or_ci_high, "
                    "or_note=excluded.or_note, p_adjusted=excluded.p_adjusted, "
                    "significant=excluded.significant, "
                    "significant_adjusted=excluded.significant_adjusted, "
                    "insufficient=excluded.insufficient, direction=excluded.direction, "
                    "verdict=excluded.verdict", vals)
                rows += 1
        return rows
    finally:
        conn.close()


def main():
    ap = argparse.ArgumentParser(description='McNemar 配对显著性检验 (同场两套结果)')
    ap.add_argument('--pair', action='append', default=[], metavar='BASE:ALT',
                    help='指定对比对, 可重复; 缺省自动识别库内 A/B 市场')
    ap.add_argument('--start', help='match_date 起 (YYYY-MM-DD, 含)')
    ap.add_argument('--end', help='match_date 止 (YYYY-MM-DD, 含)')
    ap.add_argument('--min-discordant', type=int, default=10,
                    help='不一致对少于此值判样本不足 (默认 10)')
    ap.add_argument('--correction', choices=('none', 'holm', 'bh'), default='holm',
                    help='多重比较校正 (默认 holm; 单对时与 none 等价)')
    ap.add_argument('--save', action='store_true',
                    help='把结果写入 pred_snapshots.db 的 mcnemar_results 表')
    ap.add_argument('--json', action='store_true', help='输出 JSON (便于二次处理)')
    args = ap.parse_args()

    by_market, markets = load_hits(args.start, args.end)
    pairs = []
    for spec in args.pair:
        if ':' not in spec:
            print(f"忽略非法 --pair {spec!r} (需 BASE:ALT)")
            continue
        b, a = spec.split(':', 1)
        pairs.append((b.strip(), a.strip()))
    if not pairs:
        pairs = auto_pairs(markets)
    if not pairs:
        print("库内没有可对比的 A/B 市场 (需要已结算的 hit 行)")
        return
    missing = [f'{b}:{a}' for b, a in pairs if b not in markets or a not in markets]
    if missing:
        print("缺少市场数据: " + ', '.join(missing))

    results = []
    for base, alt in pairs:
        if base not in markets or alt not in markets:
            continue
        r = compare_hits(by_market[base], by_market[alt],
                         min_discordant=args.min_discordant, base=base, alt=alt)
        results.append(r)

    if results:
        adj = adjust_pvalues([r['p'] for r in results], args.correction)
        for r, pa in zip(results, adj):
            r['correction'] = args.correction
            r['p_adjusted'] = round(pa, 6)
            r['significant_adjusted'] = ((not r['insufficient']) and pa < 0.05)

    if args.save and results:
        n = save_results(results, start=args.start, end=args.end,
                         min_discordant=args.min_discordant)
        print(f"已落库 {n} 行 -> mcnemar_results "
              f"(唯一键 base/alt/日期范围/min_discordant/correction)")

    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
        return
    for r in results:
        _print_one(r)
    if results:
        print("\n=== 汇总 ===")
        for r in results:
            print(f"{r['base']:>4} vs {r['alt']:<12} 配对={r['n_paired']:>3} "
                  f"b={r['b']:>2} c={r['c']:>2} p={r['p']:.4f} "
                  f"p_adj({r['correction']})={r['p_adjusted']:.4f} "
                  f"{'样本不足' if r['insufficient'] else ('显著' if r['significant_adjusted'] else '不显著')}")


if __name__ == '__main__':
    main()

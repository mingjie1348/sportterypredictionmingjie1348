"""影子 Kelly 验证 — 只统计, 不影响任何实际投注/展示/概率

背景: KELLY_MARKET_SHRINK=0.75 后, 价值注单长期为 0 (311 场仅 1 注),
      Kelly 层实际处于休眠。本脚本用历史已验证场次回答两个问题:
        1) 主推方向相对市场到底有没有 edge?
        2) 不同市场锚定强度 α 下, 1/4 Kelly 影子注单的 ROI 是多少?

数据: predictions/regression.db -> verify_history (只读)
输出: 控制台表格 + %TEMP%/shadow_kelly.csv (逐场影子注单)

用法: python scripts/shadow_kelly.py [alpha1,alpha2,...]
"""
from __future__ import annotations

import math
import os
import sqlite3
import sys
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from verification.db_utils import latest_verified_history_filter  # noqa: E402
from verification.directions import norm_dir  # noqa: E402
from verification.stats import recompute_primary_hit  # noqa: E402

DB = os.path.join(ROOT, 'predictions', 'regression.db')
KELLY_FRACTION = 0.25
KELLY_MAX_STAKE = 0.05   # 与 engine.math.KELLY_MAX_STAKE_PCT 一致
DIR_IDX = {'胜': 0, '平': 1, '负': 2,
           '让胜': 0, '让平': 1, '让负': 2}


def load_rows():
    uri = Path(DB).resolve().as_uri() + '?mode=ro'
    latest_history = latest_verified_history_filter()
    rows = []
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        records = conn.execute(
            'SELECT match_date, match_key, pred_had_probs, pred_hhad_p, '
            'primary_market, pb_option, pb_odds, actual_had, actual_hhad '
            'FROM verify_history WHERE ' + latest_history).fetchall()
    finally:
        conn.close()
    for r in records:
        market = str(r['primary_market'] or '').upper()
        option = str(r['pb_option'] or '')
        if market not in ('HAD', 'HHAD') or not option:
            continue
        direction = norm_dir(option.replace('HHAD', '').replace('HAD', ''))
        if direction is None:
            continue
        if market == 'HHAD':
            direction = {'胜': '让胜', '平': '让平', '负': '让负'}[direction]
            probs_text = r['pred_hhad_p']
        else:
            probs_text = r['pred_had_probs']
        odds_value = r['pb_odds']
        hit = recompute_primary_hit(dict(r))
        probs = str(probs_text or '').split('/')
        if len(probs) != 3 or hit is None:
            continue
        try:
            values = [float(x.strip().rstrip('%')) for x in probs]
            total = sum(values)
            p = values[DIR_IDX[direction]] / total if total > 0 else 0.0
            odds = float(odds_value or 0)
        except (TypeError, ValueError):
            continue
        if (not math.isfinite(total) or abs(total - 100.0) > 2.000000000001
                or any(not math.isfinite(value) or not 0 <= value <= 100 for value in values)
                or not math.isfinite(p) or not math.isfinite(odds)
                or odds <= 1 or not (0 < p < 1)):
            continue
        rows.append({
            'date': r['match_date'], 'key': r['match_key'], 'market': market,
            'dir': direction, 'p': p, 'odds': odds, 'hit': bool(hit),
        })
    return rows


def kelly_stake(p_eff, odds):
    b = odds - 1
    f = (b * p_eff - (1 - p_eff)) / b
    if f <= 0:
        return 0.0
    return min(f * KELLY_FRACTION, KELLY_MAX_STAKE)


def max_drawdown(seq):
    peak, mdd = 0.0, 0.0
    cum = 0.0
    for v in seq:
        cum += v
        peak = max(peak, cum)
        mdd = min(mdd, cum - peak)
    return mdd


def evaluate(rows, alpha, mode):
    """mode='flat' 平注 1 单位 / 'kelly' 1/4 Kelly 影子"""
    rets, stakes, hits, n_bet = [], 0.0, 0, 0
    for r in rows:
        if r.get('hit') is None:
            continue
        odds, p = r['odds'], r['p']
        if mode == 'flat':
            stake = 1.0
        else:
            p_eff = (1 - alpha) * p + alpha / odds
            stake = kelly_stake(p_eff, odds)
            if stake <= 1e-6:   # α=1 时 f 恒为 0, 过滤浮点噪声
                continue
        n_bet += 1
        ret = stake * (odds - 1) if r['hit'] else -stake
        stakes += stake
        hits += 1 if r['hit'] else 0
        rets.append(ret)
    if n_bet == 0 or stakes <= 0:
        return {'n': 0, 'hits': 0, 'hit_rate': None, 'stake': 0.0,
                'return': None, 'roi': None, 'mdd': None}
    total = sum(rets)
    return {'n': n_bet, 'hits': hits, 'hit_rate': hits / n_bet,
            'stake': stakes, 'return': total, 'roi': total / stakes,
            'mdd': max_drawdown(rets) / (stakes / n_bet)}


def main():
    alphas = [float(a) for a in (sys.argv[1].split(',') if len(sys.argv) > 1
                                 else ['0', '0.25', '0.5', '0.75', '1.0'])]
    rows = load_rows()
    n = len(rows)
    if not n:
        print('样本: 0 场 (无有效主推概率、赔率与命中判定)')
        return
    edges = sorted(r['p'] * r['odds'] - 1 for r in rows)
    print(f'样本: {n} 场 (verify_history, 有效主推概率/赔率/命中判定)')
    print(f'主推方向原始 edge (p*odds-1): 中位 {edges[n // 2]:+.3f}  '
          f'p90 {edges[int(n * 0.9)]:+.3f}  最大 {edges[-1]:+.3f}  '
          f'>0 占比 {sum(1 for e in edges if e > 0) / n * 100:.1f}%')

    print(f"\n{'模式':<8}{'α':>6}{'注单':>7}{'命中率':>9}{'总注':>9}"
          f"{'收益':>9}{'ROI':>9}{'最大回撤/注':>12}")
    flat = evaluate(rows, 0.0, 'flat')
    print(f"{'平注':<8}{'-':>6}{flat['n']:>7}{flat['hit_rate'] * 100:>8.1f}%"
          f"{flat['stake']:>9.0f}{flat['return']:>9.1f}{flat['roi'] * 100:>8.1f}%"
          f"{flat['mdd']:>12.2f}")
    for a in alphas:
        st = evaluate(rows, a, 'kelly')
        roi = f"{st['roi'] * 100:>8.1f}%" if st['n'] else f"{'-':>9}"
        hit_text = f"{st['hit_rate'] * 100:>8.1f}%" if st['n'] else f"{'-':>9}"
        return_text = f"{st['return'] * 100:>8.1f}%" if st['n'] else f"{'-':>9}"
        mdd_text = f"{st['mdd']:>12.2f}" if st['n'] else f"{'-':>12}"
        print(f"{'1/4Kelly':<8}{a:>6.2f}{st['n']:>7}{hit_text}"
              f"{st['stake'] * 100:>8.1f}%{return_text}{roi}{mdd_text}")

    out = os.path.join(os.environ.get('TEMP', '.'), 'shadow_kelly.csv')
    with open(out, 'w', encoding='utf-8') as f:
        f.write('date,key,market,dir,p,odds,hit,edge,alpha0.5_stake\n')
        for r in rows:
            p_eff = 0.5 * r['p'] + 0.5 / r['odds']
            f.write(f"{r['date']},{r['key']},{r['market']},{r['dir']},{r['p']:.4f},{r['odds']},"
                    f"{int(r['hit'])},{r['p'] * r['odds'] - 1:+.4f},"
                    f"{kelly_stake(p_eff, r['odds']):.4f}\n")
    print(f'\n逐场明细: {out}')


if __name__ == '__main__':
    main()

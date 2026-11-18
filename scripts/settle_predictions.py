#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""settle_predictions.py — 预测快照自动结算

扫 predictions/pred_snapshots.db 的待结算行 (match_date 早于今天且无比分),
按比赛日批次调 data.sporttery.fetch_match_results 取比分, 回填
home_score/away_score/settled_at/hit/actual 并补齐历史库关联 (history_match_id)。

HAFU (半全场) 判定额外需要半场比分, 由 parse_result 透传; 半场缺失则该市场
hit/actual 保持 NULL (不估算)。同编号跨周并存, 按 (场次, 比赛日) 分组结算。

幂等: 只结算尚未结算的行, 重复跑不会重复写。
只写 predictions/pred_snapshots.db, 其它一律只读。

用法:
  python scripts/settle_predictions.py                 # 最近 14 天
  python scripts/settle_predictions.py --days 30       # 最近 30 天
  python scripts/settle_predictions.py --dry-run       # 只打印, 不写库
"""
import argparse
import os
import sys
from datetime import datetime, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from data.pred_log import link_history, settle, unsettled  # noqa: E402
from data.sporttery import fetch_match_results, parse_result  # noqa: E402


def _group(rows):
    """待结算行 -> {(match_key, match_date): {'match_key', 'match_date', 'home', 'away', 'markets'}}

    同编号跨周会并存多行, 必须按 (场次, 比赛日) 分组, 否则结算会串周。
    """
    matches = {}
    for r in rows:
        key = r.get('match_key')
        if not key:
            continue
        md = r.get('match_date') or ''
        m = matches.setdefault((key, md), {
            'match_key': key, 'match_date': md,
            'home': r.get('home') or '', 'away': r.get('away') or '',
            'markets': [],
        })
        m['markets'].append(r.get('market'))
    return matches


def _scores(raw):
    """赛果原始数据 -> (home_score, away_score, half_home, half_away)

    半场比分仅半全场 (HAFU) 判定需要; 缺失返回 None (不估算)。
    """
    try:
        r = parse_result(raw)
    except Exception:
        return None, None, None, None
    if not r.get('data_available', True):
        return None, None, None, None
    hs, as_ = r.get('home_score'), r.get('away_score')
    if hs is None or as_ is None:
        return None, None, None, None
    return hs, as_, r.get('half_home'), r.get('half_away')


def main():
    ap = argparse.ArgumentParser(description='预测快照自动结算')
    ap.add_argument('--days', type=int, default=14, help='只处理最近 N 天 (默认 14)')
    ap.add_argument('--dry-run', action='store_true', help='只打印, 不写库')
    args = ap.parse_args()

    today = datetime.now().date()
    cutoff = (today - timedelta(days=max(1, args.days))).strftime('%Y-%m-%d')

    rows = unsettled()
    if not rows:
        print("=== 预测快照结算 ===")
        print("待结算: 0 行 / 0 场")
        print("已结算 0 场 / 跳过 0 场 / 失败 0 场")
        return

    in_window = [r for r in rows if (r.get('match_date') or '') >= cutoff]
    stale = len(rows) - len(in_window)
    matches = _group(in_window)
    print("=== 预测快照结算 ===")
    print(f"待结算: {len(in_window)} 行 / {len(matches)} 场"
          f"{f' (另有 {stale} 行超出 {args.days} 天窗口未处理)' if stale else ''}")
    if args.dry_run:
        print("[dry-run] 只打印, 不写库")

    results = {}
    if matches:
        date_range = (min(m['match_date'] for m in matches.values() if m['match_date']),
                      today.strftime('%Y-%m-%d'))
        try:
            results = fetch_match_results(date_range)
        except Exception as e:
            print(f"  [结算] 赛果获取失败({e}), 本轮全部跳过")

    n_ok = n_skip = n_fail = 0
    for k in sorted(matches, key=lambda x: (matches[x]['match_date'], x[0])):
        m = matches[k]
        key = m['match_key']
        raw = results.get(key)
        if raw is None:
            n_skip += 1
            print(f"  跳过 {key}({m['match_date']}) {m['home']} vs {m['away']}: 赛果未匹配")
            continue
        # 同一编号跨周会重复出现, 日期不一致视为未匹配 (避免错配比分)
        api_date = str(raw.get('matchDate') or '')
        if api_date and m['match_date'] and api_date != m['match_date']:
            n_skip += 1
            print(f"  跳过 {key}({m['match_date']}) {m['home']} vs {m['away']}: "
                  f"比赛日不符(≠{api_date})")
            continue
        hs, as_, hh, ha = _scores(raw)
        if hs is None:
            n_skip += 1
            print(f"  跳过 {key}({m['match_date']}) {m['home']} vs {m['away']}: 比分未取到")
            continue
        if args.dry_run:
            n_ok += 1
            print(f"  [dry-run] {key}({m['match_date']}) {m['home']} {hs}-{as_} {m['away']} "
                  f"-> 待结算 {', '.join(sorted(x for x in m['markets'] if x))}")
            continue
        try:
            n = settle(key, hs, as_, half_home=hh, half_away=ha,
                       match_date=m['match_date'] or None)
        except Exception as e:
            n_fail += 1
            print(f"  失败 {key}({m['match_date']}): {e}")
            continue
        if n:
            n_ok += 1
            print(f"  已结算 {key}({m['match_date']}) {m['home']} {hs}-{as_} {m['away']} ({n} 行)")
        else:
            n_fail += 1
            print(f"  失败 {key}({m['match_date']}): 无待结算行 (可能已结算)")

    if args.dry_run:
        print(f"dry-run 预演 {n_ok} 场 / 跳过 {n_skip} 场 / 失败 {n_fail} 场")
    else:
        n_link = link_history()
        if n_link:
            print(f"  补齐历史库关联 {n_link} 场")
        print(f"已结算 {n_ok} 场 / 跳过 {n_skip} 场 / 失败 {n_fail} 场")


if __name__ == '__main__':
    main()

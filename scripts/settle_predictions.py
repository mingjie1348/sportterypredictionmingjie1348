#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""settle_predictions.py — 预测快照自动结算

扫 predictions/pred_snapshots.db 的待结算行 (未回填比分),
按比赛日批次调 data.sporttery.fetch_match_results 取比分, 回填
home_score/away_score/settled_at/hit/actual 并补齐历史库关联 (history_match_id)。

HAFU (半全场) 判定额外需要半场比分, 由 parse_result 透传; 半场缺失则该市场
hit/actual 保持 NULL (不估算)。同编号跨周并存, 按 (场次, 比赛日) 分组结算。

幂等: 只结算尚未结算的行, 重复跑不会重复写。
只写 predictions/pred_snapshots.db, 其它一律只读。

失败口径 (不得静默跳过):
  - 赛果源异常 → 整批记 failed 并打印原因;
  - 分组有 pending 行但 settle 更新 0 行 / 行数不符 → 记 failed;
  - 结算成功但 hit 仍为 NULL 的行 → 记入 undecidable 并说明原因 (不猜结果)。

用法:
  python scripts/settle_predictions.py                 # 最近 14 天
  python scripts/settle_predictions.py --days 30       # 最近 30 天
  python scripts/settle_predictions.py --dry-run       # 只打印, 不写库
  python scripts/settle_predictions.py --include-today # 连同今天 (验证流程用)
"""
import argparse
import os
import sqlite3
import sys
from datetime import datetime, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from data.pred_log import db_path, link_history, settle, unsettled  # noqa: E402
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


def _undecidable(match_key, match_date):
    """已结算但 hit 仍为 NULL 的行 [(market, pick)] + 原因 (只读)"""
    out = []
    try:
        conn = sqlite3.connect(f'file:{db_path()}?mode=ro', uri=True)
        try:
            rows = conn.execute(
                "SELECT market, pick FROM pred_snapshots "
                "WHERE match_key=? AND match_date IS ? AND settled_at IS NOT NULL "
                "AND hit IS NULL", (str(match_key), match_date or None)).fetchall()
        finally:
            conn.close()
    except Exception as e:
        return [('?', None, f'不可判定行查询失败: {e}')]
    for market, pick in rows:
        if market == 'HAFU':
            reason = '半场比分缺失'
        elif market.startswith('HHAD'):
            reason = '让球盘口或主推方向缺失'
        else:
            reason = '主推方向缺失'
        out.append((market, pick, reason))
    return out


def settle_pending(days=14, dry_run=False, include_today=False, verbose=True):
    """结算当前可结算快照行, 返回结构化摘要 (供验证流程复用)

    返回 dict:
      pending_rows/pending_matches/out_of_window_rows
      settled_rows/settled_matches
      skipped_matches/skipped_rows/skip_reasons/skips
      failed_matches/failures
      undecidable_rows/undecidable
      fetch_error (赛果源异常信息, 无则 None)
      dry_run
    """
    today = datetime.now().date()
    cutoff = (today - timedelta(days=max(1, days))).strftime('%Y-%m-%d')

    rows = unsettled(include_today=include_today)
    summary = {
        'dry_run': bool(dry_run), 'days': days, 'include_today': bool(include_today),
        'pending_rows': 0, 'pending_matches': 0, 'out_of_window_rows': 0,
        'settled_rows': 0, 'settled_matches': 0,
        'skipped_matches': 0, 'skipped_rows': 0, 'skip_reasons': {}, 'skips': [],
        'failed_matches': 0, 'failures': [],
        'undecidable_rows': 0, 'undecidable': [],
        'fetch_error': None, 'linked': 0,
    }
    if not rows:
        if verbose:
            print("=== 预测快照结算 ===")
            print("待结算: 0 行 / 0 场")
        summary['done'] = True
        return summary

    in_window = [r for r in rows if (r.get('match_date') or '') >= cutoff]
    matches = _group(in_window)
    summary['pending_rows'] = len(in_window)
    summary['pending_matches'] = len(matches)
    summary['out_of_window_rows'] = len(rows) - len(in_window)

    if verbose:
        print("=== 预测快照结算 ===")
        stale = summary['out_of_window_rows']
        print(f"待结算: {len(in_window)} 行 / {len(matches)} 场"
              f"{f' (另有 {stale} 行超出 {days} 天窗口未处理)' if stale else ''}")
        if dry_run:
            print("[dry-run] 只打印, 不写库")

    results = {}
    if matches:
        date_range = (min(m['match_date'] for m in matches.values() if m['match_date']),
                      today.strftime('%Y-%m-%d'))
        try:
            results = fetch_match_results(date_range)
        except Exception as e:
            msg = f"赛果获取失败: {e}"
            summary['fetch_error'] = msg
            summary['failed_matches'] = len(matches)
            summary['failures'].append(f"{msg} (本轮 {len(matches)} 场全部未结算)")
            if verbose:
                print(f"  ✗ {msg}, 本轮 {len(matches)} 场全部记失败 (未静默跳过)")
            return summary

    def _skip(m, reason):
        n = len([x for x in m['markets'] if x])
        summary['skipped_matches'] += 1
        summary['skipped_rows'] += n
        summary['skip_reasons'][reason] = summary['skip_reasons'].get(reason, 0) + 1
        detail = (f"跳过 {m['match_key']}({m['match_date']}) "
                  f"{m['home']} vs {m['away']}: {reason}")
        summary['skips'].append(detail)
        if verbose:
            print(f"  {detail}")

    def _fail(m, reason):
        summary['failed_matches'] += 1
        detail = (f"失败 {m['match_key']}({m['match_date']}) "
                  f"{m['home']} vs {m['away']}: {reason}")
        summary['failures'].append(detail)
        if verbose:
            print(f"  ✗ {detail}")

    for k in sorted(matches, key=lambda x: (matches[x]['match_date'], x[0])):
        m = matches[k]
        key = m['match_key']
        raw = results.get(key)
        if raw is None:
            _skip(m, '赛果未匹配')
            continue
        # 同一编号跨周会重复出现, 日期不一致视为未匹配 (避免错配比分)
        api_date = str(raw.get('matchDate') or '')
        if api_date and m['match_date'] and api_date != m['match_date']:
            _skip(m, f"比赛日不符(≠{api_date})")
            continue
        hs, as_, hh, ha = _scores(raw)
        if hs is None:
            _skip(m, '比分未取到')
            continue
        expected = len([x for x in m['markets'] if x])
        if dry_run:
            summary['settled_matches'] += 1
            summary['settled_rows'] += expected
            if verbose:
                print(f"  [dry-run] {key}({m['match_date']}) {m['home']} {hs}-{as_} "
                      f"{m['away']} -> 待结算 {', '.join(sorted(x for x in m['markets'] if x))}")
            continue
        try:
            n = settle(key, hs, as_, half_home=hh, half_away=ha,
                       match_date=m['match_date'] or None)
        except Exception as e:
            _fail(m, f'settle 异常: {e}')
            continue
        if not n:
            _fail(m, '有 pending 行但更新 0 行 (已结算或写入失败)')
            continue
        if n != expected:
            _fail(m, f'行数不符: 预期 {expected} 行, 实际更新 {n} 行')
        summary['settled_matches'] += 1
        summary['settled_rows'] += n
        if verbose:
            print(f"  已结算 {key}({m['match_date']}) {m['home']} {hs}-{as_} {m['away']} ({n} 行)")
        for market, pick, reason in _undecidable(key, m['match_date']):
            summary['undecidable_rows'] += 1
            summary['undecidable'].append(
                {'match_key': key, 'match_date': m['match_date'], 'market': market,
                 'pick': pick, 'reason': reason})
            if verbose:
                print(f"    · 不可判定 {market} 主推={pick}: {reason} (hit=NULL, 不猜)")

    if not dry_run:
        summary['linked'] = link_history()
        if summary['linked'] and verbose:
            print(f"  补齐历史库关联 {summary['linked']} 场")

    if verbose:
        verb = '预演' if dry_run else '已结算'
        print(f"{verb} {summary['settled_matches']} 场 / {summary['settled_rows']} 行; "
              f"跳过 {summary['skipped_matches']} 场 / {summary['skipped_rows']} 行; "
              f"失败 {summary['failed_matches']} 场; "
              f"不可判定 {summary['undecidable_rows']} 行")
        if summary['skip_reasons']:
            print("  跳过原因: " + '; '.join(
                f"{r}×{c}" for r, c in sorted(summary['skip_reasons'].items())))
        if summary['failures']:
            print(f"  ✗ 失败明细 ({len(summary['failures'])}):")
            for f in summary['failures']:
                print(f"    - {f}")
    summary['done'] = True
    return summary


def main():
    ap = argparse.ArgumentParser(description='预测快照自动结算')
    ap.add_argument('--days', type=int, default=14, help='只处理最近 N 天 (默认 14)')
    ap.add_argument('--dry-run', action='store_true', help='只打印, 不写库')
    ap.add_argument('--include-today', action='store_true',
                    help='连同今天的行一起结算 (验证流程用)')
    args = ap.parse_args()

    s = settle_pending(days=args.days, dry_run=args.dry_run,
                       include_today=args.include_today)
    if s['failures'] or s['fetch_error']:
        sys.exit(1)


if __name__ == '__main__':
    main()

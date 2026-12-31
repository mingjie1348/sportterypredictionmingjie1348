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
import re
import sqlite3
import sys
from datetime import datetime, timedelta
from difflib import SequenceMatcher

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from data.pred_log import db_path, link_history, settle, settle_void, unsettled  # noqa: E402
from data.sporttery import fetch_match_results, parse_result  # noqa: E402


_DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')


def _valid_match_date(value):
    """match_date 必须是合法 YYYY-MM-DD (空/非法返回 False, 不进入窗口比较)。"""
    if not isinstance(value, str) or not _DATE_RE.match(value):
        return False
    try:
        datetime.strptime(value, '%Y-%m-%d')
    except ValueError:
        return False
    return True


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


HIST_DB = os.path.join(ROOT, 'predictions', 'historical_odds.db')


def _team_compatible(pred_name, db_name):
    """预测队名与历史库队名是否兼容 (简写/全称/近似), 用于防止错配比分。"""
    a = (pred_name or '').strip().replace(' ', '')
    b = (db_name or '').strip().replace(' ', '')
    if not a or not b:
        return True
    if a in b or b in a:
        return True
    return SequenceMatcher(None, a, b).ratio() >= 0.6


def _load_historical_scores(dates):
    """从 historical_odds.db 读取指定比赛日赛果。

    返回 {(match_date, sp_match_num): (hs, as_, half_home, half_away, home, away)}。
    实时赛果源按 matchNumStr 只保留最新一场, 同编号跨周时旧批次会被「比赛日不符」拒绝;
    历史库按 (比赛日, 场次) 精确取, 作为回退补偿。读不到/结构不符返回 {}。
    """
    out = {}
    if not dates or not os.path.exists(HIST_DB):
        return out
    try:
        conn = sqlite3.connect(f'file:{HIST_DB}?mode=ro', uri=True)
        try:
            marks = ','.join('?' for _ in dates)
            rows = conn.execute(
                "SELECT match_date, sp_match_num, home_team, away_team, "
                "home_score, away_score, half_home_score, half_away_score "
                f"FROM historical_matches WHERE match_date IN ({marks})",
                tuple(dates)).fetchall()
        finally:
            conn.close()
    except Exception:
        return out
    for md, num, home, away, hs, as_, hh, ha in rows:
        if not md or not num or hs is None or as_ is None:
            continue
        try:
            out[(str(md), str(num))] = (int(hs), int(as_), hh, ha, home, away)
        except (TypeError, ValueError):
            continue
    return out


_VOID_MARKS = ('无效', '取消', '延期', '推迟')


def _void_marker(raw):
    """赛果为无效/取消/延期等无比分场次时返回标记文本, 否则 None。"""
    try:
        r = parse_result(raw)
    except Exception:
        return None
    if r.get('data_available'):
        return None
    s = str(raw.get('sectionsNo999') or '').strip()
    if s and ':' not in s and any(k in s for k in _VOID_MARKS):
        return s
    return None


def _undecidable(match_key, match_date):
    """已结算但 hit 仍为 NULL 的行 [(market, pick)] + 原因 (只读)"""
    out = []
    try:
        conn = sqlite3.connect(f'file:{db_path()}?mode=ro', uri=True)
        try:
            rows = conn.execute(
                "SELECT market, pick, actual FROM pred_snapshots "
                "WHERE match_key=? AND match_date IS ? AND settled_at IS NOT NULL "
                "AND hit IS NULL", (str(match_key), match_date or None)).fetchall()
        finally:
            conn.close()
    except Exception as e:
        return [('?', None, f'不可判定行查询失败: {e}')]
    for market, pick, actual in rows:
        if market in ('HAD', 'HAD_MODELDIR') and str(pick or '').strip() in ('未开盘', '无预测', '无', ''):
            reason = '主推未开盘/无预测'
        elif market == 'HAFU':
            reason = '半场比分缺失'
        elif actual and any(k in str(actual) for k in _VOID_MARKS):
            reason = f'赛果{actual}'
        elif market.startswith('HHAD'):
            reason = '让球盘口或主推方向缺失'
        else:
            reason = '主推方向缺失'
        out.append((market, pick, reason))
    return out


def settle_pending(days=14, dry_run=False, include_today=False, verbose=True):
    """结算当前可结算快照行, 返回结构化摘要 (供验证流程复用)

    days: 只处理最近 N 天; 0 (或负数) = 不限窗口, 处理全部积压。
          窗口外的 pending 行不再静默丢弃: 计入 out_of_window_rows/backlog 并告警。
    返回 dict:
      pending_rows/pending_matches/out_of_window_rows/backlog
      invalid_match_date_rows/invalid_match_date_samples
      settled_rows/settled_matches
      skipped_matches/skipped_rows/skip_reasons/skips
      failed_matches/failures
      undecidable_rows/undecidable
      fetch_error (赛果源异常信息, 无则 None)
      dry_run
    """
    today = datetime.now().date()
    days = int(days or 0)
    unlimited = days <= 0
    cutoff = '' if unlimited else (today - timedelta(days=days)).strftime('%Y-%m-%d')

    rows = unsettled(include_today=include_today)
    summary = {
        'dry_run': bool(dry_run), 'days': days, 'unlimited': unlimited,
        'include_today': bool(include_today),
        'pending_rows': 0, 'pending_matches': 0, 'out_of_window_rows': 0,
        'backlog': {'rows': 0, 'matches': 0, 'by_date': {}, 'oldest': None},
        'invalid_match_date_rows': 0, 'invalid_match_date_samples': [],
        'void_matches': 0, 'void_rows': 0,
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

    # match_date 非法/为空的行单独列出 (不参与窗口比较, 也不伪装成「超窗」)
    valid_rows = []
    invalid_rows = []
    for r in rows:
        if _valid_match_date(r.get('match_date')):
            valid_rows.append(r)
        else:
            invalid_rows.append(r)
    if invalid_rows:
        bad_dates = {}
        for r in invalid_rows:
            k = str(r.get('match_date'))
            bad_dates[k] = bad_dates.get(k, 0) + 1
        summary['invalid_match_date_rows'] = len(invalid_rows)
        summary['invalid_match_date_samples'] = [
            {'match_key': r.get('match_key'), 'match_date': r.get('match_date'),
             'market': r.get('market')} for r in invalid_rows[:10]]
        if verbose:
            print(f"  ⚠️ {len(invalid_rows)} 行 match_date 缺失/非法, 无法结算 (不静默): "
                  + ', '.join(f"{k!r}×{v}" for k, v in sorted(bad_dates.items())[:5]))

    if unlimited:
        in_window = valid_rows
        out_rows = []
    else:
        in_window = [r for r in valid_rows if r['match_date'] >= cutoff]
        out_rows = [r for r in valid_rows if r['match_date'] < cutoff]
    matches = _group(in_window)
    summary['pending_rows'] = len(in_window)
    summary['pending_matches'] = len(matches)
    summary['out_of_window_rows'] = len(out_rows)
    if out_rows:
        by_date = {}
        for r in out_rows:
            by_date[r['match_date']] = by_date.get(r['match_date'], 0) + 1
        summary['backlog'] = {
            'rows': len(out_rows), 'matches': len(_group(out_rows)),
            'by_date': dict(sorted(by_date.items())),
            'oldest': min(by_date),
        }

    if verbose:
        print("=== 预测快照结算 ===")
        print(f"待结算: {len(in_window)} 行 / {len(matches)} 场"
              f"{' (不限窗口)' if unlimited else f' (最近 {days} 天)'}")
        if out_rows:
            b = summary['backlog']
            print(f"  ⚠️ 积压: {b['rows']} 行 / {b['matches']} 场超出 {days} 天窗口未处理 "
                  f"(最早 {b['oldest']}, 按日期 {b['by_date']}); 用 --days 0 可全量结算")
        if dry_run:
            print("[dry-run] 只打印, 不写库")

    results = {}
    dates = sorted({m['match_date'] for m in matches.values() if m['match_date']})
    hist_map = _load_historical_scores(dates)
    if matches:
        date_range = (dates[0], today.strftime('%Y-%m-%d'))
        try:
            results = fetch_match_results(date_range)
        except Exception as e:
            msg = f"赛果获取失败: {e}"
            summary['fetch_error'] = msg
            if verbose:
                print(f"  ✗ {msg} (先尝试历史库补偿, 未覆盖的场次记失败)")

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

    live_by_date = {}

    def _live_for_date(md):
        """按单日精确拉取实时赛果 (解决合并查询按 matchNumStr 覆盖跨周同编号场次)。"""
        if md not in live_by_date:
            try:
                live_by_date[md] = fetch_match_results((md, md))
            except Exception:
                live_by_date[md] = {}
        return live_by_date[md]

    for k in sorted(matches, key=lambda x: (matches[x]['match_date'], x[0])):
        m = matches[k]
        key = m['match_key']
        md = m['match_date']
        raw = results.get(key)
        live_date = str(raw.get('matchDate') or '').strip() if raw else ''
        if raw is None or live_date != md:
            raw_day = _live_for_date(md).get(key)
            if raw_day is not None and str(raw_day.get('matchDate') or '').strip() == md:
                raw, live_date = raw_day, md
        source = None
        hs = as_ = hh = ha = None
        void_marker = None
        if raw is not None and live_date == md:
            hs, as_, hh, ha = _scores(raw)
            if hs is not None:
                source = '实时源'
            else:
                void_marker = _void_marker(raw)
        if source is None and void_marker is None:
            # 实时源同编号跨周只保留最新一场 → 回退历史库按 (比赛日, 场次) 精确取
            hist = hist_map.get((md, key))
            if hist is not None:
                h_hs, h_as, h_hh, h_ha, h_home, h_away = hist
                if (_team_compatible(m['home'], h_home)
                        and _team_compatible(m['away'], h_away)):
                    hs, as_, hh, ha = h_hs, h_as, h_hh, h_ha
                    source = '历史库'
                else:
                    _skip(m, f'历史库球队不符({h_home} vs {h_away})')
                    continue
        if source is None and void_marker is not None:
            expected = len([x for x in m['markets'] if x])
            if dry_run:
                summary['void_matches'] += 1
                summary['void_rows'] += expected
                if verbose:
                    print(f"  [dry-run] {key}({md}) {m['home']} vs {m['away']}: "
                          f"赛果{void_marker} -> 标记无效 ({expected} 行, hit=NULL)")
                continue
            try:
                vn = settle_void(key, md, reason=void_marker)
            except Exception as e:
                _fail(m, f'无效场次标记失败: {e}')
                continue
            if not vn:
                _fail(m, '无效场次但更新 0 行 (已被结算)')
                continue
            summary['void_matches'] += 1
            summary['void_rows'] += vn
            if verbose:
                print(f"  无效场次 {key}({md}) {m['home']} vs {m['away']}: "
                      f"已标记 {vn} 行 (actual={void_marker}, hit=NULL)")
            continue
        if source is None:
            if summary.get('fetch_error'):
                _fail(m, f"赛果获取失败: {summary['fetch_error']}")
            elif raw is None:
                _skip(m, '赛果未匹配')
            elif not live_date:
                _skip(m, '赛果缺少比赛日(拒绝匹配)')
            elif live_date != md:
                _skip(m, f"比赛日不符(≠{live_date})")
            else:
                _skip(m, '比分未取到')
            continue
        expected = len([x for x in m['markets'] if x])
        if dry_run:
            summary['settled_matches'] += 1
            summary['settled_rows'] += expected
            if verbose:
                print(f"  [dry-run] {key}({m['match_date']}) {m['home']} {hs}-{as_} "
                      f"{m['away']} [{source}] -> 待结算 "
                      f"{', '.join(sorted(x for x in m['markets'] if x))}")
            continue
        try:
            n = settle(key, hs, as_, half_home=hh, half_away=ha,
                       match_date=m['match_date'] or None,
                       expected=expected, strict=True)
        except Exception as e:
            _fail(m, f'settle 失败/已回滚: {e}')
            continue
        if not n:
            _fail(m, '有 pending 行但更新 0 行 (已被结算或条件不匹配)')
            continue
        summary['settled_matches'] += 1
        summary['settled_rows'] += n
        if verbose:
            print(f"  已结算 {key}({m['match_date']}) {m['home']} {hs}-{as_} "
                  f"{m['away']} ({n} 行, {source})")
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
              f"不可判定 {summary['undecidable_rows']} 行"
              + (f"; 无效场次 {summary['void_matches']} 场 / {summary['void_rows']} 行"
                 if summary.get('void_matches') else ''))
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
    ap.add_argument('--days', type=int, default=14,
                    help='只处理最近 N 天 (默认 14; 0=不限窗口, 处理全部积压)')
    ap.add_argument('--dry-run', action='store_true', help='只打印, 不写库')
    ap.add_argument('--include-today', action='store_true',
                    help='连同今天的行一起结算 (验证流程用)')
    ap.add_argument('--fail-on-backlog', action='store_true',
                    help='存在超窗积压或非法日期行时以退出码 2 结束 (供定时任务告警)')
    args = ap.parse_args()

    s = settle_pending(days=args.days, dry_run=args.dry_run,
                       include_today=args.include_today)
    if s['failures'] or s['fetch_error']:
        sys.exit(1)
    if args.fail_on_backlog and (s.get('out_of_window_rows')
                                 or s.get('invalid_match_date_rows')):
        sys.exit(2)


if __name__ == '__main__':
    main()

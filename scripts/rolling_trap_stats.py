#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""HHAD 陷阱文案的滚动实测 (只读, 不改生产文案)

现状: engine/cross_market._hhad_trap_note 里写死"深盘穿盘率仅36%"与"该侧EV-18%"。
本脚本从 historical_odds.db 取每场最终 HHAD 赔率+盘口+赛果, 实测:
  - 深盘 (|让球|≥2): 让球侧穿盘率 (需净胜 > |让球|)
  - 让胜 (让球≤-1): 命中率与 EV = mean(赔率×命中 - 1)
  - 让负 (受让≥+1): 同上
输出滚动窗口 (默认最近 500 场) 与全量对照; 样本 <--min-n 只记录, 不替换文案。
不写 DB、不写 JSON、不触碰生产路径。

用法:
  python scripts/rolling_trap_stats.py
  python scripts/rolling_trap_stats.py --window 200 --json
"""
import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from storage.json_store import atomic_write_json  # noqa: E402

WORKSPACE = os.environ.get('SPORTTERY_WORKSPACE') or ROOT
DB_PATH = os.path.join(WORKSPACE, 'predictions', 'historical_odds.db')
TRAP_JSON = os.path.join(WORKSPACE, 'predictions', 'trap_stats.json')


def _goal_line(raw):
    if raw is None:
        return None
    try:
        return float(str(raw).replace('+', ''))
    except (TypeError, ValueError):
        return None


def _wilson(k, n, z=1.96):
    if n <= 0:
        return None
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5) / d
    return [round(max(0.0, c - h), 4), round(min(1.0, c + h), 4)]


def deep_stats(rows):
    part = [r for r in rows if abs(r['gl']) >= 2]
    cover = 0
    for r in part:
        margin = r['home'] - r['away']
        side = margin if r['gl'] < 0 else -margin
        cover += 1 if side > abs(r['gl']) else 0
    n = len(part)
    return {'n': n, 'cover': round(cover / n, 4) if n else None,
            'ci': _wilson(cover, n)}


def side_stats(rows, side):
    if side == 'let_win':
        part = [r for r in rows if r['gl'] <= -1]
        pick = lambda r: r['gl'] < 0 and (r['home'] - r['away']) > abs(r['gl'])
        odds = lambda r: r['h']
    else:
        part = [r for r in rows if r['gl'] >= 1]
        pick = lambda r: (r['away'] - r['home']) > abs(r['gl'])
        odds = lambda r: r['a']
    n = len(part)
    if n == 0:
        return {'n': 0, 'hit': None, 'ev': None, 'odds': None, 'ci': None}
    wins = sum(1 for r in part if pick(r))
    ev = sum(odds(r) * (1 if pick(r) else 0) - 1 for r in part) / n
    mean_odds = sum(odds(r) for r in part) / n
    return {'n': n, 'hit': round(wins / n, 4), 'ev': round(ev, 4),
            'odds': round(mean_odds, 3), 'ci': _wilson(wins, n)}


def _load(conn):
    sql = '''
    WITH latest AS (
      SELECT match_db_id, h, d, a, goal_line,
             ROW_NUMBER() OVER (PARTITION BY match_db_id
                                ORDER BY update_time DESC, id DESC) rn
      FROM odds_change_history WHERE odds_type='hhad')
    SELECT m.match_date, m.home_score, m.away_score, l.h, l.a, l.goal_line
    FROM latest l JOIN historical_matches m ON m.id = l.match_db_id
    WHERE l.rn = 1 AND m.home_score IS NOT NULL AND m.away_score IS NOT NULL
      AND l.goal_line IS NOT NULL
    ORDER BY m.match_date DESC, m.id DESC
    '''
    rows = []
    try:
        for d, hs, as_, oh, oa, gl in conn.execute(sql):
            g = _goal_line(gl)
            if g is None:
                continue
            rows.append({'date': d, 'home': hs, 'away': as_, 'h': oh, 'a': oa, 'gl': g})
    except sqlite3.OperationalError as exc:
        if 'no such table' in str(exc):
            return []  # 云端无历史赔率库时优雅降级, 不覆盖已有 trap_stats.json
        raise
    return rows


def _report(rows, min_n):
    out = {
        'n': len(rows),
        'range': [rows[-1]['date'], rows[0]['date']] if rows else None,
        'deep': deep_stats(rows),
        'let_win': side_stats(rows, 'let_win'),
        'let_lose': side_stats(rows, 'let_lose'),
    }
    out['verdict'] = []
    d = out['deep']
    if d['n'] < min_n:
        out['verdict'].append(f"深盘 n={d['n']}<{min_n}: 样本不足, 不替换文案")
    else:
        out['verdict'].append(
            f"深盘穿盘率 {d['cover']:.1%} (n={d['n']}, 95%CI {d['ci'][0]:.1%}~{d['ci'][1]:.1%})")
    for key, label in (('let_win', '让胜(让球≤-1)'), ('let_lose', '让负(受让≥+1)')):
        s = out[key]
        if s['n'] < min_n:
            out['verdict'].append(f"{label} n={s['n']}<{min_n}: 样本不足, 不替换文案")
        else:
            out['verdict'].append(
                f"{label} 命中 {s['hit']:.1%} / EV {s['ev']:+.1%} "
                f"(n={s['n']}, 均赔 {s['odds']})")
    return out


def _write_payload(rows, min_n, path):
    """全量统计写入 trap_stats.json, 供入口层注入引擎; 原子替换。"""
    rep = _report(rows, min_n)
    payload = {
        'generated_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'source': os.path.relpath(DB_PATH, WORKSPACE),
        'min_n': min_n,
        'n': rep['n'],
        'range': rep['range'],
        'deep': rep['deep'],
        'let_win': rep['let_win'],
        'let_lose': rep['let_lose'],
        'verdict': rep['verdict'],
    }
    atomic_write_json(path, payload, ensure_ascii=False, indent=1)
    return payload


def main():
    ap = argparse.ArgumentParser(description='HHAD 陷阱文案滚动实测 (默认只读)')
    ap.add_argument('--window', type=int, default=500,
                    help='最近 N 场滚动窗口; <=0 表示全量')
    ap.add_argument('--min-n', type=int, default=100, help='给结论所需最少样本')
    ap.add_argument('--write', action='store_true',
                    help='把全量实测写入 predictions/trap_stats.json (供引擎注入)')
    ap.add_argument('--out', default=TRAP_JSON, help='--write 的输出路径')
    ap.add_argument('--json', action='store_true')
    args = ap.parse_args()

    if not os.path.isfile(DB_PATH):
        if args.json:
            print(json.dumps({'n': 0, 'skipped': True, 'reason': 'no historical odds db'}))
        else:
            print(f'历史赔率库不存在, 保留现有实测结果并跳过: {DB_PATH}')
        return 0
    conn = sqlite3.connect(f'file:{DB_PATH.replace(chr(92), "/")}?mode=ro', uri=True)
    try:
        rows = _load(conn)
    finally:
        conn.close()
    if not rows:
        if args.json:
            print(json.dumps({'n': 0, 'skipped': True, 'reason': 'no odds_change_history rows'}))
        else:
            print('无可用的 HHAD 终盘+赛果行, 保留现有实测结果并跳过')
        return 0
    if args.write:
        payload = _write_payload(rows, args.min_n, args.out)
        if not args.json:
            print(f"已写入 {args.out} (n={payload['n']}, {payload['range'][0]} → "
                  f"{payload['range'][1]}, min_n={payload['min_n']})")
    windows = [('all', rows)]
    if args.window > 0:
        windows.insert(0, (f'last{args.window}', rows[:args.window]))
    results = [dict(label=label, **_report(part, args.min_n)) for label, part in windows]
    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=1))
    else:
        for res in results:
            print(f"\n=== {res['label']} ({res['n']} 场, {res['range'][0]} → {res['range'][1]}) ===")
            for line in res['verdict']:
                print('  ' + line)
    return 0


if __name__ == '__main__':
    sys.exit(main())

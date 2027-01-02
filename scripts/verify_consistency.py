#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""verify_consistency.py — 验证库口径一致性审计 (P1-1/P1-2/P1-3/P0 回归护栏)

只读检查, 不写任何库:
  1. verify_stats 聚合列 vs verify_history 全量明细重算 (verification.stats_recompute)
  2. stats 孤儿行 (stats_only=1 / 无明细) 与有明细无 stats 的日期
  3. (verify_date, match_key) 重复行
  4. pb_hit 与 primary_hit 分歧
  5. had_hit 与 pred_had_dir 占位/非法标签组合
  6. total_goals<0 / actual_tg 异常占位
  7. pred_snapshots: 未开盘已判命中、超窗积压未结算、非法 match_date 未结算、
     无效场次标记 (hit NULL 且 actual=无效场次)
  8. 累计口径: SUM(verify_stats 非孤儿) vs 明细聚合

用法:
  python scripts/verify_consistency.py
  python scripts/verify_consistency.py --json
  python scripts/verify_consistency.py --max-backlog-days 14
退出码: 0 全部通过(可含告警); 1 存在 FAIL。
"""
import argparse
import json
import os
import re
import sys
from datetime import datetime, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from verification.paths import DB_PATH  # noqa: E402
from verification.stats_recompute import (  # noqa: E402
    _AGG_COLUMNS, compute_stats_from_detail,
)
from storage.sqlite import connect_uri

SNAP_DB = os.path.join(ROOT, 'predictions', 'pred_snapshots.db')
DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
VOID_MARKS = ('无效', '取消', '延期', '推迟')


def _ro(path):
    return connect_uri(f'file:{path}?mode=ro')


def _differs(a, b, tol=1e-4):
    if a is None and b is None:
        return False
    if a is None or b is None:
        return True
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(float(a) - float(b)) > tol
    return str(a) != str(b)


def check_stats_detail(conn):
    """1) verify_stats 聚合列 vs 全量明细重算 (排除 stats_only 孤儿行)。"""
    cols = {r[1] for r in conn.execute('PRAGMA table_info(verify_stats)')}
    has_flag = 'stats_only' in cols
    sel = ('SELECT verify_date, ' + ', '.join(_AGG_COLUMNS)
           + (', stats_only' if has_flag else '') + ' FROM verify_stats ORDER BY verify_date')
    cur = conn.execute(sel)
    names = [d[0] for d in cur.description]
    rows = cur.fetchall()
    hcols = [r[1] for r in conn.execute('PRAGMA table_info(verify_history)')]
    mismatches = []
    for r in rows:
        rec = dict(zip(names, r))
        if rec.get('stats_only'):
            continue
        d = rec['verify_date']
        hcur = conn.execute('SELECT * FROM verify_history WHERE verify_date=?', (d,))
        hrows = [dict(zip(hcols, x)) for x in hcur.fetchall()]
        if not hrows:
            mismatches.append({'verify_date': d, 'columns': ['<no detail rows>'],
                               'detail_rows': 0})
            continue
        comp = compute_stats_from_detail(hrows)
        bad = [c for c in _AGG_COLUMNS if _differs(rec.get(c), comp.get(c))]
        if bad:
            mismatches.append({
                'verify_date': d, 'columns': bad,
                'stats': {c: rec.get(c) for c in bad},
                'detail': {c: comp.get(c) for c in bad},
            })
    return mismatches


def run_checks(db_path=DB_PATH, snap_path=SNAP_DB, max_backlog_days=14):
    checks = []

    def add(name, level, detail, data=None):
        checks.append({'check': name, 'level': level, 'detail': detail,
                       'data': data or {}})

    conn = _ro(db_path)
    try:
        # 1) 聚合列 vs 明细
        mism = check_stats_detail(conn)
        add('stats_vs_detail', 'FAIL' if mism else 'OK',
            f'{len(mism)} 个日期 stats 聚合与明细不一致' if mism else '全部一致',
            {'mismatches': mism[:20], 'count': len(mism)})

        # 2) 孤儿行 / 缺 stats 日期 / 重复行
        cols = {r[1] for r in conn.execute('PRAGMA table_info(verify_stats)')}
        orphan = [r[0] for r in conn.execute(
            'SELECT verify_date FROM verify_stats WHERE verify_date NOT IN '
            '(SELECT DISTINCT verify_date FROM verify_history WHERE verify_date IS NOT NULL) '
            'ORDER BY 1')]
        flagged = []
        if 'stats_only' in cols:
            flagged = [r[0] for r in conn.execute(
                'SELECT verify_date FROM verify_stats WHERE COALESCE(stats_only,0)=1 ORDER BY 1')]
        add('stats_only_dates', 'WARN' if orphan else 'OK',
            f'无明细的孤儿 stats 日期: {orphan}' if orphan else '无孤儿 stats 行',
            {'orphan': orphan, 'flagged': flagged})
        no_stats = [r[0] for r in conn.execute(
            'SELECT DISTINCT verify_date FROM verify_history WHERE verify_date IS NOT NULL '
            'AND verify_date NOT IN (SELECT verify_date FROM verify_stats) ORDER BY 1')]
        add('detail_without_stats', 'FAIL' if no_stats else 'OK',
            f'有明细但缺 stats 的日期: {no_stats}' if no_stats else '无', {'dates': no_stats})
        dups = conn.execute(
            'SELECT verify_date, match_key, COUNT(*) n FROM verify_history '
            'GROUP BY 1,2 HAVING n>1').fetchall()
        add('duplicate_history_keys', 'FAIL' if dups else 'OK',
            f'(verify_date, match_key) 重复 {len(dups)} 组' if dups else '无重复',
            {'dups': [list(x) for x in dups[:20]]})

        # 3) pb_hit vs primary_hit
        pb = conn.execute(
            'SELECT COUNT(*) FROM verify_history WHERE pb_hit IS NOT NULL '
            'AND primary_hit IS NOT NULL AND pb_hit <> primary_hit').fetchone()[0]
        add('pb_vs_primary_hit', 'FAIL' if pb else 'OK',
            f'pb_hit 与 primary_hit 分歧 {pb} 行' if pb else '两口径一致',
            {'count': pb})

        # 4) had_hit 与占位/非法标签
        bad_had = conn.execute(
            "SELECT COUNT(*) FROM verify_history WHERE had_hit IS NOT NULL AND "
            "(pred_had_dir IS NULL OR pred_had_dir IN ('','未开盘','无预测','无','待定'))"
        ).fetchone()[0]
        add('had_hit_with_unopened_pick', 'FAIL' if bad_had else 'OK',
            f'{bad_had} 行占位/无方向被写入 had_hit' if bad_had else '无占位被误判',
            {'count': bad_had})

        # 5) 总进球占位
        bad_tg = conn.execute(
            "SELECT COUNT(*) FROM verify_history WHERE total_goals < 0 "
            "OR actual_tg IN ('-1','')").fetchone()[0]
        add('total_goals_invalid', 'FAIL' if bad_tg else 'OK',
            f'{bad_tg} 行 total_goals/actual_tg 非法' if bad_tg else '无非法总进球',
            {'count': bad_tg})

        # 6) 累计口径: SUM(stats) vs 明细
        where = ' WHERE COALESCE(stats_only,0)=0' if 'stats_only' in cols else ''
        srow = conn.execute(
            'SELECT COALESCE(SUM(total),0), COALESCE(SUM(had_hits),0), '
            'COALESCE(SUM(hhad_hits),0), COALESCE(SUM(hf_hits),0) FROM verify_stats' + where
        ).fetchone()
        drow = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(had_hit),0), COALESCE(SUM(hhad_hit),0), "
            "COALESCE(SUM(hf_hit),0) FROM verify_history WHERE verify_date IS NOT NULL"
        ).fetchone()
        agg_ok = tuple(srow) == tuple(drow)
        add('agg_totals', 'FAIL' if not agg_ok else 'OK',
            f'stats合计={tuple(srow)} 明细合计={tuple(drow)}' if not agg_ok
            else f'stats合计=明细合计={tuple(drow)}',
            {'stats': list(srow), 'detail': list(drow)})
    finally:
        conn.close()

    # 7) pred_snapshots 检查
    if not os.path.exists(snap_path):
        add('snapshots_db', 'WARN', f'不存在: {snap_path}')
    else:
        sc = _ro(snap_path)
        try:
            unopened = sc.execute(
                "SELECT COUNT(*) FROM pred_snapshots WHERE pick='未开盘' AND hit IS NOT NULL"
            ).fetchone()[0]
            add('snapshot_unopened_hit', 'FAIL' if unopened else 'OK',
                f'未开盘仍被判命中 {unopened} 行' if unopened else '无未开盘误判',
                {'count': unopened})

            cutoff = (datetime.now().date() - timedelta(days=max_backlog_days)).strftime('%Y-%m-%d')
            old_rows = sc.execute(
                'SELECT match_date, COUNT(*) FROM pred_snapshots '
                'WHERE settled_at IS NULL AND home_score IS NULL AND match_date < ? '
                'AND match_date GLOB \'[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]\' '
                'GROUP BY 1 ORDER BY 1', (cutoff,)).fetchall()
            n_old = sum(x[1] for x in old_rows)
            add('snapshot_backlog', 'FAIL' if n_old else 'OK',
                f'超窗未结算积压 {n_old} 行 ({dict(old_rows)})' if n_old
                else f'超过 {max_backlog_days} 天的积压为 0',
                {'rows': n_old, 'by_date': dict(old_rows)})

            pend = sc.execute(
                'SELECT match_date, COUNT(*) FROM pred_snapshots WHERE settled_at IS NULL '
                'GROUP BY 1').fetchall()
            invalid_dates = [{'match_date': md, 'rows': n} for md, n in pend
                             if not (isinstance(md, str) and DATE_RE.match(md or ''))]
            add('snapshot_invalid_dates', 'FAIL' if invalid_dates else 'OK',
                f'未结算行 match_date 非法/缺失: {invalid_dates}' if invalid_dates else '无',
                {'invalid': invalid_dates})

            void = sc.execute(
                "SELECT COUNT(*) FROM pred_snapshots WHERE hit IS NULL AND settled_at IS NOT NULL "
                "AND actual IS NOT NULL AND (" + ' OR '.join(['actual LIKE ?'] * len(VOID_MARKS)) + ')',
                tuple(f'%{m}%' for m in VOID_MARKS)).fetchone()[0]
            add('snapshot_void_marked', 'OK' if void is not None else 'OK',
                f'无效场次已标记 {void} 行 (hit=NULL, 不计命中率)', {'count': void})

            still = sc.execute(
                'SELECT COUNT(*) FROM pred_snapshots WHERE settled_at IS NULL').fetchone()[0]
            add('snapshot_pending', 'OK',
                f'当前仍待结算 {still} 行 (含未开赛/今日场次, 正常)', {'count': still})
        finally:
            sc.close()

    fails = [c for c in checks if c['level'] == 'FAIL']
    warns = [c for c in checks if c['level'] == 'WARN']
    return {'ok': not fails, 'fails': len(fails), 'warns': len(warns), 'checks': checks}


def main():
    ap = argparse.ArgumentParser(description='验证库口径一致性审计 (只读)')
    ap.add_argument('--db', default=DB_PATH, help='regression.db 路径')
    ap.add_argument('--snapshots', default=SNAP_DB, help='pred_snapshots.db 路径')
    ap.add_argument('--max-backlog-days', type=int, default=14,
                    help='未结算积压允许的最大天数 (默认 14)')
    ap.add_argument('--json', action='store_true', help='输出 JSON')
    args = ap.parse_args()

    rep = run_checks(args.db, args.snapshots, args.max_backlog_days)
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=1))
    else:
        print('=== 验证库一致性审计 ===')
        for c in rep['checks']:
            mark = {'OK': '✓', 'WARN': '⚠', 'FAIL': '✗'}.get(c['level'], '?')
            print(f'  {mark} [{c["level"]}] {c["check"]}: {c["detail"]}')
        print(f'结果: {rep["fails"]} FAIL / {rep["warns"]} WARN')
    sys.exit(0 if rep['ok'] else 1)


if __name__ == '__main__':
    main()

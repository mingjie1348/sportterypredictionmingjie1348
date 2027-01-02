#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""recompute_verify_stats.py — verify_stats 聚合列从 verify_history 全量明细重算

P1-1/P1-2 回填脚本:
  - 逐 verify_date 从 verify_history 全量明细重算 verify_stats 的计数/命中/分母/均值/
    Brier/F1/主推统计列 (verification.stats_recompute);
  - 无明细的孤儿 stats 行标记 stats_only=1 (不参与累计口径, 审计单列告警)。

用法:
  python scripts/recompute_verify_stats.py --dry-run   # 只预览变化, 不写库
  python scripts/recompute_verify_stats.py             # 写库 (建议先备份)
"""
import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from verification.db_utils import backup_db  # noqa: E402
from verification.paths import DB_PATH  # noqa: E402
from verification.stats_recompute import ensure_stats_columns, recompute_all  # noqa: E402
from storage.sqlite import connect


def main():
    ap = argparse.ArgumentParser(description='verify_stats 从明细重算 (P1-1/P1-2)')
    ap.add_argument('--db', default=DB_PATH, help='regression.db 路径')
    ap.add_argument('--dry-run', action='store_true', help='只预览变化, 不写库')
    ap.add_argument('--no-backup', action='store_true', help='跳过写前备份')
    ap.add_argument('--json', action='store_true', help='输出 JSON 摘要')
    args = ap.parse_args()

    if not os.path.exists(args.db):
        print(f'✗ 数据库不存在: {args.db}')
        sys.exit(1)
    if not args.dry_run and not args.no_backup:
        dst = backup_db('recompute_verify_stats')
        if dst:
            print(f'备份: {dst}')

    conn = connect(args.db)
    try:
        if not args.dry_run:
            with conn:
                ensure_stats_columns(conn)
            conn.execute('PRAGMA foreign_keys=ON')
        with conn:
            res = recompute_all(conn, write=not args.dry_run, verbose=not args.json)
        if args.dry_run and not args.json:
            # 预览孤儿 stats 标记 (不落库)
            cols = {r[1] for r in conn.execute('PRAGMA table_info(verify_stats)')}
            orphan = [r[0] for r in conn.execute(
                'SELECT verify_date FROM verify_stats WHERE verify_date NOT IN '
                '(SELECT DISTINCT verify_date FROM verify_history WHERE verify_date IS NOT NULL) '
                'ORDER BY 1')]
            res['stats_only_dates'] = orphan if 'stats_only' not in cols else res.get('stats_only_dates', [])
    finally:
        conn.close()

    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=1))
    else:
        mode = '预览(未写库)' if args.dry_run else '已写库'
        print(f'[{mode}] 重算日期 {res["dates"]} 个, 有变化 {len(res["changed_dates"])} 个')
        print(f'  stats_only 日期: {res.get("stats_only_dates") or "无"}')
        print(f'  有明细无 stats 的日期: {res.get("orphan_detail_dates") or "无"}')
        if args.dry_run and res['changed_dates']:
            print('  (用不带 --dry-run 的命令写入)')
    return 0


if __name__ == '__main__':
    sys.exit(main())

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Parquet 湖仓只读查询 CLI (阶段② 查询门面)。

用法:
    python scripts/lake_query.py --stats
    python scripts/lake_query.py --sql "SELECT league, count(*) n FROM historical_matches GROUP BY 1"
    python scripts/lake_query.py --table historical_matches --where "league = ?" --param 英超 --limit 5
    python scripts/lake_query.py --sql "SELECT * FROM team_xg LIMIT 3" --json
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from storage.lake.query import LakeError, LakeReader  # noqa: E402
from storage.lake.spec import SILVER_REL  # noqa: E402


def main(argv=None):
    p = argparse.ArgumentParser(description='Parquet 湖仓只读查询 (DuckDB 视图)')
    p.add_argument('--out', default=str(ROOT / SILVER_REL), help='湖仓目录 (默认 data/lake/silver)')
    p.add_argument('--db', default='', help='源 SQLite 路径 (新鲜度校验用)')
    p.add_argument('--no-verify', action='store_true', help='跳过 sha256 新鲜度校验 (热循环加速)')
    p.add_argument('--allow-stale', action='store_true', help='允许湖仓与源库不一致 (仅警告)')
    p.add_argument('--stats', action='store_true', help='输出清单概况与各表日期范围')
    p.add_argument('--sql', default='', help='只读 SQL (仅允许访问 5 张注册视图)')
    p.add_argument('--table', default='', help='单表快捷查询 (与 --sql 互斥)')
    p.add_argument('--columns', default='', help='--table 的逗号分隔列')
    p.add_argument('--where', default='', help='--table 的 WHERE 条件 (支持 ? 占位符)')
    p.add_argument('--order-by', default='', help='--table 的 ORDER BY 列名')
    p.add_argument('--limit', type=int, default=0, help='最大返回行数 (0=不限)')
    p.add_argument('--param', action='append', default=[], help='SQL 参数 (可重复)')
    p.add_argument('--json', action='store_true', help='JSON 格式输出')
    p.add_argument('--out-file', default='', help='结果写出到 JSON 文件')
    args = p.parse_args(argv)

    if args.sql and args.table:
        p.error('--sql 与 --table 互斥')
    if not any([args.stats, args.sql, args.table]):
        p.error('请指定 --stats / --sql / --table 之一')

    kwargs = {'verify': not args.no_verify, 'allow_stale': args.allow_stale}
    if args.db:
        kwargs['db_path'] = args.db
    try:
        with LakeReader(args.out, **kwargs) as lake:
            if args.stats:
                payload = lake.stats()
                rows = [payload]
                if not args.json and not args.out_file:
                    print('[lake] 契约 v%s  源=%s  生成=%s'
                          % (payload['contract_version'],
                             Path(payload['source']['path']).name,
                             payload['generated_at']))
                    for name, t in payload['tables'].items():
                        dr = t['date_range'] or {}
                        print('  %-22s %7d 行  %6.2f MB  %s..%s'
                              % (name, t['rows'], t['size_bytes'] / 1048576,
                                 dr.get('min', '-'), dr.get('max', '-')))
                    for norm in payload.get('normalizations', []):
                        s = norm.get('mixed_id_split', {})
                        print('  [norm] %s.%s -> %s(int)/%s(str)'
                              % (norm['table'], s.get('column'), s.get('int_kept'), s.get('str_moved')))
                    return 0
            elif args.table:
                cols = [c.strip() for c in args.columns.split(',') if c.strip()] or None
                rows = lake.read_table(args.table, columns=cols, where=args.where or None,
                                       order_by=args.order_by or None,
                                       limit=args.limit or None, params=args.param or None)
            else:
                rows = lake.query(args.sql, params=args.param or None)
                if args.limit:
                    rows = rows[:args.limit]
    except LakeError as exc:
        print('[lake] 错误: %s' % exc, file=sys.stderr)
        return 2

    text = json.dumps(rows, ensure_ascii=False,
                      indent=2 if (args.stats or args.json) else None)
    if args.out_file:
        Path(args.out_file).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out_file).write_text(text, encoding='utf-8')
        print('[lake] 已写出 %d 条记录 -> %s' % (len(rows), args.out_file))
    else:
        print(text)
    return 0


if __name__ == '__main__':
    sys.exit(main())

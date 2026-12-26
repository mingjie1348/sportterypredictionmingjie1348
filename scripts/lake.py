#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Parquet 影子导出 + DuckDB 全量对账 CLI (阶段①)。

只读 predictions/historical_odds.db, 产物写入 data/lake/silver/, 不改动
任何现有 SQLite 读路径。

用法:
    python scripts/lake.py                         # 导出 + 对账 (默认)
    python scripts/lake.py --verify-only           # 仅对账
    python scripts/lake.py --tables historical_matches,team_xg
    python scripts/lake.py --out /tmp/lake --report /tmp/reconcile.json
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from storage.lake.export import export_lake  # noqa: E402
from storage.lake.reconcile import reconcile_lake  # noqa: E402
from storage.lake.spec import SILVER_REL  # noqa: E402


def main(argv=None):
    p = argparse.ArgumentParser(description='Parquet 影子导出 + DuckDB 全量对账')
    p.add_argument('--db', default=str(ROOT / 'predictions' / 'historical_odds.db'))
    p.add_argument('--out', default=str(ROOT / SILVER_REL))
    p.add_argument('--report', default='', help='对账报告 JSON (默认 outputs/lake_reconcile_YYYYMMDD.json)')
    p.add_argument('--tables', default='', help='逗号分隔表名子集 (默认全部 5 表)')
    p.add_argument('--export', action='store_true', help='仅导出, 不对账')
    p.add_argument('--verify-only', action='store_true', help='仅对账, 不导出')
    p.add_argument('--json', action='store_true', help='stdout 输出完整报告 JSON')
    args = p.parse_args(argv)

    if args.export and args.verify_only:
        p.error('--export 与 --verify-only 互斥')
    tables = [t.strip() for t in args.tables.split(',') if t.strip()] or None
    out = Path(args.out)
    report_path = Path(args.report) if args.report else (
        ROOT / 'outputs' / ('lake_reconcile_%s.json' % datetime.now().strftime('%Y%m%d')))

    manifest = None
    if not args.verify_only:
        manifest = export_lake(args.db, out, tables=tables)
        print('[lake] 影子导出完成: %d 表, %d 行, %.1fs'
              % (len(manifest['tables']),
                 sum(t['rows'] for t in manifest['tables'].values()),
                 manifest.get('elapsed_s', 0)))
        for name, t in manifest['tables'].items():
            print('  %-22s %7d 行  %6.2f MB  %s'
                  % (name, t['rows'], t['size_bytes'] / 1048576,
                     ('partition=' + t['partition']) if t['partition'] else 'single-file'))
        if args.export:
            return 0

    report = reconcile_lake(args.db, out, report_path=report_path)
    print('[lake] 对账: %s  (%d 表, %d 项错误)'
          % ('PASS' if report['ok'] else 'FAIL', len(report['tables']), len(report['errors'])))
    for name, t in report['tables'].items():
        print('  %-22s exact_equal=%s  dup=%s  rows=%d'
              % (name, t['exact_table_equal'], t['unique_key_duplicates'], t['rows']))
    for e in report['errors']:
        print('  [ERR] %s' % e)
    print('[lake] 报告: %s' % report_path)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report['ok'] else 1


if __name__ == '__main__':
    sys.exit(main())

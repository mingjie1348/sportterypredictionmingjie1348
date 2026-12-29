#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""全库 Parquet 湖仓 CLI: 导出 → 精确对账 → DuckDB 直读查询。

把工作区所有 SQLite 业务库的全部表导出为 Parquet (data/lake/databases/),
再由 DuckDB 直接 read_parquet 查询, 不打开 SQLite 连接。

用法:
    python scripts/lake_all.py                     # 导出 + 精确对账 (默认)
    python scripts/lake_all.py --export            # 仅导出
    python scripts/lake_all.py --reconcile         # 仅对账
    python scripts/lake_all.py --fresh             # 仅校验清单新鲜度
    python scripts/lake_all.py --stats             # 湖仓概况
    python scripts/lake_all.py --sql "SELECT ..."  # DuckDB 只读直读 Parquet
    python scripts/lake_all.py --table portal__batches --limit 5
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import Dict

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from storage.lake.full import (  # noqa: E402
    FULL_REL, export_full_lake, full_lake_fresh, load_full_manifest,
)
from storage.lake.full_query import FullLakeReader, parquet_glob_for  # noqa: E402
from storage.lake.full import _build_table, _sort_keys, _table_meta  # noqa: E402
from storage.lake.query import LakeError  # noqa: E402


def reconcile(root: Path, out_dir: Path) -> Dict:
    """逐表精确比对 SQLite 规范视图与 DuckDB read_parquet 结果 (含 NULL, 零容差)。"""
    import duckdb

    m = load_full_manifest(out_dir, root)
    if not m:
        raise RuntimeError('全量湖仓清单不存在: %s' % (out_dir / '_manifest.json'))
    con = duckdb.connect(':memory:')
    con.execute('SET autoinstall_known_extensions=false')
    con.execute('SET autoload_known_extensions=false')
    con.execute('SET enable_progress_bar=false')
    report = {'ok': True, 'generated_at': datetime.now().astimezone().isoformat(timespec='seconds'),
              'tables': {}, 'errors': []}
    try:
        for ns, db in m['databases'].items():
            frozen = bool(db.get('frozen_archive'))
            src = None if frozen else sqlite3.connect(f'file:{db["path"]}?mode=ro', uri=True)
            try:
                for table, entry in db['tables'].items():
                    glob = parquet_glob_for(out_dir, ns, table)
                    if frozen:
                        # 源库已退役: 与冻结快照清单比对行数与列 (sha256 由 --fresh 校验)
                        expected_rows = entry['rows']
                        columns = entry['columns']
                        cols_sql = ', '.join('"%s"' % c for c in columns)
                        actual = con.sql(
                            "SELECT %s FROM read_parquet('%s', hive_partitioning=true)"
                            % (cols_sql, glob)
                        ).to_arrow_table()
                        equal = (actual.num_rows == expected_rows and
                                 actual.schema.names == columns)
                    else:
                        cols, pk = _table_meta(src, table)
                        rows = src.execute(f'SELECT * FROM "{table}"').fetchall()
                        canonical, _ = _build_table(rows, cols, ns, table)
                        date_col = entry['date_col']
                        sort_keys = _sort_keys(canonical.column_names, pk, date_col)
                        if sort_keys:
                            canonical = canonical.sort_by([(c, 'ascending') for c in sort_keys])
                        expected_rows = canonical.num_rows
                        columns = canonical.column_names
                        cols_sql = ', '.join('"%s"' % c for c in columns)
                        actual = con.sql(
                            "SELECT %s FROM read_parquet('%s', hive_partitioning=true)"
                            % (cols_sql, glob)
                        ).to_arrow_table()
                        equal = (actual.num_rows == canonical.num_rows and
                                 actual.schema.names == canonical.schema.names and
                                 actual.cast(canonical.schema).equals(canonical,
                                                                      check_metadata=False))
                    item = {
                        'rows_sqlite': expected_rows,
                        'rows_parquet': actual.num_rows,
                        'exact_equal': equal,
                        'columns': len(columns),
                    }
                    if frozen:
                        item['frozen_archive'] = True
                    report['tables'][entry['view']] = item
                    if not equal:
                        report['ok'] = False
                        report['errors'].append('%s: %s vs Parquet 不一致'
                                                % (entry['view'],
                                                   '冻结归档清单' if frozen else 'SQLite'))
            finally:
                if src is not None:
                    src.close()
    finally:
        con.close()
    return report


def main(argv=None):
    p = argparse.ArgumentParser(description='全库 Parquet 湖仓 (导出/对账/DuckDB 直读)')
    p.add_argument('--root', default=str(ROOT), help='工作区根目录')
    p.add_argument('--out', default='', help='湖仓输出目录 (默认 data/lake/databases)')
    p.add_argument('--export', action='store_true', help='仅导出, 不对账')
    p.add_argument('--reconcile', action='store_true', help='仅对账, 不导出')
    p.add_argument('--fresh', action='store_true', help='仅校验清单与 sha256 新鲜度')
    p.add_argument('--stats', action='store_true', help='输出湖仓概况')
    p.add_argument('--sql', default='', help='只读 SQL (DuckDB 直读 Parquet 视图)')
    p.add_argument('--table', default='', help='单视图快捷查询 (与 --sql 互斥)')
    p.add_argument('--columns', default='', help='--table 的逗号分隔列')
    p.add_argument('--where', default='', help='--table 的 WHERE 条件 (支持 ? 占位符)')
    p.add_argument('--limit', type=int, default=0, help='最大返回行数 (0=不限)')
    p.add_argument('--param', action='append', default=[], help='SQL 参数 (可重复)')
    p.add_argument('--no-verify', action='store_true', help='跳过 sha256 新鲜度校验')
    p.add_argument('--report', default='', help='对账报告 JSON 路径')
    p.add_argument('--json', action='store_true', help='JSON 输出')
    args = p.parse_args(argv)

    root = Path(args.root).resolve()
    out_dir = Path(args.out).resolve() if args.out else (root / FULL_REL)
    if args.sql and args.table:
        p.error('--sql 与 --table 互斥')

    if args.fresh:
        ok = full_lake_fresh(out_dir, root)
        print('[lake_all] 新鲜度: %s' % ('FRESH' if ok else 'STALE/MISSING'))
        return 0 if ok else 1

    report = None
    if args.reconcile:
        report = reconcile(root, out_dir)
    elif not (args.stats or args.sql or args.table):
        manifest = export_full_lake(root, out_dir)
        t = manifest['totals']
        print('[lake_all] 导出完成: %d 库 / %d 表 / %d 行 / %d Parquet / %.2f MB / %.1fs'
              % (t['databases'], t['tables'], t['rows'], t['parquet_files'],
                 t['size_bytes'] / 1048576, manifest['elapsed_s']))
        if args.export:
            return 0
        report = reconcile(root, out_dir)

    if report is not None:
        ok = report['ok']
        n = len(report['tables'])
        print('[lake_all] 对账: %s (%d 表, %d 项错误)'
              % ('PASS' if ok else 'FAIL', n, len(report['errors'])))
        for view, t in report['tables'].items():
            if not t['exact_equal']:
                print('  [DIFF] %-40s sqlite=%d parquet=%d'
                      % (view, t['rows_sqlite'], t['rows_parquet']))
        if args.report:
            rp = Path(args.report)
            rp.parent.mkdir(parents=True, exist_ok=True)
            rp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
            print('[lake_all] 报告: %s' % rp)
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if ok else 1

    try:
        with FullLakeReader(out_dir, root=root, verify=not args.no_verify) as lake:
            if args.stats:
                payload = lake.stats()
                if args.json:
                    print(json.dumps(payload, ensure_ascii=False, indent=2))
                else:
                    print('[lake_all] 契约 v%s · 生成 %s · %d 库 / %d 视图 / %d 行 / %.2f MB'
                          % (payload['contract_version'], payload['generated_at'],
                             len(payload['databases']), len(payload['views']),
                             payload['totals']['rows'],
                             payload['totals']['size_bytes'] / 1048576))
                    for ns, db in payload['databases'].items():
                        print('  %-32s %2d 表 %7d 行' % (ns, db['tables'], db['rows']))
                return 0
            if args.table:
                cols = [c.strip() for c in args.columns.split(',') if c.strip()] or None
                rows = lake.read_table(args.table, columns=cols, where=args.where or None,
                                       limit=args.limit or None, params=args.param or None)
            else:
                rows = lake.query(args.sql, params=args.param or None)
                if args.limit:
                    rows = rows[:args.limit]
    except LakeError as exc:
        print('[lake_all] 错误: %s' % exc, file=sys.stderr)
        return 2
    print(json.dumps(rows, ensure_ascii=False, indent=2 if args.json else None))
    return 0


if __name__ == '__main__':
    sys.exit(main())

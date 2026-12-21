#!/usr/bin/env python3
"""只读检查 SQLite 完整性、版本、索引与孤儿数据，可选写健康报告。"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from storage.health import run_health
from storage.json_store import atomic_write_json


def main(argv=None):
    parser = argparse.ArgumentParser(description='SQLite 存储健康检查 (只读)')
    parser.add_argument('--workspace', default=os.environ.get('SPORTTERY_WORKSPACE') or str(ROOT))
    parser.add_argument('--out', help='报告路径，默认 predictions/storage_health.json')
    parser.add_argument('--write', action='store_true', help='原子写入健康报告')
    parser.add_argument('--full', action='store_true', help='执行完整 integrity_check')
    parser.add_argument('--restore-check', action='store_true',
                        help='把最新备份恢复到临时目录并校验，不覆盖生产库')
    parser.add_argument('--json', action='store_true', help='输出完整 JSON')
    args = parser.parse_args(argv)

    workspace = Path(args.workspace).expanduser().resolve()
    report = run_health(workspace, full=args.full, restore_check=args.restore_check)
    output = Path(args.out).resolve() if args.out else workspace / 'predictions/storage_health.json'
    if args.write:
        atomic_write_json(output, report)
    if args.json:
        import json
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"存储健康: {report['overall'].upper()} (只读，未修改数据库)")
        for item in report['databases']:
            audit = item.get('migration_audit', {})
            print(f"  {item['label']}: {item['status']} | tables={item.get('table_count', 0)} "
                  f"| user_version={item.get('user_version', 0)} "
                  f"| migrations={audit.get('migration_count', 0)}/{audit.get('status', 'unknown')} "
                  f"| {item['path']}")
            for warning in item['warnings']:
                print(f'    WARN {warning}')
            for error in item['errors']:
                print(f'    FAIL {error}')
        backup = report['backup']
        print(f"  备份: {backup['status']} | count={backup['count']} | {backup['path']}")
        latest = backup.get('latest')
        if latest:
            print(f"    最新 {latest['name']} | age={latest['age_hours']}h | rows={latest.get('row_count', 0)}")
        rehearsal = backup.get('restore_rehearsal')
        if rehearsal:
            print(f"    恢复演练: {rehearsal['status']} (仅临时目录)")
        for warning in backup['warnings']:
            print(f'    WARN {warning}')
        for error in backup['errors']:
            print(f'    FAIL {error}')
        if args.write:
            print(f'报告: {output}')
    return 1 if report['overall'] == 'fail' else 0


if __name__ == '__main__':
    raise SystemExit(main())

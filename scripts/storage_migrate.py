#!/usr/bin/env python3
"""Plan or explicitly apply checksummed SQLite migrations with pre-migration backups."""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping, Sequence

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from storage.backup import backup_database
from storage.health import DATABASES, DATABASE_DOMAINS
from storage.json_store import atomic_write_json
from storage.migrations import (
    SCHEMA_VERSION_CATALOG, Migration, MigrationError, audit_ledger, migrate,
)
from storage.sqlite import connect, integrity_check, transaction


REPORT_SCHEMA = 'storage.migration.v1'
STATUS_LABELS = {
    'current': '已是最新',
    'pending': '待迁移',
    'blocked': '已阻塞',
    'applied': '已迁移',
    'fail': '失败',
    'ok': '完成',
}


def _load_definitions() -> dict[str, Sequence[Migration]]:
    import sporttery_history
    import v215_simulate as sim
    from data import hhad_log, pred_log, snapshot_archive
    from scripts import build_historical_odds as historical
    from storage.schema import portal_migrations
    from verification.migrations import VERIFICATION_MIGRATIONS

    definitions = {
        'portal': portal_migrations(),
        'historical_base': historical._BASE_MIGRATIONS,
        'historical_derived': historical._DERIVED_MIGRATIONS,
        'pred_snapshots': pred_log._SCHEMA_MIGRATIONS,
        'snapshot_archive': snapshot_archive._SCHEMA_MIGRATIONS,
        'hhad_backtest': hhad_log._SCHEMA_MIGRATIONS,
        'sim_bets': sim._SIM_MIGRATIONS,
        'verification': VERIFICATION_MIGRATIONS,
        'sporttery_history': sporttery_history._HISTORY_MIGRATIONS,
    }
    versions = {}
    for domain, items in definitions.items():
        values = [item.version for item in items]
        if not values or values != list(range(1, max(values) + 1)):
            raise MigrationError(f'{domain} 的代码迁移版本不连续')
        if len({item.name for item in items}) != len(items):
            raise MigrationError(f'{domain} 的代码迁移名称重复')
        versions[domain] = max(values)
    if versions != SCHEMA_VERSION_CATALOG:
        raise MigrationError('代码迁移定义与 SCHEMA_VERSION_CATALOG 不一致')
    return definitions


def _domain_plan(domain: str, rows, definitions, *, blocked: bool = False) -> dict:
    items = tuple(sorted(definitions[domain], key=lambda item: item.version))
    by_version = {item.version: item for item in items}
    applied = {int(row[0]): (row[1], row[2]) for row in rows}
    current = max(applied, default=0)
    errors = []
    for version, (name, checksum) in sorted(applied.items()):
        expected = by_version.get(version)
        if expected is None:
            errors.append(f'{domain} 含当前代码未知的迁移版本 {version}')
        elif name != expected.name or checksum != expected.checksum:
            errors.append(f'{domain} 迁移 {version} 的名称或 checksum 与代码不一致')
    pending = [
        {'version': item.version, 'name': item.name, 'checksum': item.checksum}
        for item in items if item.version > current
    ]
    status = 'blocked' if blocked or errors else ('pending' if pending else 'current')
    return {
        'domain': domain,
        'status': status,
        'current_version': current,
        'code_version': items[-1].version,
        'applied_versions': sorted(applied),
        'pending_migrations': pending,
        'fingerprints_match': not errors,
        'errors': errors,
    }


def plan_database(path, domains: Sequence[str],
                  definitions: Mapping[str, Sequence[Migration]]) -> dict:
    path = Path(path).expanduser().resolve()
    item = {
        'label': path.stem,
        'path': str(path),
        'exists': path.is_file(),
        'status': 'blocked',
        'table_count': 0,
        'domains': [],
        'pending_migration_count': 0,
        'warnings': [],
        'errors': [],
    }
    if not path.is_file():
        item['errors'].append('数据库文件不存在')
        item['domains'] = [
            _domain_plan(domain, [], definitions, blocked=True) for domain in domains
        ]
        item['pending_migration_count'] = sum(
            len(domain['pending_migrations']) for domain in item['domains'])
        return item

    conn = None
    try:
        conn = connect(path, read_only=True)
        tables = [row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        item['table_count'] = len(tables)
        audit = audit_ledger(conn, expected_versions={
            domain: max(migration.version for migration in definitions[domain])
            for domain in domains
        })
        item['migration_audit'] = audit
        item['warnings'] = list(audit['warnings'])
        item['errors'] = list(audit['errors'])
        checks = integrity_check(conn)
        item['integrity_check'] = checks
        if checks != ['ok']:
            item['errors'].append(f'数据库完整性检查失败: {checks[:3]}')

        ledger_present = audit['ledger_present']
        has_rows = audit['migration_count'] > 0
        business_tables = [name for name in tables if name != 'schema_migrations']
        if not ledger_present:
            item['errors'].append('缺少迁移台账，拒绝自动接管已有数据库')
        elif not has_rows:
            item['errors'].append('迁移台账为空，拒绝自动初始化业务库')
        if business_tables and not has_rows:
            item['warnings'].append(f'检测到 {len(business_tables)} 张业务表，但无已应用迁移记录')

        known = set(domains)
        unknown = sorted({row['domain'] for row in audit['domains']} - known)
        if unknown:
            item['warnings'].append('数据库包含当前工具不管理的迁移域: ' + ', '.join(unknown))

        rows_by_domain = {domain: [] for domain in domains}
        if ledger_present:
            for row in conn.execute(
                    'SELECT domain, version, name, checksum FROM schema_migrations '
                    'ORDER BY domain, version'):
                if row[0] in rows_by_domain:
                    rows_by_domain[row[0]].append((row[1], row[2], row[3]))
        item['domains'] = [
            _domain_plan(domain, rows_by_domain[domain], definitions,
                         blocked=not has_rows)
            for domain in domains
        ]
        for domain in item['domains']:
            item['errors'].extend(domain['errors'])
        item['pending_migration_count'] = sum(
            len(domain['pending_migrations']) for domain in item['domains'])
        if item['errors']:
            item['status'] = 'blocked'
        elif item['pending_migration_count']:
            item['status'] = 'pending'
        else:
            item['status'] = 'current'
    except Exception as exc:
        item['errors'].append(f'读取迁移计划失败: {type(exc).__name__}: {exc}')
    finally:
        if conn is not None:
            conn.close()
    return item


def plan_workspace(workspace, *, databases=None, definitions=None) -> dict:
    workspace = Path(workspace).expanduser().resolve()
    databases = DATABASES if databases is None else databases
    definitions = definitions if definitions is not None else _load_definitions()
    items = []
    for label, filename, _required in databases:
        item = plan_database(
            workspace / 'predictions' / filename,
            DATABASE_DOMAINS.get(filename, ()), definitions)
        item['label'] = label
        items.append(item)
    statuses = [item['status'] for item in items]
    overall = ('blocked' if 'blocked' in statuses
               else ('pending' if 'pending' in statuses else 'current'))
    return {
        'schema': REPORT_SCHEMA,
        'mode': 'plan',
        'overall': overall,
        'read_only': True,
        'production_changed': False,
        'workspace': str(workspace),
        'generated_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
        'fingerprint_scope': 'format_versions_and_checksums',
        'expected_versions': {
            domain: max(item.version for item in migrations)
            for domain, migrations in definitions.items()
        },
        'database_count': len(items),
        'blocked_database_count': statuses.count('blocked'),
        'pending_database_count': statuses.count('pending'),
        'pending_migration_count': sum(item['pending_migration_count'] for item in items),
        'backup_keep': None,
        'backups': [],
        'databases': items,
    }


def apply_workspace(workspace, *, backup_keep: int = 5,
                    databases=None, definitions=None) -> dict:
    if not isinstance(backup_keep, int) or isinstance(backup_keep, bool) or backup_keep < 1:
        raise ValueError('backup_keep 必须是正整数')
    report = plan_workspace(workspace, databases=databases, definitions=definitions)
    report['mode'] = 'apply'
    report['read_only'] = False
    report['backup_keep'] = backup_keep
    report['planned_migration_count'] = report['pending_migration_count']
    report['apply_executed'] = False
    report['applied_database_count'] = 0
    report['database_files_changed'] = []
    if report['overall'] == 'blocked':
        report['overall'] = 'fail'
        return report

    pending = [item for item in report['databases'] if item['status'] == 'pending']
    if not pending:
        report['overall'] = 'ok'
        return report

    report['apply_executed'] = True
    workspace = Path(report['workspace'])
    definitions = definitions if definitions is not None else _load_definitions()
    backup_dir = workspace / 'predictions' / 'backups'
    for item in pending:
        try:
            backup = backup_database(
                item['path'], backup_dir, prefix=f"pre_migrate_{item['label']}",
                keep=backup_keep)
            item['backup'] = str(backup)
            report['backups'].append(str(backup))
            conn = connect(item['path'])
            try:
                with transaction(conn, immediate=True):
                    applied = {}
                    for domain in item['domains']:
                        if domain['pending_migrations']:
                            applied[domain['domain']] = migrate(
                                conn, definitions[domain['domain']],
                                domain=domain['domain'])
                    post_audit = audit_ledger(conn, expected_versions={
                        domain['domain']: domain['code_version']
                        for domain in item['domains']
                    })
                    checks = integrity_check(conn)
                    violations = [tuple(row) for row in conn.execute(
                        'PRAGMA foreign_key_check').fetchmany(101)]
                    incomplete = [
                        entry['domain'] for entry in post_audit.get('expected_domains', [])
                        if entry['status'] != 'ok'
                    ]
                    if post_audit['status'] == 'fail' or incomplete:
                        raise MigrationError(
                            f'迁移后台账校验未通过: {post_audit["errors"]}; 未完成域={incomplete}')
                    if checks != ['ok']:
                        raise MigrationError(f'迁移后完整性检查失败: {checks[:3]}')
                    if violations:
                        raise MigrationError(f'迁移后外键检查失败: {violations[:3]}')
                    item['post_migration_audit'] = post_audit
                    item['post_integrity_check'] = checks
                    item['post_foreign_key_violations'] = violations
                    item['applied_versions'] = applied
                for domain in item['domains']:
                    if domain['domain'] in applied:
                        domain['applied_versions'] = sorted(set(domain['applied_versions']) |
                                                           set(applied[domain['domain']]))
                        domain['current_version'] = domain['code_version']
                        domain['pending_migrations'] = []
                        domain['status'] = 'applied'
                item['pending_migration_count'] = 0
                item['status'] = 'applied'
                report['production_changed'] = True
                report['applied_database_count'] += 1
                report['database_files_changed'].append(item['label'])
                report['pending_migration_count'] = sum(
                    pending_item['pending_migration_count']
                    for pending_item in report['databases'])
                report['pending_database_count'] = sum(
                    pending_item['status'] == 'pending'
                    for pending_item in report['databases'])
            finally:
                conn.close()
        except Exception as exc:
            item['status'] = 'fail'
            item['errors'].append(
                f'迁移未完成，当前数据库事务已回滚（若已开始）: {type(exc).__name__}: {exc}')
            report['overall'] = 'fail'
            break
    if report['overall'] != 'fail':
        report['overall'] = 'ok'
    return report


def _print_human(report: dict) -> None:
    mode = '执行迁移' if report['mode'] == 'apply' else '迁移计划 (只读)'
    print(f"存储迁移: {STATUS_LABELS.get(report['overall'], report['overall']).upper()} | {mode}")
    print(f"  工作区: {report['workspace']}")
    print(f"  待迁移: {report['pending_migration_count']} | 阻塞库: {report['blocked_database_count']}")
    for item in report['databases']:
        print(f"  {item['label']}: {STATUS_LABELS.get(item['status'], item['status'])} | {item['path']}")
        for domain in item['domains']:
            pending = ','.join(str(row['version']) for row in domain['pending_migrations']) or '-'
            print(f"    {domain['domain']}: {domain['current_version']}→{domain['code_version']} "
                  f"| pending={pending} | {STATUS_LABELS.get(domain['status'], domain['status'])}")
        for warning in item['warnings']:
            print(f'    WARN {warning}')
        for error in item['errors']:
            print(f'    FAIL {error}')
        if item.get('backup'):
            print(f"    迁移前备份: {item['backup']}")
    if report.get('report_path'):
        print(f"  报告: {report['report_path']}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description='SQLite 迁移计划 (默认只读) 与显式执行 (自动备份)')
    parser.add_argument('--workspace', default=os.environ.get('SPORTTERY_WORKSPACE') or str(ROOT))
    parser.add_argument('--apply', action='store_true', help='显式执行待迁移项')
    parser.add_argument('--yes', action='store_true', help='确认执行迁移，必须与 --apply 同用')
    parser.add_argument('--backup-keep', type=int, default=5, help='每个库保留的迁移前备份数')
    parser.add_argument('--out', help='报告路径，默认 predictions/storage_migration.json')
    parser.add_argument('--write', action='store_true', help='原子写入迁移报告')
    parser.add_argument('--json', action='store_true', help='stdout 输出完整 JSON')
    args = parser.parse_args(argv)

    if args.apply and not args.yes:
        print('拒绝执行: 必须同时提供 --apply --yes', file=sys.stderr)
        return 2
    if args.yes and not args.apply:
        print('参数错误: --yes 只能与 --apply 同用', file=sys.stderr)
        return 2
    if args.backup_keep < 1:
        print('参数错误: --backup-keep 必须是正整数', file=sys.stderr)
        return 2

    workspace = Path(args.workspace).expanduser().resolve()
    output = Path(args.out).expanduser().resolve() if args.out else (
        workspace / 'predictions' / 'storage_migration.json')
    try:
        definitions = _load_definitions()
        report = (apply_workspace(workspace, backup_keep=args.backup_keep,
                                  definitions=definitions)
                  if args.apply else plan_workspace(workspace, definitions=definitions))
        report['backup_keep'] = args.backup_keep
        if args.write:
            atomic_write_json(output, report)
            report['report_path'] = str(output)
    except Exception as exc:
        payload = {
            'schema': REPORT_SCHEMA,
            'overall': 'fail',
            'error': f'{type(exc).__name__}: {exc}',
        }
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f'迁移工具失败: {payload["error"]}', file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
    else:
        _print_human(report)
    if report['overall'] in {'blocked', 'fail'}:
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

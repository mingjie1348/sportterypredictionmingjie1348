"""Read-only SQLite health inventory for the prediction workspace."""
from __future__ import annotations

import math
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from storage.backup import list_backups, rehearse_restore
from storage.migrations import SCHEMA_VERSION_CATALOG, audit_ledger
from storage.sqlite import connect, integrity_check


DATABASES = (
    ('portal', 'portal.db', True),
    ('historical_odds', 'historical_odds.db', True),
    ('regression', 'regression.db', True),
    ('pred_snapshots', 'pred_snapshots.db', True),
    ('hhad_backtest', 'hhad_backtest.db', True),
    ('sporttery_history', 'sporttery_history.db', True),
)

DATABASE_DOMAINS = {
    'portal.db': ('portal',),
    'historical_odds.db': ('historical_base', 'historical_derived'),
    'regression.db': ('sim_bets', 'verification'),
    'pred_snapshots.db': ('pred_snapshots', 'snapshot_archive'),
    'hhad_backtest.db': ('hhad_backtest',),
    'sporttery_history.db': ('sporttery_history',),
}

_ORPHAN_CHECKS = {
    'historical_odds.db': (
        ('odds_change_history_missing_match',
         'SELECT COUNT(*) FROM odds_change_history o LEFT JOIN historical_matches m '
         'ON m.id=o.match_db_id WHERE o.match_db_id IS NOT NULL AND m.id IS NULL',
         '历史库未声明外键；仅报告孤儿，不删除或改写记录'),
    ),
    'regression.db': (
        ('sim_bets_missing_money',
         'SELECT COUNT(*) FROM sim_bets WHERE COALESCE(legacy,0)=0 '
         'AND (stake IS NULL OR multiplier IS NULL OR potential_payout IS NULL)',
         '当前模拟投注默认每注100元, 金额字段应完整; 历史缺失金额行仅提示'),
    ),
    'pred_snapshots.db': (
        ('star_snapshots_missing_run',
         'SELECT COUNT(*) FROM star_snapshots s LEFT JOIN snapshot_runs r '
         'ON r.run_id=s.run_id WHERE r.run_id IS NULL',
         '归档行缺少来源快照批次'),
        ('ticket_snapshots_missing_run',
         'SELECT COUNT(*) FROM ticket_snapshots s LEFT JOIN snapshot_runs r '
         'ON r.run_id=s.run_id WHERE r.run_id IS NULL',
         '归档行缺少来源快照批次'),
        ('pred_row_archive_missing_run',
         'SELECT COUNT(*) FROM pred_row_archive s LEFT JOIN snapshot_runs r '
         'ON r.run_id=s.run_id WHERE r.run_id IS NULL',
         '归档行缺少来源快照批次'),
    ),
    'sporttery_history.db': (
        ('odds_missing_match',
         'SELECT COUNT(*) FROM odds o LEFT JOIN matches m ON m.matchId=o.matchId '
         'WHERE m.matchId IS NULL',
         '赔率行缺少比赛主记录'),
    ),
}


def _quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _expected_versions(filename: str):
    return {domain: SCHEMA_VERSION_CATALOG[domain] for domain in DATABASE_DOMAINS.get(filename, ())}


def _indexes(conn: sqlite3.Connection, table: str) -> list[dict[str, Any]]:
    result = []
    for row in conn.execute(f'PRAGMA index_list({_quote(table)})'):
        name = row[1]
        columns = [item[2] for item in conn.execute(f'PRAGMA index_info({_quote(name)})')]
        result.append({
            'name': name,
            'unique': bool(row[2]),
            'origin': row[3],
            'partial': bool(row[4]),
            'columns': columns,
        })
    return result


def inspect_database(path: Path, label: str, *, required: bool = True,
                     full: bool = False) -> dict[str, Any]:
    item: dict[str, Any] = {
        'label': label,
        'path': str(path.resolve()),
        'required': required,
        'exists': path.is_file(),
        'status': 'missing' if required else 'skipped',
        'warnings': [],
        'errors': [],
    }
    if not path.is_file():
        if required:
            item['errors'].append('数据库文件不存在')
            item['status'] = 'fail'
        return item

    item['size_bytes'] = path.stat().st_size
    conn = None
    try:
        conn = connect(path, read_only=True, row_factory=sqlite3.Row)
        item['journal_mode'] = str(conn.execute('PRAGMA journal_mode').fetchone()[0]).lower()
        item['user_version'] = int(conn.execute('PRAGMA user_version').fetchone()[0])
        item['freelist_count'] = int(conn.execute('PRAGMA freelist_count').fetchone()[0])
        checks = integrity_check(conn, full=full)
        item['integrity_check'] = 'ok' if checks == ['ok'] else checks
        if checks != ['ok']:
            item['errors'].append('SQLite 完整性检查未通过')
        if item['journal_mode'] != 'wal':
            item['warnings'].append(f"journal_mode={item['journal_mode']}，尚未统一为 WAL")

        foreign_keys = [tuple(row) for row in conn.execute('PRAGMA foreign_key_check').fetchmany(101)]
        item['foreign_key_violations'] = foreign_keys[:100]
        item['foreign_key_violations_truncated'] = len(foreign_keys) > 100
        if foreign_keys:
            item['errors'].append('存在外键约束违规')

        has_migrations = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'").fetchone()
        if has_migrations:
            item['migrations'] = [dict(row) for row in conn.execute(
                'SELECT domain, version, name, checksum, applied_at '
                'FROM schema_migrations ORDER BY domain, version')]
        else:
            item['migrations'] = []
        item['migration_audit'] = audit_ledger(conn, expected_versions=_expected_versions(path.name))
        for error in item['migration_audit']['errors']:
            item['errors'].append(f'迁移台账: {error}')
        for warning in item['migration_audit']['warnings']:
            item['warnings'].append(f'迁移台账: {warning}')

        tables = []
        names = [row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        for table in names:
            count = conn.execute(f'SELECT COUNT(*) FROM {_quote(table)}').fetchone()[0]
            tables.append({'name': table, 'rows': int(count), 'indexes': _indexes(conn, table)})
        item['tables'] = tables
        item['table_count'] = len(tables)
        item['index_count'] = sum(len(table['indexes']) for table in tables)

        orphan_results = []
        for name, sql, note in _ORPHAN_CHECKS.get(path.name, ()):
            try:
                count = int(conn.execute(sql).fetchone()[0])
                orphan_results.append({'name': name, 'count': count, 'note': note})
                if count:
                    item['warnings'].append(f'{name}={count}')
            except sqlite3.Error as exc:
                item['warnings'].append(f'{name} 检查失败: {exc}')
        item['orphan_checks'] = orphan_results
        item['status'] = 'fail' if item['errors'] else ('warn' if item['warnings'] else 'ok')
    except (OSError, sqlite3.Error, ValueError) as exc:
        item['errors'].append(str(exc))
        item['status'] = 'fail'
    finally:
        if conn is not None:
            conn.close()
    return item


def inspect_backups(directory, *, prefix: str = 'regression', max_age_hours: float = 48.0,
                    restore_check: bool = False, full: bool = False) -> dict[str, Any]:
    if isinstance(max_age_hours, bool) or not isinstance(max_age_hours, (int, float)):
        raise ValueError('max_age_hours 必须是正数')
    max_age_hours = float(max_age_hours)
    if not math.isfinite(max_age_hours) or max_age_hours <= 0:
        raise ValueError('max_age_hours 必须是有限正数')
    folder = Path(directory).expanduser().resolve()
    expected_versions = _expected_versions('regression.db') if prefix == 'regression' else None
    item: dict[str, Any] = {
        'label': f'{prefix} 备份',
        'path': str(folder),
        'prefix': prefix,
        'max_age_hours': max_age_hours,
        'restore_check': bool(restore_check),
        'count': 0,
        'latest': None,
        'status': 'warn',
        'warnings': [],
        'errors': [],
    }
    try:
        backups = list_backups(folder, prefix=prefix)
    except (OSError, ValueError) as exc:
        item['errors'].append(str(exc))
        item['status'] = 'fail'
        return item
    item['count'] = len(backups)
    if not backups:
        item['warnings'].append('未找到匹配前缀的备份')
        if restore_check:
            item['warnings'].append('无备份可执行恢复演练')
        return item

    latest = backups[-1]
    conn = None
    try:
        stat = latest.stat()
        age_hours = max(0.0, (datetime.now().timestamp() - stat.st_mtime) / 3600)
        item['latest'] = {
            'name': latest.name,
            'path': str(latest),
            'size_bytes': stat.st_size,
            'modified_at': datetime.fromtimestamp(stat.st_mtime).isoformat(timespec='seconds'),
            'age_hours': round(age_hours, 2),
        }
        if age_hours > max_age_hours:
            item['warnings'].append(f'最新备份已超过 {max_age_hours:g} 小时未更新')
        conn = connect(latest, read_only=True, row_factory=sqlite3.Row)
        checks = integrity_check(conn, full=full)
        violations = [tuple(row) for row in conn.execute('PRAGMA foreign_key_check').fetchmany(101)]
        names = [row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        counts = {}
        for name in names:
            counts[name] = int(conn.execute(f'SELECT COUNT(*) FROM {_quote(name)}').fetchone()[0])
        item['latest'].update({
            'user_version': int(conn.execute('PRAGMA user_version').fetchone()[0]),
            'integrity_check': checks,
            'migration_audit': audit_ledger(conn, expected_versions=expected_versions),
            'foreign_key_violations': violations[:100],
            'foreign_key_violations_truncated': len(violations) > 100,
            'table_count': len(counts),
            'row_count': sum(counts.values()),
        })
        if checks != ['ok']:
            item['errors'].append('最新备份完整性检查未通过')
        if violations:
            item['errors'].append('最新备份存在外键约束违规')
        migration_audit = item['latest']['migration_audit']
        for error in migration_audit['errors']:
            item['errors'].append(f'最新备份迁移台账: {error}')
        for warning in migration_audit['warnings']:
            item['warnings'].append(f'最新备份迁移台账: {warning}')
        if not names:
            item['warnings'].append('最新备份不包含业务表')
    except (OSError, sqlite3.Error, ValueError) as exc:
        item['errors'].append(str(exc))
    finally:
        if conn is not None:
            conn.close()

    if restore_check and not item['errors']:
        try:
            rehearsal = rehearse_restore(latest, full=full, expected_versions=expected_versions)
            item['restore_rehearsal'] = rehearsal
            if rehearsal['status'] != 'ok':
                item['errors'].append('备份恢复演练失败')
        except (OSError, sqlite3.Error, ValueError) as exc:
            item['restore_rehearsal'] = {'status': 'fail', 'error': str(exc)}
            item['errors'].append(f'备份恢复演练异常: {exc}')
    item['status'] = 'fail' if item['errors'] else ('warn' if item['warnings'] else 'ok')
    return item


def run_health(workspace, *, full: bool = False, restore_check: bool = False,
               backup_max_age_hours: float = 48.0) -> dict[str, Any]:
    root = Path(workspace).expanduser().resolve()
    databases = [inspect_database(root / 'predictions' / filename, label,
                                  required=required, full=full)
                 for label, filename, required in DATABASES]
    backup = inspect_backups(root / 'predictions' / 'backups',
                             max_age_hours=backup_max_age_hours,
                             restore_check=restore_check, full=full)
    failed = sum(item['status'] == 'fail' for item in databases) + (backup['status'] == 'fail')
    warned = sum(item['status'] == 'warn' for item in databases) + (backup['status'] == 'warn')
    return {
        'schema': 'storage.health.v3',
        'generated_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
        'workspace': str(root),
        'read_only': True,
        'production_changed': False,
        'full_integrity_check': bool(full),
        'restore_check': bool(restore_check),
        'restore_rehearsal_writes_temp_only': bool(restore_check),
        'overall': 'fail' if failed else ('warn' if warned else 'ok'),
        'summary': {'databases': len(databases), 'ok': len(databases) - sum(
            item['status'] == 'fail' for item in databases) - sum(
            item['status'] == 'warn' for item in databases),
                    'warn': sum(item['status'] == 'warn' for item in databases),
                    'fail': sum(item['status'] == 'fail' for item in databases),
                    'backup_status': backup['status']},
        'databases': databases,
        'backup': backup,
    }

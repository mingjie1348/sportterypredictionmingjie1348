"""Transactional, checksummed schema migrations for SQLite databases."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Mapping, Optional, Sequence, Tuple

from storage.sqlite import transaction


class MigrationError(RuntimeError):
    pass


SCHEMA_VERSION_CATALOG = {
    'portal': 4,
    'historical_base': 2,
    'historical_derived': 3,
    'pred_snapshots': 3,
    'snapshot_archive': 3,
    'hhad_backtest': 1,
    'sim_bets': 3,
    'verification': 1,
    'sporttery_history': 3,
}


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    statements: Tuple[str, ...] = ()
    apply: Optional[Callable[[sqlite3.Connection], None]] = None
    fingerprint: Optional[str] = None

    def __post_init__(self):
        if not isinstance(self.version, int) or self.version < 1:
            raise ValueError('migration version 必须是正整数')
        if not self.name or not re.fullmatch(r'[a-z0-9_]+', self.name):
            raise ValueError('migration name 只能包含小写字母/数字/下划线')
        if bool(self.statements) == bool(self.apply):
            raise ValueError('migration 必须且只能提供 statements 或 apply')
        if self.apply is not None and not self.fingerprint:
            raise ValueError('callable migration 必须提供稳定 fingerprint')
        if any(not isinstance(sql, str) or not sql.strip() for sql in self.statements):
            raise ValueError('migration statement 不能为空')

    @property
    def checksum(self) -> str:
        if self.fingerprint:
            payload = self.fingerprint
        else:
            payload = json.dumps(list(self.statements), ensure_ascii=False, separators=(',', ':'))
        return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def _valid_timestamp(value) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return False
    return parsed.tzinfo is not None


def _check_expected_versions(report: dict, current_versions: Mapping[str, int],
                             expected_versions: Optional[Mapping[str, int]]) -> None:
    report['code_version_check'] = expected_versions is not None
    report['fingerprint_scope'] = 'format_and_versions' if expected_versions is not None else 'format_only'
    report['expected_domains'] = []
    for domain, target in sorted((expected_versions or {}).items()):
        current = current_versions.get(domain, 0)
        status = 'ok'
        if current > target:
            status = 'fail'
            report['errors'].append(f'{domain} 版本 {current} 高于当前代码要求 {target}')
        elif current < target:
            status = 'warn'
            report['warnings'].append(f'{domain} 迁移待应用: 当前 {current}, 当前代码要求 {target}')
        report['expected_domains'].append({
            'domain': domain,
            'status': status,
            'current_version': current,
            'code_version': target,
        })
    report['status'] = 'fail' if report['errors'] else ('warn' if report['warnings'] else 'ok')


def audit_ledger(conn: sqlite3.Connection, *,
                 expected_versions: Optional[Mapping[str, int]] = None) -> dict:
    """Validate migration ledger structure without applying or changing migrations."""
    user_version = int(conn.execute('PRAGMA user_version').fetchone()[0])
    report = {
        'status': 'ok',
        'ledger_present': False,
        'fingerprint_scope': 'format_only',
        'migration_count': 0,
        'user_version': user_version,
        'expected_user_version': 0,
        'domains': [],
        'warnings': [],
        'errors': [],
    }
    has_ledger = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'").fetchone()
    if not has_ledger:
        report['ledger_present'] = False
        if user_version:
            report['errors'].append('数据库已有 user_version 但缺少迁移台账')
        else:
            report['warnings'].append('尚未建立版本化迁移台账')
        _check_expected_versions(report, {}, expected_versions)
        return report

    report['ledger_present'] = True
    rows = conn.execute(
        'SELECT domain, version, name, checksum, applied_at '
        'FROM schema_migrations ORDER BY domain, version').fetchall()
    report['migration_count'] = len(rows)
    if not rows:
        if user_version:
            report['errors'].append('迁移台账为空但 user_version 非零')
        else:
            report['warnings'].append('迁移台账为空，尚未应用任何迁移')
        _check_expected_versions(report, {}, expected_versions)
        return report

    grouped = {}
    seen = set()
    duplicate_domains = set()
    valid_versions = []
    for index, row in enumerate(rows, start=1):
        domain, version, name, checksum, applied_at = row
        if not isinstance(domain, str) or not re.fullmatch(r'[a-z0-9_]+', domain):
            report['errors'].append(f'第 {index} 条迁移的 domain 不合法')
            continue
        if not isinstance(version, int) or isinstance(version, bool) or version < 1:
            report['errors'].append(f'{domain} 的迁移 version 不合法: {version!r}')
            continue
        valid_versions.append(version)
        key = (domain, version)
        if key in seen:
            duplicate_domains.add(domain)
            report['errors'].append(f'{domain} 存在重复迁移版本 {version}')
        seen.add(key)
        grouped.setdefault(domain, []).append((version, name, checksum, applied_at))

    for domain, entries in sorted(grouped.items()):
        versions = sorted({item[0] for item in entries})
        names = [item[1] for item in entries]
        continuous = versions == list(range(1, versions[-1] + 1))
        names_valid = all(isinstance(name, str) and re.fullmatch(r'[a-z0-9_]+', name)
                          for name in names)
        checksums_valid = all(isinstance(item[2], str)
                              and re.fullmatch(r'[0-9a-f]{64}', item[2]) for item in entries)
        timestamps_valid = all(_valid_timestamp(item[3]) for item in entries)
        domain_report = {
            'domain': domain,
            'status': 'ok',
            'current_version': versions[-1],
            'versions': versions,
            'continuous': continuous,
            'names_valid': names_valid,
            'checksums_valid': checksums_valid,
            'timestamps_valid': timestamps_valid,
        }
        if not continuous:
            report['errors'].append(f'{domain} 的迁移版本不连续: {versions}')
        if domain in duplicate_domains:
            domain_report['status'] = 'fail'
        if len(set(names)) != len(names):
            report['errors'].append(f'{domain} 的迁移名称重复')
            domain_report['status'] = 'fail'
        if not names_valid:
            report['errors'].append(f'{domain} 的迁移名称不合法')
            domain_report['status'] = 'fail'
        if not checksums_valid:
            report['errors'].append(f'{domain} 的迁移 checksum 不是 SHA-256 十六进制')
            domain_report['status'] = 'fail'
        if not timestamps_valid:
            report['errors'].append(f'{domain} 的迁移 applied_at 为空、类型或时区不合法')
            domain_report['status'] = 'fail'
        if not continuous:
            domain_report['status'] = 'fail'
        report['domains'].append(domain_report)

    report['expected_user_version'] = max(valid_versions, default=0)
    if user_version != report['expected_user_version']:
        report['errors'].append(
            f"user_version={user_version} 与台账最高版本 "
            f"{report['expected_user_version']} 不一致")
    current_versions = {item['domain']: item['current_version'] for item in report['domains']}
    _check_expected_versions(report, current_versions, expected_versions)
    return report


def migrate(conn: sqlite3.Connection, migrations: Sequence[Migration], *,
            domain: str = 'default', target: Optional[int] = None) -> list[int]:
    """Apply pending migrations atomically; domains allow shared databases."""
    if not domain or not re.fullmatch(r'[a-z0-9_]+', domain):
        raise ValueError('migration domain 只能包含小写字母/数字/下划线')
    items = tuple(sorted(migrations, key=lambda item: item.version))
    if not items:
        raise ValueError('migration 列表不能为空')
    versions = [item.version for item in items]
    if versions != list(range(1, versions[-1] + 1)):
        raise MigrationError('migration version 必须从 1 连续递增')
    if len({item.name for item in items}) != len(items):
        raise MigrationError('migration name 不能重复')
    latest = versions[-1] if target is None else int(target)
    if latest < 0 or (latest and latest not in versions):
        raise MigrationError(f'未知 target version: {latest}')

    with transaction(conn, immediate=True):
        conn.execute('''CREATE TABLE IF NOT EXISTS schema_migrations(
            domain TEXT NOT NULL,
            version INTEGER NOT NULL,
            name TEXT NOT NULL,
            checksum TEXT NOT NULL,
            applied_at TEXT NOT NULL,
            PRIMARY KEY(domain, version)
        )''')
        rows = conn.execute(
            'SELECT version, name, checksum FROM schema_migrations WHERE domain=? ORDER BY version',
            (domain,)).fetchall()
        applied = {int(row[0]): (row[1], row[2]) for row in rows}
        if applied and list(applied) != list(range(1, max(applied) + 1)):
            raise MigrationError(f'{domain} 已存在不连续的迁移记录')
        has_ledger = conn.execute('SELECT 1 FROM schema_migrations LIMIT 1').fetchone()
        if (not applied and not has_ledger
                and conn.execute('PRAGMA user_version').fetchone()[0] != 0):
            raise MigrationError('数据库已有 user_version 但缺少迁移台账, 拒绝自动接管')

        by_version = {item.version: item for item in items}
        for version, (name, checksum) in applied.items():
            item = by_version.get(version)
            if item is None:
                raise MigrationError(f'{domain} 含未知迁移版本 {version}')
            if name != item.name or checksum != item.checksum:
                raise MigrationError(f'{domain} 迁移 {version} 的指纹已变化, 拒绝重复执行')
        current = max(applied, default=0)
        if current > latest:
            raise MigrationError(f'{domain} 当前版本 {current} 高于 target {latest}')

        done = []
        for item in items:
            if not current < item.version <= latest:
                continue
            if item.apply is not None:
                item.apply(conn)
            else:
                for statement in item.statements:
                    conn.execute(statement)
            conn.execute(
                'INSERT INTO schema_migrations(domain, version, name, checksum, applied_at) '
                'VALUES(?,?,?,?,?)',
                (domain, item.version, item.name, item.checksum, _now()))
            done.append(item.version)
        max_version = conn.execute('SELECT COALESCE(MAX(version), 0) FROM schema_migrations').fetchone()[0]
        conn.execute(f'PRAGMA user_version={int(max_version)}')
    return done

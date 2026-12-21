"""Verified online SQLite backups with opt-in retention."""
from __future__ import annotations

import math
import re
import sqlite3
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Mapping, Optional

from storage.migrations import audit_ledger
from storage.sqlite import connect, integrity_check


def _validate_prefix(prefix: str):
    if not re.fullmatch(r'[A-Za-z0-9_-]+', prefix):
        raise ValueError('备份前缀只能包含字母/数字/下划线/短横')


def list_backups(directory, *, prefix: str = 'regression') -> list[Path]:
    _validate_prefix(prefix)
    folder = Path(directory).expanduser().resolve()
    if not folder.is_dir():
        return []
    current = re.compile(rf'^{re.escape(prefix)}_\d{{8}}_\d{{6}}(?:_\d{{6}})?_[0-9a-f]{{6}}\.db$')
    legacy = re.compile(rf'^{re.escape(prefix)}_\d{{8}}_\d{{6}}\.db$')
    backups = [path for path in folder.iterdir()
               if path.is_file() and (current.fullmatch(path.name) or legacy.fullmatch(path.name))]
    return sorted(backups, key=lambda path: (path.stat().st_mtime_ns, path.name))


def backup_database(source, backup_dir, *, prefix: str = 'regression',
                    keep: Optional[int] = None, verify: bool = True) -> Path:
    _validate_prefix(prefix)
    if keep is not None and (not isinstance(keep, int) or isinstance(keep, bool) or keep < 1):
        raise ValueError('keep 必须是正整数')
    source_path = Path(source).expanduser().resolve()
    if not source_path.is_file():
        raise FileNotFoundError(f'数据库不存在: {source_path}')
    directory = Path(backup_dir).expanduser().resolve()
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime('%Y%m%d_%H%M%S_%f') + '_' + uuid.uuid4().hex[:6]
    destination = directory / f'{prefix}_{stamp}.db'

    src = connect(source_path, read_only=True)
    try:
        dst = sqlite3.connect(str(destination), timeout=30)
        try:
            src.backup(dst)
            if verify:
                result = [str(row[0]) for row in dst.execute('PRAGMA quick_check')]
                if result != ['ok']:
                    raise sqlite3.DatabaseError(f'备份完整性检查失败: {result[:3]}')
        finally:
            dst.close()
    finally:
        src.close()

    if not destination.is_file() or destination.stat().st_size == 0:
        destination.unlink(missing_ok=True)
        raise sqlite3.DatabaseError('备份文件为空')
    if keep is not None:
        for old in list_backups(directory, prefix=prefix)[:-keep]:
            try:
                old.unlink()
            except OSError:
                pass
    return destination


def rehearse_restore(source, *, full: bool = False, timeout: float = 30.0,
                     expected_versions: Optional[Mapping[str, int]] = None) -> dict:
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise ValueError('timeout 必须是正数')
    timeout = float(timeout)
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError('timeout 必须是有限正数')
    source_path = Path(source).expanduser().resolve()
    deadline = time.monotonic() + timeout

    def progress(_status, _remaining, _total):
        if time.monotonic() > deadline:
            raise TimeoutError(f'恢复演练超过 {timeout:g} 秒')

    src = connect(source_path, read_only=True)
    try:
        with tempfile.TemporaryDirectory(prefix='sporttery-restore-') as folder:
            restored = Path(folder) / 'restored.db'
            dst = sqlite3.connect(str(restored), timeout=30)
            try:
                src.backup(dst, pages=256, progress=progress)
                checks = integrity_check(dst, full=full)
                migration_audit = audit_ledger(dst, expected_versions=expected_versions)
                violations = [tuple(row) for row in dst.execute('PRAGMA foreign_key_check').fetchmany(101)]
                names = [row[0] for row in dst.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name NOT LIKE 'sqlite_%' ORDER BY name")]
                counts = {}
                for name in names:
                    quoted = '"' + name.replace('"', '""') + '"'
                    counts[name] = int(dst.execute(f'SELECT COUNT(*) FROM {quoted}').fetchone()[0])
            finally:
                dst.close()
    finally:
        src.close()

    return {
        'status': 'fail' if checks != ['ok'] or violations or migration_audit['status'] == 'fail' else 'ok',
        'integrity_check': checks,
        'migration_audit': migration_audit,
        'foreign_key_violations': violations[:100],
        'foreign_key_violations_truncated': len(violations) > 100,
        'table_count': len(counts),
        'row_count': sum(counts.values()),
        'table_counts': counts,
        'temporary': True,
        'timeout_seconds': timeout,
    }

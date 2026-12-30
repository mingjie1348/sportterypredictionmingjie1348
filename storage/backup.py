"""Verified online SQLite backups with opt-in and tiered retention."""
from __future__ import annotations

import json
import math
import re
import sqlite3
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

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
        dst = connect(str(destination), timeout=30, journal_mode='DELETE')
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
            dst = connect(str(restored), timeout=30, journal_mode='DELETE')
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


# P2-2: 分级备份保留 (按前缀/ tiers), 并受全局体积上限约束
TIERED_KEEP = {
    'regression': 3,
    'pred_snapshots': 1,
    'portal': 2,
    'hhad_backtest': 2,
    'historical_odds': 1,
    'pre_migrate': 1,
    'pre_retire': 1,
    'regression_dedup': 1,
}
# 退役业务库的旧副本 (仅 prune_manual=True 时可淘汰)
RETIRED_DB_MARKERS = ('sporttery_history',)
DEFAULT_MAX_BACKUP_BYTES = 50 * 1024 * 1024
_BACKUP_STAMP = re.compile(
    r'^(?P<prefix>[A-Za-z0-9_-]+?)_\d{8}_\d{6}(?:_\d{6})?_[0-9a-f]{6}\.db$')


def _backup_prefix(name: str) -> Optional[str]:
    m = _BACKUP_STAMP.match(name)
    return m.group('prefix') if m else None


def tiered_retention(directory, *, max_total_bytes: int = DEFAULT_MAX_BACKUP_BYTES,
                     keep: Optional[Mapping[str, int]] = None,
                     apply: bool = False,
                     prune_manual: bool = False) -> Dict[str, Any]:
    """分级备份保留: 每类保留最近 N 份, 再按全局体积上限淘汰最旧副本。

    只处理带标准时间戳的 .db 备份; JSON/预演报告/回滚目录一律保留。
    """
    folder = Path(directory).expanduser().resolve()
    if not folder.is_dir():
        return {'ok': True, 'applied': False, 'delete': [], 'before_bytes': 0, 'after_bytes': 0}
    policy = dict(TIERED_KEEP)
    if keep:
        policy.update(keep)
    all_db = [p for p in folder.iterdir() if p.is_file() and p.suffix == '.db']
    before = sum(p.stat().st_size for p in all_db)
    files = [p for p in all_db if _backup_prefix(p.name)]
    manual = [p for p in all_db if p not in files]  # 手工回滚点, 永不自动删除
    groups: Dict[str, List[Path]] = {}
    for p in files:
        prefix = _backup_prefix(p.name)
        groups.setdefault(prefix, []).append(p)
    for items in groups.values():
        items.sort(key=lambda p: (p.stat().st_mtime_ns, p.name))
    protected: set = set() if prune_manual else set(manual)
    to_delete: List[Path] = []
    for prefix, items in groups.items():
        n = int(policy.get(prefix) or next(
            (v for k, v in policy.items() if prefix.startswith(k)), 2))
        protected.update(items[-n:])
        to_delete.extend(items[:-n])
    if prune_manual:
        # 退役库副本不再受保留份数保护
        protected = {p for p in protected
                     if not any(m in p.name for m in RETIRED_DB_MARKERS)}
    total = sum(p.stat().st_size for p in all_db)
    remaining = [p for p in all_db if p not in to_delete]
    remaining.sort(key=lambda p: (p.stat().st_mtime_ns, p.name))
    # 全局上限: 从最旧开始淘汰, 但每类保留份数始终受保护;
    # prune_manual=False 时手工回滚点也受保护
    for p in remaining:
        if total <= max_total_bytes:
            break
        if p in protected:
            continue
        to_delete.append(p)
        total -= p.stat().st_size
    to_delete.sort(key=lambda p: p.name)
    if apply:
        for p in to_delete:
            # 清理可能残留的 WAL/SHM 伴生文件
            for suffix in ('-wal', '-shm'):
                (folder / (p.name + suffix)).unlink(missing_ok=True)
            p.unlink(missing_ok=True)
    after = (sum(p.stat().st_size for p in folder.iterdir()
                 if p.is_file() and p.suffix == '.db') if apply
             else before - sum(p.stat().st_size for p in to_delete))
    return {
        'ok': True,
        'applied': bool(apply),
        'prefixes': {k: len(v) for k, v in groups.items()},
        'delete': [p.name for p in to_delete],
        'delete_count': len(to_delete),
        'before_bytes': before,
        'after_bytes': after,
        'max_total_bytes': max_total_bytes,
    }


def monthly_restore_drill(directory, *, sources: Optional[Mapping[str, Any]] = None,
                          month: Optional[str] = None, report_path=None) -> Dict[str, Any]:
    """月度恢复演练: 对每类最新备份执行临时恢复 + 完整性/迁移台账校验。"""
    from storage.layout import get_layout
    folder = Path(directory).expanduser().resolve()
    month = month or datetime.now().strftime('%Y-%m')
    report: Dict[str, Any] = {
        'month': month,
        'generated_at': datetime.now().astimezone().isoformat(timespec='seconds'),
        'results': {},
        'status': 'ok',
    }
    if sources is None:
        layout = get_layout()
        sources = {label: path for label, path in layout.databases().items()}
    for label, path in sources.items():
        prefix = Path(path).stem
        candidates = list_backups(folder, prefix=prefix)
        if not candidates:
            report['results'][label] = {'status': 'skipped', 'reason': '无备份'}
            continue
        latest = candidates[-1]
        res = rehearse_restore(latest)
        report['results'][label] = {'backup': latest.name, **res}
        if res['status'] != 'ok':
            report['status'] = 'fail'
    target = Path(report_path) if report_path else folder / 'restore_drill.json'
    if target.is_dir():
        target = target / 'restore_drill.json'
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    report['report_path'] = str(target)
    return report

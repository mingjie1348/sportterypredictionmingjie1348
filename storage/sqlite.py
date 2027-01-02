"""SQLite connection and transaction defaults shared by project data stores."""
from __future__ import annotations

import os
import sqlite3
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional


_JOURNAL_MODES = {'WAL', 'DELETE', 'TRUNCATE', 'PERSIST', 'MEMORY'}
_SYNCHRONOUS_MODES = {'OFF', 'NORMAL', 'FULL'}


def _env_number(name: str, default: float, cast) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = cast(raw.strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f'{name} 必须是数值') from exc
    if value < 0:
        raise ValueError(f'{name} 不能为负数')
    return value


def _env_choice(name: str, default: str, allowed: set[str]) -> str:
    value = (os.environ.get(name) or default).strip().upper()
    if value not in allowed:
        raise ValueError(f'{name} 只能是: {"/".join(sorted(allowed))}')
    return value


def read_only_uri(path, *, immutable: bool = False) -> str:
    candidate = Path(path).expanduser().resolve()
    if not candidate.is_file():
        raise FileNotFoundError(f'数据库不存在: {candidate}')
    uri = candidate.as_uri() + '?mode=ro'
    if immutable:
        uri += '&immutable=1'
    return uri


def connect(path, *, read_only: bool = False, timeout: Optional[float] = None,
            busy_timeout: Optional[int] = None, journal_mode: Optional[str] = None,
            synchronous: Optional[str] = None, foreign_keys: bool = False,
            row_factory: Any = None, wal_autocheckpoint: Optional[int] = None,
            immutable: bool = False):
    """Open a configured connection without changing schema or production data."""
    timeout = (_env_number('SPORTTERY_DB_TIMEOUT', 5.0, float)
               if timeout is None else float(timeout))
    busy_timeout = (_env_number('SPORTTERY_DB_BUSY_TIMEOUT_MS', 5000, int)
                    if busy_timeout is None else int(busy_timeout))
    journal_mode = (_env_choice('SPORTTERY_DB_JOURNAL', 'WAL', _JOURNAL_MODES)
                    if journal_mode is None else str(journal_mode).strip().upper())
    synchronous = (_env_choice('SPORTTERY_DB_SYNCHRONOUS', 'NORMAL', _SYNCHRONOUS_MODES)
                   if synchronous is None else str(synchronous).strip().upper())
    if immutable and not read_only:
        raise ValueError('immutable 仅支持只读连接')
    if timeout < 0 or busy_timeout < 0:
        raise ValueError('SQLite 超时不能为负数')
    if journal_mode not in _JOURNAL_MODES:
        raise ValueError(f'不支持的 journal_mode: {journal_mode}')
    if synchronous not in _SYNCHRONOUS_MODES:
        raise ValueError(f'不支持的 synchronous: {synchronous}')

    raw_path = os.fspath(path)
    if read_only:
        conn = sqlite3.connect(read_only_uri(raw_path, immutable=immutable),
                               uri=True, timeout=timeout)
    elif raw_path == ':memory:':
        conn = sqlite3.connect(':memory:', timeout=timeout)
    else:
        candidate = Path(raw_path).expanduser().resolve()
        candidate.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(candidate), timeout=timeout)

    try:
        conn.execute(f'PRAGMA busy_timeout={busy_timeout}')
        if not read_only and raw_path != ':memory:':
            actual = conn.execute(f'PRAGMA journal_mode={journal_mode}').fetchone()[0]
            if str(actual).upper() != journal_mode:
                raise sqlite3.OperationalError(f'journal_mode 切换失败: {actual}')
            checkpoint = (_env_number('SPORTTERY_DB_WAL_AUTOCHECKPOINT', 1000, int)
                          if wal_autocheckpoint is None else int(wal_autocheckpoint))
            conn.execute(f'PRAGMA wal_autocheckpoint={checkpoint}')
        if not immutable:
            conn.execute(f'PRAGMA synchronous={synchronous}')
        conn.execute('PRAGMA foreign_keys=' + ('ON' if foreign_keys else 'OFF'))
        if row_factory is not None:
            conn.row_factory = row_factory
        return conn
    except Exception:
        conn.close()
        raise


def connect_uri(uri: str, *, timeout: Optional[float] = None,
                busy_timeout: Optional[int] = None):
    """打开既有只读 SQLite URI (file:...?mode=ro[&immutable=1]), 共享统一超时配置。"""
    timeout = (_env_number('SPORTTERY_DB_TIMEOUT', 5.0, float)
               if timeout is None else float(timeout))
    busy_timeout = (_env_number('SPORTTERY_DB_BUSY_TIMEOUT_MS', 5000, int)
                    if busy_timeout is None else int(busy_timeout))
    conn = sqlite3.connect(uri, uri=True, timeout=timeout)
    try:
        conn.execute(f'PRAGMA busy_timeout={busy_timeout}')
        return conn
    except Exception:
        conn.close()
        raise


def is_frozen_archive(path, root=None) -> bool:
    """判断库是否属于冻结归档/静态基线 (应只读且 immutable=1)。"""
    from storage.layout import CODE_ROOT
    base = Path(root) if root else CODE_ROOT
    try:
        rel = Path(path).resolve().relative_to(base.resolve())
    except ValueError:
        return False
    return rel.parts[0] in {'baseline', 'archive', 'frozen'}


def active_connect(path, **kwargs):
    """活跃业务库连接: 写走 WAL+NORMAL, 读走 mode=ro。"""
    return connect(path, **kwargs)


def archive_connect(path, **kwargs):
    """冻结归档/静态库连接: mode=ro&immutable=1。"""
    return connect(path, read_only=True, immutable=True, **kwargs)


@contextmanager
def connection(path, **kwargs):
    conn = connect(path, **kwargs)
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def transaction(conn: sqlite3.Connection, *, immediate: bool = False) -> Iterator[None]:
    """Commit on success, roll back on failure, and nest through SAVEPOINT."""
    if conn.in_transaction:
        savepoint = 'storage_' + uuid.uuid4().hex
        conn.execute(f'SAVEPOINT {savepoint}')
        try:
            yield
        except BaseException:
            conn.execute(f'ROLLBACK TO {savepoint}')
            conn.execute(f'RELEASE {savepoint}')
            raise
        else:
            conn.execute(f'RELEASE {savepoint}')
        return

    conn.execute('BEGIN IMMEDIATE' if immediate else 'BEGIN')
    try:
        yield
    except BaseException:
        conn.rollback()
        raise
    else:
        conn.commit()


def integrity_check(conn: sqlite3.Connection, *, full: bool = False) -> list[str]:
    pragma = 'integrity_check' if full else 'quick_check'
    return [str(row[0]) for row in conn.execute(f'PRAGMA {pragma}')]


def checkpoint(conn: sqlite3.Connection, mode: str = 'PASSIVE') -> tuple:
    mode = str(mode).upper()
    if mode not in {'PASSIVE', 'FULL', 'RESTART', 'TRUNCATE'}:
        raise ValueError('checkpoint 模式非法')
    return tuple(conn.execute(f'PRAGMA wal_checkpoint({mode})').fetchone())

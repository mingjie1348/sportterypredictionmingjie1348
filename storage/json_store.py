"""Atomic UTF-8 file writes for JSON artifacts and text reports."""
from __future__ import annotations

import json
import os
import stat
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Optional


_LOCKS = tuple(threading.RLock() for _ in range(64))


def _lock_for(path: Path):
    return _LOCKS[hash(str(path.resolve())) % len(_LOCKS)]


def _sync_directory(path: Path) -> None:
    if os.name == 'nt':
        return
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _atomic_write_text(path, text: str, *, encoding: str = 'utf-8', fsync: bool = True) -> Path:
    candidate = Path(path).expanduser().resolve()
    candidate.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
                mode='w', encoding=encoding, newline='', delete=False,
                dir=str(candidate.parent), prefix=f'.{candidate.name}.', suffix='.tmp') as handle:
            temporary = Path(handle.name)
            handle.write(text)
            handle.flush()
            if fsync:
                os.fsync(handle.fileno())
        if candidate.exists():
            os.chmod(temporary, stat.S_IMODE(candidate.stat().st_mode))
        atomic_replace(temporary, candidate, fsync=False)
        if fsync:
            _sync_directory(candidate.parent)
        return candidate
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


def atomic_replace(source, path, *, fsync: bool = True) -> Path:
    source_path = Path(source).expanduser().resolve()
    candidate = Path(path).expanduser().resolve()
    if source_path.parent != candidate.parent:
        raise ValueError('atomic_replace 要求源文件与目标文件位于同一目录')
    with _lock_for(candidate):
        if fsync:
            with open(source_path, 'r+b') as handle:
                os.fsync(handle.fileno())
        for attempt in range(5):
            try:
                os.replace(source_path, candidate)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.01 * (attempt + 1))
        if fsync:
            _sync_directory(candidate.parent)
    return candidate


def atomic_write_text(path, text: str, *, encoding: str = 'utf-8', fsync: bool = True) -> Path:
    candidate = Path(path).expanduser().resolve()
    with _lock_for(candidate):
        return _atomic_write_text(candidate, text, encoding=encoding, fsync=fsync)


def atomic_write_json(path, payload: Any, *, ensure_ascii: bool = False,
                      indent: Optional[int] = 2, sort_keys: bool = False,
                      default=None, fsync: bool = True) -> Path:
    text = json.dumps(payload, ensure_ascii=ensure_ascii, indent=indent,
                      sort_keys=sort_keys, default=default, allow_nan=False)
    return atomic_write_text(path, text, fsync=fsync)


def read_json(path):
    candidate = Path(path).expanduser().resolve()
    with _lock_for(candidate):
        with open(candidate, 'r', encoding='utf-8') as handle:
            return json.load(handle)

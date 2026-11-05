"""data.cache — 磁盘缓存 + 重试 + 限流

要求（用户偏好）：新增功能必须附带磁盘缓存、请求超时重试、限流保护，
避免超出免费额度。
"""
from __future__ import annotations

import json
import os
import time
from hashlib import md5
from pathlib import Path
from typing import Any, Callable, Optional

from config.settings import SETTINGS


class DiskCache:
    """基于文件的 JSON 磁盘缓存

    用法:
        cache = DiskCache("sporttery_results")
        data = cache.get("key")
        if data is None:
            data = fetch(...)
            cache.set("key", data, ttl=3600)
    """

    def __init__(self, namespace: str, base_dir: Optional[Path] = None):
        self.base_dir = (base_dir or SETTINGS.predictions_dir) / ".cache" / namespace
        self.base_dir.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        safe = md5(key.encode("utf-8")).hexdigest()
        return self.base_dir / f"{safe}.json"

    def get(self, key: str, ttl: float = 0) -> Optional[Any]:
        """读取缓存，ttl>0 时检查过期（秒）"""
        p = self._path(key)
        if not p.exists():
            return None
        if ttl > 0 and (time.time() - p.stat().st_mtime) > ttl:
            return None
        try:
            with open(p, "r", encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            return None

    def set(self, key: str, value: Any) -> None:
        p = self._path(key)
        tmp = p.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(value, f, ensure_ascii=False)
        os.replace(tmp, p)


def with_retry(
    func: Callable,
    *args,
    max_retries: int = 3,
    timeout: int = 15,
    backoff: float = 2.0,
    **kwargs,
):
    """带指数退避的重试包装器

    Args:
        func: 要执行的函数
        max_retries: 最大重试次数
        timeout: 单次超时（秒），透传给 func
        backoff: 退避基数（第 n 次等待 backoff^n 秒）
    """
    last_exc = None
    for attempt in range(max_retries):
        try:
            return func(*args, timeout=timeout, **kwargs)
        except Exception as e:
            last_exc = e
            if attempt < max_retries - 1:
                time.sleep(backoff ** (attempt + 1))
    raise last_exc  # type: ignore


class RateLimiter:
    """简单的令牌桶限流器

    用法:
        rl = RateLimiter(max_rate=2.0)  # 每秒最多 2 次
        rl.wait()  # 必要时阻塞
        do_request()
    """

    def __init__(self, max_rate: float):
        self.min_interval = 1.0 / max_rate
        self._last = 0.0

    def wait(self) -> None:
        now = time.monotonic()
        elapsed = now - self._last
        if elapsed < self.min_interval:
            time.sleep(self.min_interval - elapsed)
        self._last = time.monotonic()

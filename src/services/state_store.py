# -*- coding: utf-8 -*-
"""可插拔状态与限流存储抽象（单机零依赖默认内存，生产配置 REDIS_URL 自动切换）。"""
from __future__ import annotations

import os
import threading
import time
from typing import Dict, Optional, Protocol, Tuple


class StateStore(Protocol):
    def get(self, key: str) -> Optional[str]: ...
    def set(self, key: str, value: str, *, ttl_s: Optional[int] = None) -> None: ...
    def delete(self, key: str) -> None: ...
    def incr_with_window(self, key: str, *, window_s: int) -> int: ...


class InMemoryStateStore:
    """线程安全内存实现（单机部署默认）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._kv: Dict[str, Tuple[str, Optional[float]]] = {}
        self._counters: Dict[str, Tuple[int, float]] = {}

    def get(self, key: str) -> Optional[str]:
        now = time.monotonic()
        with self._lock:
            item = self._kv.get(key)
            if item is None:
                return None
            val, exp = item
            if exp is not None and now >= exp:
                self._kv.pop(key, None)
                return None
            return val

    def set(self, key: str, value: str, *, ttl_s: Optional[int] = None) -> None:
        exp = (time.monotonic() + ttl_s) if ttl_s is not None else None
        with self._lock:
            self._kv[key] = (value, exp)

    def delete(self, key: str) -> None:
        with self._lock:
            self._kv.pop(key, None)
            self._counters.pop(key, None)

    def incr_with_window(self, key: str, *, window_s: int) -> int:
        now = time.monotonic()
        with self._lock:
            item = self._counters.get(key)
            if item is None or now >= item[1]:
                self._counters[key] = (1, now + window_s)
                return 1
            cnt, exp = item
            cnt += 1
            self._counters[key] = (cnt, exp)
            return cnt


class RedisStateStore:
    """可选 Redis 后端（仅在配置 REDIS_URL 且安装 redis 包时实例化）。"""

    def __init__(self, url: str) -> None:  # pragma: no cover
        try:
            import redis  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError("配置了 REDIS_URL，但未安装 redis 包：请先执行 pip install redis") from exc
        self._client = redis.from_url(url, decode_responses=True)

    def get(self, key: str) -> Optional[str]:  # pragma: no cover
        val = self._client.get(key)
        return None if val is None else str(val)

    def set(self, key: str, value: str, *, ttl_s: Optional[int] = None) -> None:  # pragma: no cover
        if ttl_s is not None:
            self._client.setex(key, ttl_s, value)
        else:
            self._client.set(key, value)

    def delete(self, key: str) -> None:  # pragma: no cover
        self._client.delete(key)

    def incr_with_window(self, key: str, *, window_s: int) -> int:  # pragma: no cover
        val = int(self._client.incr(key))
        if val == 1:
            self._client.expire(key, window_s)
        return val


def build_state_store(redis_url: Optional[str] = None) -> StateStore:
    url = (redis_url if redis_url is not None else os.getenv("REDIS_URL", "")).strip()
    if url:
        return RedisStateStore(url)
    return InMemoryStateStore()

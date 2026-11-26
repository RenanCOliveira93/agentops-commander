"""Per-thread run lock: only one worker may advance a given incident thread at a time (docs/adr/0015).

The lock is held while the graph *runs* and released when it pauses (interrupt) or finishes. It is not held while
waiting for a human.
"""

from __future__ import annotations

import secrets
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Protocol


class LockNotAcquired(RuntimeError):
    pass


class RunLock(Protocol):
    @contextmanager
    def hold(self, thread_id: str, *, wait_s: float = 10.0) -> Iterator[None]: ...


class InMemoryRunLock:
    def __init__(self) -> None:
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()

    @contextmanager
    def hold(self, thread_id: str, *, wait_s: float = 10.0) -> Iterator[None]:
        with self._guard:
            lock = self._locks.setdefault(thread_id, threading.Lock())
        if not lock.acquire(timeout=wait_s):
            raise LockNotAcquired(thread_id)
        try:
            yield
        finally:
            lock.release()


# Release only if we still own the lock (the token matches); otherwise another worker took it after our TTL expired.
_RELEASE_LUA = "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end"


class RedisRunLock:
    def __init__(self, url: str, *, ttl_ms: int = 120_000) -> None:
        import redis  # optional dependency path

        self._redis = redis.Redis.from_url(url)
        self._ttl_ms = ttl_ms

    @contextmanager
    def hold(self, thread_id: str, *, wait_s: float = 10.0) -> Iterator[None]:
        key = f"agentops:runlock:{thread_id}"
        token = secrets.token_hex(16)
        deadline = time.monotonic() + wait_s
        while not self._redis.set(key, token, nx=True, px=self._ttl_ms):
            if time.monotonic() >= deadline:
                raise LockNotAcquired(thread_id)
            time.sleep(0.05)
        try:
            yield
        finally:
            self._redis.eval(_RELEASE_LUA, 1, key, token)

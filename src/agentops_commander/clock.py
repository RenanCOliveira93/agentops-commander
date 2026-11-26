"""Clock abstraction.

Every node, the tool executor and the approval expiry read time from a ``Clock`` instead of ``datetime.now()``. In
the API the clock is the system clock; in the simulator it is a virtual clock that advances when a tool "takes"
time or the executor backs off, which makes runs fast and time-based metrics (time to diagnose) reproducible.
"""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime, timedelta
from typing import Protocol


class Clock(Protocol):
    def now(self) -> datetime: ...

    def sleep(self, seconds: float) -> None: ...

    def advance(self, seconds: float) -> None:
        """Account for time spent elsewhere (simulated latency). A no-op on the system clock."""
        ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)

    def sleep(self, seconds: float) -> None:
        if seconds > 0:
            time.sleep(seconds)

    def advance(self, seconds: float) -> None:
        return None


class SimClock:
    """Virtual time. ``sleep`` and ``advance`` move time forward instantly. Thread-safe."""

    def __init__(self, start: datetime | None = None) -> None:
        self._now = start or datetime(2026, 11, 2, 9, 0, tzinfo=UTC)
        self._lock = threading.Lock()

    def now(self) -> datetime:
        with self._lock:
            return self._now

    def sleep(self, seconds: float) -> None:
        self.advance(seconds)

    def advance(self, seconds: float) -> None:
        if seconds <= 0:
            return
        with self._lock:
            self._now = self._now + timedelta(seconds=seconds)


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))

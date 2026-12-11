"""Clock protocol (now_utc, monotonic) with SystemClock and FakeClock.

Core logic never reads time directly; the clock is always injected (ARCHITECTURE §18).
Monotonic time is for leases, deadlines, timeouts and rate limits; UTC is for the audit, reports
and policy time windows.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from typing import Protocol


class Clock(Protocol):
    """Source of wall-clock (UTC) and monotonic time."""

    def now_utc(self) -> datetime:
        """The current time as a timezone-aware UTC datetime."""
        ...

    def monotonic(self) -> float:
        """Seconds on a clock that never goes backwards (arbitrary origin)."""
        ...


class SystemClock:
    """The real clock."""

    def now_utc(self) -> datetime:
        return datetime.now(UTC)

    def monotonic(self) -> float:
        return time.monotonic()


def _aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("FakeClock needs a timezone-aware datetime")
    return value.astimezone(UTC)


class FakeClock:
    """A manually driven clock for tests. `advance()` moves wall and monotonic time together."""

    def __init__(self, utc: datetime | None = None, mono: float = 0.0) -> None:
        self._utc = _aware_utc(utc) if utc is not None else datetime(2026, 1, 1, tzinfo=UTC)
        self._mono = mono

    def now_utc(self) -> datetime:
        return self._utc

    def monotonic(self) -> float:
        return self._mono

    def advance(self, delta: float | timedelta) -> None:
        """Move both clocks forward by `delta` seconds (or a timedelta). Never backwards."""
        seconds = delta.total_seconds() if isinstance(delta, timedelta) else float(delta)
        if seconds < 0:
            raise ValueError("FakeClock cannot go backwards")
        self._mono += seconds
        self._utc += timedelta(seconds=seconds)

    def set_utc(self, utc: datetime) -> None:
        """Jump the wall clock (like an NTP correction). Monotonic time is unchanged."""
        self._utc = _aware_utc(utc)

"""Clock protocol, SystemClock and FakeClock (ARCHITECTURE §18, TEST_PLAN §2)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest

from benchwarden.clock import Clock, FakeClock, SystemClock


def test_system_clock_is_utc_and_monotonic() -> None:
    clock: Clock = SystemClock()
    now = clock.now_utc()
    assert now.tzinfo is UTC
    a = clock.monotonic()
    b = clock.monotonic()
    assert b >= a


def test_fake_clock_defaults() -> None:
    clock = FakeClock()
    assert clock.now_utc() == datetime(2026, 1, 1, tzinfo=UTC)
    assert clock.monotonic() == 0.0


def test_fake_clock_advance_moves_both_clocks() -> None:
    clock = FakeClock(datetime(2026, 3, 1, 12, 0, tzinfo=UTC), mono=100.0)
    clock.advance(1.5)
    assert clock.monotonic() == 101.5
    assert clock.now_utc() == datetime(2026, 3, 1, 12, 0, 1, 500000, tzinfo=UTC)
    clock.advance(timedelta(minutes=2))
    assert clock.monotonic() == 221.5
    assert clock.now_utc() == datetime(2026, 3, 1, 12, 2, 1, 500000, tzinfo=UTC)


def test_fake_clock_rejects_going_backwards() -> None:
    clock = FakeClock()
    with pytest.raises(ValueError, match="backwards"):
        clock.advance(-1)


def test_fake_clock_set_utc_leaves_monotonic_alone() -> None:
    clock = FakeClock(mono=5.0)
    clock.set_utc(datetime(2026, 10, 25, 0, 30, tzinfo=UTC))
    assert clock.now_utc() == datetime(2026, 10, 25, 0, 30, tzinfo=UTC)
    assert clock.monotonic() == 5.0


def test_fake_clock_normalizes_aware_times_to_utc() -> None:
    plus2 = timezone(timedelta(hours=2))
    clock = FakeClock(datetime(2026, 6, 1, 14, 0, tzinfo=plus2))
    assert clock.now_utc() == datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    assert clock.now_utc().tzinfo is UTC


@pytest.mark.parametrize("method", ["init", "set_utc"])
def test_fake_clock_rejects_naive_times(method: str) -> None:
    naive = datetime(2026, 1, 1)  # deliberately naive
    with pytest.raises(ValueError, match="timezone-aware"):
        if method == "init":
            FakeClock(naive)
        else:
            FakeClock().set_utc(naive)

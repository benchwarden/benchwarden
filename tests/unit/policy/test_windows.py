"""Time windows: timezone, midnight wrap, 24:00 and DST (POL-9, POLICY_SPEC §6.4).

Europe/Berlin 2026: clocks spring forward on Sun 29 March 02:00 CET -> 03:00 CEST (01:00 UTC) and
fall back on Sun 25 October 03:00 CEST -> 02:00 CET (01:00 UTC).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from benchwarden.config.policy import WindowEntry
from benchwarden.core.policy.windows import WindowSpan, compile_window, window_active

BERLIN = ZoneInfo("Europe/Berlin")


def spans(*entries: dict[str, Any]) -> tuple[WindowSpan, ...]:
    return compile_window([WindowEntry.model_validate(e) for e in entries])


def local(*args: int) -> datetime:
    """A Berlin wall time (fold=0) as an aware UTC instant."""
    return datetime(*args, tzinfo=BERLIN).astimezone(UTC)


def utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=UTC)


LAB = spans({"days": ["mon", "tue", "wed", "thu", "fri"], "from": "08:00", "to": "18:00"})
NIGHTS = spans(
    {"days": ["mon", "tue", "wed", "thu", "fri"], "from": "18:00", "to": "07:00"},
    {"days": ["sat", "sun"], "from": "00:00", "to": "24:00"},
)


def test_compile_window() -> None:
    assert (
        WindowSpan(days=frozenset({0, 1, 2, 3, 4}), start_min=18 * 60, end_min=7 * 60),
        WindowSpan(days=frozenset({5, 6}), start_min=0, end_min=24 * 60),
    ) == NIGHTS
    assert NIGHTS[0].wraps and not NIGHTS[1].wraps and not LAB[0].wraps


@pytest.mark.parametrize(
    ("at", "active"),
    [
        (local(2026, 10, 1, 7, 59), False),  # Thursday
        (local(2026, 10, 1, 8, 0), True),  # from is inclusive
        (local(2026, 10, 1, 17, 59, 59), True),
        (local(2026, 10, 1, 18, 0), False),  # to is exclusive
        (local(2026, 10, 3, 12, 0), False),  # Saturday
    ],
)
def test_plain_interval_half_open(at: datetime, active: bool) -> None:
    assert window_active(LAB, BERLIN, at) is active


@pytest.mark.parametrize(
    ("at", "active"),
    [
        (local(2026, 10, 2, 17, 59), False),  # Friday before the night
        (local(2026, 10, 2, 23, 0), True),
        (local(2026, 10, 3, 3, 0), True),  # Saturday: Friday's night and the weekend entry
        (local(2026, 10, 4, 23, 59), True),  # Sunday, weekend entry
        # Monday 03:00: Sunday is not in the night entry's days and the weekend entry ends at
        # Monday 00:00, so this is outside. `days` names the day the interval starts.
        (local(2026, 10, 5, 3, 0), False),
        (local(2026, 10, 6, 3, 0), True),  # Tuesday 03:00, Monday's night
        (local(2026, 10, 6, 7, 0), False),  # wrap end is exclusive
    ],
)
def test_midnight_wrap(at: datetime, active: bool) -> None:
    assert window_active(NIGHTS, BERLIN, at) is active


def test_24_00_is_end_of_day() -> None:
    sat = spans({"days": ["sat"], "from": "00:00", "to": "24:00"})
    assert window_active(sat, BERLIN, local(2026, 10, 3, 0, 0))
    assert window_active(sat, BERLIN, local(2026, 10, 3, 23, 59, 59))
    assert not window_active(sat, BERLIN, local(2026, 10, 4, 0, 0))
    assert not window_active(sat, BERLIN, local(2026, 10, 2, 23, 59, 59))


def test_evening_to_24_00() -> None:
    eve = spans({"days": ["fri"], "from": "20:00", "to": "24:00"})
    assert window_active(eve, BERLIN, local(2026, 10, 2, 23, 30))
    assert not window_active(eve, BERLIN, local(2026, 10, 3, 0, 0))


def test_utc_timezone() -> None:
    w = spans({"days": ["thu"], "from": "10:00", "to": "11:00"})
    assert window_active(w, ZoneInfo("UTC"), utc(2026, 10, 1, 10, 30))
    assert not window_active(w, ZoneInfo("UTC"), utc(2026, 10, 1, 11, 0))
    # The same instant is 12:30 in Berlin, so outside there.
    assert not window_active(w, BERLIN, utc(2026, 10, 1, 10, 30))


# ---------------------------------------------------------------------------- DST: spring
def test_spring_boundary_in_gap_starts_at_first_existing_time() -> None:
    # 02:30 does not exist on 29 March; the window starts when the clock jumps to 03:00 CEST.
    w = spans({"days": ["sun"], "from": "02:30", "to": "04:00"})
    assert not window_active(w, BERLIN, utc(2026, 3, 29, 0, 59, 59))  # 01:59:59 CET
    assert window_active(w, BERLIN, utc(2026, 3, 29, 1, 0))  # 03:00 CEST
    assert window_active(w, BERLIN, utc(2026, 3, 29, 1, 59))  # 03:59 CEST
    assert not window_active(w, BERLIN, utc(2026, 3, 29, 2, 0))  # 04:00 CEST


def test_spring_window_entirely_in_gap_never_matches() -> None:
    w = spans({"days": ["sun"], "from": "02:10", "to": "02:50"})
    t = utc(2026, 3, 28, 23, 0)
    while t < utc(2026, 3, 29, 4, 0):
        assert not window_active(w, BERLIN, t), t
        t += timedelta(minutes=5)


def test_spring_night_is_one_hour_shorter() -> None:
    w = spans({"days": ["sat"], "from": "22:00", "to": "06:00"})
    assert window_active(w, BERLIN, utc(2026, 3, 28, 21, 0))  # 22:00 CET
    assert window_active(w, BERLIN, utc(2026, 3, 29, 3, 59))  # 05:59 CEST
    assert not window_active(w, BERLIN, utc(2026, 3, 29, 4, 0))  # 06:00 CEST
    assert not window_active(w, BERLIN, utc(2026, 3, 28, 20, 59))


# ---------------------------------------------------------------------------- DST: autumn
def test_autumn_ambiguous_boundaries_use_first_occurrence() -> None:
    # 02:30 happens twice on 25 October; fold=0 picks the first (CEST, 00:30 UTC).
    w = spans({"days": ["sun"], "from": "02:30", "to": "03:30"})
    assert not window_active(w, BERLIN, utc(2026, 10, 25, 0, 29))  # 02:29 CEST
    assert window_active(w, BERLIN, utc(2026, 10, 25, 0, 30))  # first 02:30 (CEST)
    assert window_active(w, BERLIN, utc(2026, 10, 25, 1, 15))  # second 02:15 (CET)
    assert window_active(w, BERLIN, utc(2026, 10, 25, 2, 29))  # 03:29 CET
    assert not window_active(w, BERLIN, utc(2026, 10, 25, 2, 30))  # 03:30 CET


def test_autumn_window_ending_in_repeated_hour_ends_at_first_pass() -> None:
    w = spans({"days": ["sun"], "from": "00:00", "to": "02:30"})
    assert window_active(w, BERLIN, utc(2026, 10, 25, 0, 29))  # 02:29 CEST
    assert not window_active(w, BERLIN, utc(2026, 10, 25, 0, 30))  # first 02:30
    assert not window_active(w, BERLIN, utc(2026, 10, 25, 1, 15))  # second 02:15 (CET)


def test_autumn_night_is_one_hour_longer() -> None:
    w = spans({"days": ["sat"], "from": "22:00", "to": "06:00"})
    assert window_active(w, BERLIN, utc(2026, 10, 24, 20, 0))  # 22:00 CEST
    assert window_active(w, BERLIN, utc(2026, 10, 25, 4, 59))  # 05:59 CET
    assert not window_active(w, BERLIN, utc(2026, 10, 25, 5, 0))  # 06:00 CET

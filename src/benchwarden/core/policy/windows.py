"""Time-window evaluation in the policy timezone (zoneinfo, midnight wrap, DST).

Semantics (POLICY_SPEC §6.4, ADR-0014):
- An entry `{days, from, to}` is the half-open interval [from, to) in local wall time, starting
  on each of `days`. If `from > to` it wraps midnight and ends on the next day; `to: "24:00"`
  means the next day at 00:00.
- Interval boundaries are turned into instants. A boundary that falls in a DST gap (a wall time
  that does not exist) moves to the first existing time after the gap. An ambiguous boundary (a
  wall time that happens twice) uses its first occurrence (`fold=0`).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from types import MappingProxyType
from zoneinfo import ZoneInfo

from benchwarden.config.policy import WindowEntry

_DAYS: MappingProxyType[str, int] = MappingProxyType(
    {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
)
_END_OF_DAY = 24 * 60
# Longest search for the end of a DST gap. Real gaps are at most a day (e.g. Samoa 2011).
_MAX_GAP_MINUTES = 48 * 60


@dataclass(frozen=True, slots=True)
class WindowSpan:
    """One compiled window entry: weekdays (Mon=0) and minutes since local midnight."""

    days: frozenset[int]
    start_min: int
    end_min: int  # 1440 for "24:00"

    @property
    def wraps(self) -> bool:
        return self.end_min <= self.start_min


def _minutes(clock: str) -> int:
    hours, minutes = clock.split(":")
    return int(hours) * 60 + int(minutes)


def compile_window(entries: Iterable[WindowEntry]) -> tuple[WindowSpan, ...]:
    """Pre-parse the entries of one named window."""
    return tuple(
        WindowSpan(frozenset(_DAYS[d] for d in e.days), _minutes(e.from_), _minutes(e.to))
        for e in entries
    )


def _instant(day: date, minutes: int, tz: ZoneInfo) -> datetime:
    """The UTC instant of local wall time `day` + `minutes` (gap → first existing time)."""
    naive = datetime.combine(day, time()) + timedelta(minutes=minutes)
    for step in range(_MAX_GAP_MINUTES + 1):
        candidate = naive + timedelta(minutes=step)
        aware = candidate.replace(tzinfo=tz, fold=0)
        instant = aware.astimezone(UTC)
        if instant.astimezone(tz).replace(tzinfo=None) == candidate:
            return instant
    raise ValueError(  # pragma: no cover - no real time zone has a gap this long
        f"no valid local time near {naive.isoformat()} in {tz.key}"
    )


def window_active(spans: Iterable[WindowSpan], tz: ZoneInfo, at: datetime) -> bool:
    """True if the aware instant `at` lies inside any of the window's entries."""
    today = at.astimezone(tz).date()
    for span in spans:
        # An interval that started yesterday can still be running (wrap or "24:00").
        for day in (today - timedelta(days=1), today):
            if day.weekday() not in span.days:
                continue
            start = _instant(day, span.start_min, tz)
            end_day = day + timedelta(days=1) if span.wraps else day
            end = _instant(end_day, span.end_min, tz)
            if start <= at < end:
                return True
    return False

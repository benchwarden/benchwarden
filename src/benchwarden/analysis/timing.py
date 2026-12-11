"""Cycle and gap rules shared by the summary (`gaps`) and triage (`missing`, `late`), so the two
never contradict each other.

The cycle of a (channel, id, id type) is the DBC's `GenMsgCycleTime` when the DBC gives one,
else the median gap between its frames (with at least 3 frames, `MIN_FRAMES_OBSERVED`).
Cycles under 50 µs (`MIN_CYCLE_S`) are not checked: no CAN message is that frequent, and such a
median comes from bursts or duplicate timestamps.

With `r` = gap / cycle, a gap is irregular when `r >= LATE_FACTOR` (1.5). Then:

- if the next gap is short (`r_next < SHORT_FACTOR`, 0.75): the schedule caught up, so the two
  gaps span `floor(r + r_next + 0.5)` cycles where two frames were expected: `that - 2` frames
  are missing; 0 missing means the frame was `late`;
- otherwise `floor(r + 0.5) - 1` frames are `missing` (at least 1).

Rounding half up on the ratio absorbs float error and jitter (a dropped frame gives r = 2 ±
jitter, never "late"), and a delayed frame (gaps 1.6 then 0.4 cycles) is late, not missing. The
last gap of an id has no next gap and is judged on its own.
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Iterator, Sequence
from typing import Literal

LATE_FACTOR = 1.5
SHORT_FACTOR = 0.75
MIN_FRAMES_OBSERVED = 3
MIN_CYCLE_S = 5e-5

CycleSource = Literal["dbc", "observed"]


def median_gap(ts: Sequence[float]) -> float:
    """The median gap of sorted timestamps (at least 2)."""
    deltas = sorted(b - a for a, b in itertools.pairwise(ts))
    mid = len(deltas) // 2
    return deltas[mid] if len(deltas) % 2 else (deltas[mid - 1] + deltas[mid]) / 2


def cycle_of(ts: Sequence[float], dbc_cycle_ms: float | None) -> tuple[float, CycleSource] | None:
    """(cycle in seconds, its source), or None when the id is not checked."""
    if dbc_cycle_ms is not None:
        cycle, source = dbc_cycle_ms / 1000, "dbc"
    elif len(ts) >= MIN_FRAMES_OBSERVED:
        cycle, source = median_gap(ts), "observed"
    else:
        return None
    if not cycle >= MIN_CYCLE_S:
        return None
    return cycle, source  # type: ignore[return-value]  # source is one of the two literals


def irregular_gaps(ts: Sequence[float], cycle: float) -> Iterator[tuple[int, bool, int]]:
    """Each irregular gap of sorted timestamps as (index of the frame that ends it, late?,
    missing frames). Pure; linear in `len(ts)`."""
    threshold = LATE_FACTOR * cycle
    n = len(ts)
    for i in range(1, n):
        gap = ts[i] - ts[i - 1]
        if gap < threshold:
            continue
        r = gap / cycle
        if i + 1 < n:
            r_next = (ts[i + 1] - ts[i]) / cycle
            if r_next < SHORT_FACTOR:
                missing = math.floor(r + r_next + 0.5) - 2
                yield i, missing == 0, missing
                continue
        yield i, False, math.floor(r + 0.5) - 1

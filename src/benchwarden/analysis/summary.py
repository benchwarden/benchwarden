"""Trace summary (RPT-4, `can_trace_summary`): per (channel, id, id type) the frame count,
rate, smallest and largest gap and first/last timestamp, plus the gaps in which frames went
missing (the rule of `timing.py`, the same as triage's `missing`), at most `Limits.max_gaps`.
Error frames are counted, not attributed to an id. `duration_s` spans all frames.

Rates are `(count - 1) / (last - first)`: the frame rate over the id's own span.
"""

from __future__ import annotations

import itertools
from collections.abc import Iterable

from benchwarden.analysis.collect import Collected, KeyData, collect
from benchwarden.analysis.dbc import Dbc
from benchwarden.analysis.limits import DEFAULT_LIMITS, Limits
from benchwarden.analysis.model import MIN_SPAN_S, Frame, Gap, IdStats, TraceSummary
from benchwarden.analysis.timing import cycle_of, irregular_gaps


def _key_order(key: tuple[str | None, int, bool]) -> tuple[int, bool, str]:
    channel, can_id, extended = key
    return can_id, extended, channel or ""


def summarize_trace(
    frames: Iterable[Frame], dbc: Dbc | None = None, *, limits: Limits | None = None
) -> TraceSummary:
    """Summarise `frames` (one pass). With a DBC, ids get their message `name` and its
    `GenMsgCycleTime` as the cycle for the gap rule. Pure."""
    lim = limits or DEFAULT_LIMITS
    collected = collect(frames, max_ids=lim.max_ids, max_refs=lim.max_refs)
    return summary_of(collected, dbc, lim)


def summary_of(collected: Collected, dbc: Dbc | None, lim: Limits) -> TraceSummary:
    """The summary of collected frames (shared with `analyze_trace`)."""
    per_id: list[IdStats] = []
    gaps: list[Gap] = []
    omitted_gaps = 0
    for key in sorted(collected.keys, key=_key_order):
        channel, can_id, extended = key
        data: KeyData = collected.keys[key]
        data.sort()
        ts = data.stamps
        info = dbc.message(can_id, extended) if dbc is not None else None
        span = ts[-1] - ts[0]
        deltas = [b - a for a, b in itertools.pairwise(ts)] if len(ts) > 1 else []
        per_id.append(
            IdStats(
                can_id=can_id,
                extended=extended,
                channel=channel,
                count=len(ts),
                rate_hz=(len(ts) - 1) / span if span >= MIN_SPAN_S else None,
                min_gap_ms=min(deltas) * 1000 if deltas else None,
                max_gap_ms=max(deltas) * 1000 if deltas else None,
                first_ts=ts[0],
                last_ts=ts[-1],
                name=info.name if info is not None else None,
            )
        )
        cycle = cycle_of(ts, info.cycle_time_ms if info is not None else None)
        if cycle is None:
            continue
        for i, late, missing in irregular_gaps(ts, cycle[0]):
            if late:
                continue
            if len(gaps) >= lim.max_gaps:
                omitted_gaps += 1
                continue
            gaps.append(
                Gap(
                    can_id,
                    extended,
                    channel,
                    ts[i],
                    (ts[i] - ts[i - 1]) * 1000,
                    cycle[0] * 1000,
                    missing,
                )
            )
    first, last = collected.first, collected.last
    return TraceSummary(
        duration_s=(last - first) if first is not None and last is not None else 0.0,
        frames=collected.frames,
        per_id=tuple(per_id),
        error_frames=collected.error_count,
        gaps=tuple(gaps),
        truncated=collected.truncated,
        omitted_ids=collected.omitted_ids,
        omitted_id_frames=collected.omitted_id_frames,
        omitted_gaps=omitted_gaps,
    )

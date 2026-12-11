"""Signal checks for failure triage: out-of-range, stuck, supply dips, states the passing run
reached, and per-signal statistics for the comparison (rules in `failure.py`). Internal.
"""

from __future__ import annotations

import itertools
import operator
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import cast

from benchwarden.analysis.collect import Key
from benchwarden.analysis.dbc import MessageInfo, SignalInfo
from benchwarden.analysis.events import (
    DIP_V,
    MAX_PER_SOURCE,
    NOMINAL_V,
    STEP_V,
    STUCK_MIN_FRAMES,
    Event,
    Ticker,
    TraceData,
)
from benchwarden.analysis.report import (
    MessageRef,
    duration,
    is_invalid_label,
    number,
    plural_frames,
    secs,
    value_range,
    with_unit,
)
from benchwarden.analysis.signals import (
    Column,
    Decoder,
    supply_factor,
)


@dataclass
class SignalStats:
    """A signal over a whole trace (for the comparison and the reference checks)."""

    lo: float
    hi: float
    varied: bool
    raw_seen: frozenset[int] = frozenset()  # labelled signals: every raw value
    first_seen: Mapping[int, float] = field(default_factory=dict)  # labelled: first time


SigId = tuple[int, bool, str]  # (id, extended, signal name): channels may differ between runs


def _signals(
    tr: TraceData, ticker: Ticker
) -> Iterable[tuple[Key, MessageInfo, Decoder, SignalInfo, Column]]:
    """Every decodable signal of every DBC message in the trace, one column at a time."""
    if tr.dbc is None or tr.collected.payloads_dropped:
        return
    for key in tr.ordered_keys():
        info = tr.info(key)
        data = tr.collected.keys[key]
        if info is None or not data.payload:
            continue
        ticker()
        decoder = Decoder(data, info)
        for signal in info.signals:
            column = decoder.column(signal)
            if column is not None and column.values:
                yield key, info, decoder, signal, column


def _stats(column: Column, signal: SignalInfo, *, first_seen: bool = False) -> SignalStats:
    """Range and variation; with `first_seen`, the first column index of each labelled value
    (`list.index` runs in C and stops at the first match)."""
    values = column.values
    lo, hi = min(values), max(values)
    stats = SignalStats(float(lo), float(hi), lo != hi)
    if signal.choice_labels and not signal.is_float:
        raw = cast("list[int]", column.raw)
        stats.raw_seen = frozenset(raw)
        if first_seen:
            seen = [v for v, _ in signal.choice_labels if v in stats.raw_seen][:32]
            stats.first_seen = {v: float(raw.index(v)) for v in seen}
    return stats


def reference_stats(tr: TraceData, ticker: Ticker) -> dict[SigId, SignalStats]:
    """Every decodable signal of the passing reference: its range, whether it varied, and when
    each labelled value first occurred (seconds on the reference's axis)."""
    out: dict[SigId, SignalStats] = {}
    for key, _, decoder, signal, column in _signals(tr, ticker):
        sid = (key[1], key[2], signal.name)
        if sid in out:
            continue  # the first channel carrying the id
        stats = _stats(column, signal, first_seen=True)
        ts = decoder.key.stamps
        # first_seen holds column indices: turn them into times on the reference's axis
        stats.first_seen = {
            v: ts[column.positions[int(i)]] - tr.t0 for v, i in stats.first_seen.items()
        }
        out[sid] = stats
    return out


def _label_of(signal: SignalInfo, raw: int | float) -> str | None:
    for value, label in signal.choice_labels:
        if value == raw:
            return label
    return None


def _runs(flags: Sequence[int]) -> list[tuple[int, int]]:
    """(first, last) column indices of runs of consecutive indices in a sorted list."""
    runs: list[tuple[int, int]] = []
    for j in flags:
        if runs and j == runs[-1][1] + 1:
            runs[-1] = (runs[-1][0], j)
        else:
            runs.append((j, j))
    return runs


def _others_changed(decoder: Decoder, signal: SignalInfo, column: Column, a: int, b: int) -> bool:
    """Whether the message's bits outside `signal` changed over column indices a..b."""
    rows = decoder.rows
    if rows is None:
        return False
    if signal.little_endian:
        shift = signal.start
    else:
        shift = 8 * decoder.key.width - signal.network_start - signal.length
        rows = decoder.big_rows()
    clear = ~(((1 << signal.length) - 1) << shift)
    seen = {rows[column.positions[j]] & clear for j in range(a, b + 1)}
    return len(seen) > 1


def signal_events(
    tr: TraceData,
    ref: Mapping[SigId, SignalStats] | None,
    ticker: Ticker,
    stats_out: dict[SigId, tuple[MessageRef, SignalInfo, SignalStats]],
) -> list[Event]:
    """The signal events of the failing trace (out of range, stuck, supply dips, states the
    reference reached); fills `stats_out` with each signal's statistics for the comparison."""
    out: list[Event] = []
    for key, info, decoder, signal, column in _signals(tr, ticker):
        sid = (key[1], key[2], signal.name)
        if sid not in stats_out:
            stats_out[sid] = (tr.ref(key), signal, _stats(column, signal))
        ref_stats = ref.get(sid) if ref is not None else None
        out += _out_of_range(tr, key, info, decoder, signal, column, ref_stats)
        out += _stuck(tr, key, info, decoder, signal, column, ref_stats)
        out += _supply(tr, key, info, decoder, signal, column, ref_stats)
        if ref_stats is not None:
            ev = _never_reached(tr, key, info, signal, column, ref_stats)
            if ev is not None:
                out.append(ev)
    return out


def _span(tr: TraceData, decoder: Decoder, column: Column, a: int, b: int) -> tuple[float, float]:
    """(start, until) of column indices a..b: until is the next frame, else the last one."""
    ts = decoder.key.stamps
    pos = column.positions
    until = ts[pos[b + 1]] if b + 1 < len(pos) else ts[pos[b]]
    return ts[pos[a]], until


def _out_of_range(
    tr: TraceData,
    key: Key,
    info: MessageInfo,
    decoder: Decoder,
    signal: SignalInfo,
    column: Column,
    ref: SignalStats | None,
) -> list[Event]:
    lo, hi = signal.minimum, signal.maximum
    if lo is None or hi is None or not lo < hi:
        return []
    tol = 1e-9 * max(1.0, abs(hi - lo))
    values = column.values
    low, high = lo - tol, hi + tol
    if min(values) >= low and max(values) <= high:
        return []
    bad = [j for j, v in enumerate(values) if v < low or v > high]
    runs = _runs(bad)
    if len(runs) > MAX_PER_SOURCE:
        runs = sorted(sorted(runs, key=lambda r: r[0] - r[1])[:MAX_PER_SOURCE])
    who = f"{info.name}.{signal.name}"
    rng = value_range(lo, hi, signal)
    events: list[Event] = []
    for a, b in runs:
        start, until = _span(tr, decoder, column, a, b)
        raws = column.raw[a : b + 1]
        constant = min(raws) == max(raws)
        worst = max(values[a : b + 1], key=lambda v: max(v - hi, lo - v))
        label = _label_of(signal, raws[0]) if constant else None
        frames = b - a + 1
        shown = with_unit(worst, signal)
        if label is not None:
            title = f"{who} {label.lower()} ({number(raws[0])})"
            value = f"{number(raws[0])} ({label})"
        else:
            title = f"{who} out of range ({shown}; DBC range {rng})"
            value = shown if constant else f"up to {shown}"
        ev = Event(
            kind="signal_out_of_range",
            t=start,
            until=until,
            severity="fail" if frames >= 2 or label is not None else "warn",
            label=f"{who} = {value}",
            title=title,
            key=key,
            name=info.name,
            signal=signal.name,
            mark=label.lower() if label is not None else "out of range",
        )
        ev.facts.append(
            f"{who} read {value} from {secs(start - tr.t0)} to {secs(until - tr.t0)} "
            f"({plural_frames(frames)}), outside the DBC range {rng}."
        )
        ev.evidence += [
            ("Value", value),
            ("DBC range", rng),
            ("Duration", f"{duration(until - start)}, {plural_frames(frames)}"),
        ]
        if _others_changed(decoder, signal, column, a, b):
            ev.facts.append(f"The rest of {info.name} kept changing meanwhile.")
        if ref is not None:
            ev.evidence.append(("Passing run", value_range(ref.lo, ref.hi, signal)))
        events.append(ev)
    return events


def _stuck(
    tr: TraceData,
    key: Key,
    info: MessageInfo,
    decoder: Decoder,
    signal: SignalInfo,
    column: Column,
    ref: SignalStats | None,
) -> list[Event]:
    if signal.is_float:
        return []
    raw = cast("list[int]", column.raw)
    lo, hi = signal.minimum, signal.maximum
    in_range = lo is not None and hi is not None and lo < hi
    candidates: dict[int, str | None] = {}
    for value, label in signal.choice_labels:
        physical = value * signal.scale + signal.offset
        if is_invalid_label(label) and (
            not in_range or lo <= physical <= hi  # type: ignore[operator]  # in_range checked
        ):
            candidates[value] = label
    if ref is not None and ref.varied and in_range and signal.scale:
        for edge in (lo, hi):
            value = round((edge - signal.offset) / signal.scale)  # type: ignore[operator]
            # a DBC limit the passing run never reached (outside its whole range)
            never = edge < ref.lo or edge > ref.hi  # type: ignore[operator]
            if value * signal.scale + signal.offset == edge and never:
                candidates.setdefault(value, None)
    events: list[Event] = []
    for value in sorted(candidates):
        if raw.count(value) < STUCK_MIN_FRAMES:
            continue
        runs = [r for r in _runs([j for j, v in enumerate(raw) if v == value])
                if r[1] - r[0] + 1 >= STUCK_MIN_FRAMES]  # fmt: skip
        # the first other value: the signal "changed before" a run that starts after it
        other = next((j for j, v in enumerate(raw) if v != value), len(raw))
        for a, b in runs[:MAX_PER_SOURCE]:
            varied_before = other < a
            if not (varied_before or (ref is not None and ref.varied)):
                continue
            others = _others_changed(decoder, signal, column, a, b)
            if not (others or (ref is not None and ref.varied)):
                continue
            start, until = _span(tr, decoder, column, a, b)
            name = candidates[value]
            shown = with_unit(value * signal.scale + signal.offset, signal)
            who = f"{info.name}.{signal.name}"
            ev = Event(
                kind="signal_stuck",
                t=start,
                until=until,
                severity="warn",
                label=f"{who} stuck at {shown}",
                title=f"{who} stuck at {shown}" + (f" ({name})" if name else ""),
                key=key,
                name=info.name,
                signal=signal.name,
                mark=f"stuck at {shown}",
            )
            frames = b - a + 1
            reason = f"labelled {name!r}" if name else "the end of its DBC range"
            ev.facts.append(
                f"{who} stayed at {shown} ({reason}) from {secs(start - tr.t0)} to "
                f"{secs(until - tr.t0)} ({plural_frames(frames)})."
            )
            if others:
                ev.facts.append(f"The rest of {info.name} kept changing meanwhile.")
            ev.evidence += [
                ("Value", shown + (f" ({name})" if name else "")),
                ("Duration", f"{duration(until - start)}, {plural_frames(frames)}"),
            ]
            if others:
                ev.evidence.append(("Other signals", f"the rest of {info.name} kept changing"))
            if ref is not None:
                ev.evidence.append(("Passing run", value_range(ref.lo, ref.hi, signal)))
            events.append(ev)
    return events


def _median(values: Sequence[float]) -> float:
    step = max(1, len(values) // 10_000)  # a strided sample bounds the sort
    sample = sorted(values[::step])
    return sample[len(sample) // 2]


def _supply(
    tr: TraceData,
    key: Key,
    info: MessageInfo,
    decoder: Decoder,
    signal: SignalInfo,
    column: Column,
    ref: SignalStats | None,
) -> list[Event]:
    factor = supply_factor(signal)
    if factor is None or len(column.values) < 3:
        return []
    volts = column.values if factor == 1.0 else [v * factor for v in column.values]
    if not NOMINAL_V[0] <= _median(volts) <= NOMINAL_V[1]:
        return []
    drops = map(operator.sub, volts, itertools.islice(volts, 1, None))
    if min(volts) >= DIP_V and max(drops, default=0.0) <= STEP_V:
        return []
    dips: list[tuple[int, int | None, float, int, float]] = []  # (a, end, before, lowest at, low)
    inside = False
    a = low_j = 0
    before = low = 0.0
    for j, v in enumerate(volts):
        previous = volts[j - 1] if j else v
        if not inside:
            if v < DIP_V or previous - v > STEP_V:
                inside, a, before, low, low_j = True, j, previous, v, j
        elif v < low:
            low, low_j = v, j
        elif v >= DIP_V and v >= before - STEP_V:
            dips.append((a, j, before, low_j, low))
            inside = False
    if inside:
        dips.append((a, None, before, low_j, low))
    if len(dips) > MAX_PER_SOURCE:
        dips = sorted(sorted(dips, key=lambda d: d[4])[:MAX_PER_SOURCE])
    ts = decoder.key.stamps
    pos = column.positions
    who = f"{info.name}.{signal.name}"
    events: list[Event] = []
    for a, end, before, low_j, low in dips:
        start = ts[pos[a]]
        until = ts[pos[end]] if end is not None else ts[pos[-1]]
        lowest = with_unit(low / factor, signal, factor)
        ev = Event(
            kind="supply_dip",
            t=start,
            until=until,
            severity="warn",
            label=f"Supply fell to {lowest}",
            title=f"Supply fell to {lowest}",
            key=key,
            name=info.name,
            signal=signal.name,
            value=low,
            shown=lowest,
            mark=f"dip to {lowest}",
        )
        ev.facts.append(
            f"{who} fell from {with_unit(before / factor, signal, factor)} to {lowest} "
            f"at {secs(ts[pos[low_j]] - tr.t0)}."
        )
        ev.facts.append(
            f"It recovered at {secs(until - tr.t0)}." if end is not None
            else "It had not recovered at the end of the trace."
        )  # fmt: skip
        ev.evidence += [
            ("Lowest", f"{lowest} at {secs(ts[pos[low_j]] - tr.t0)}"),
            ("Before", with_unit(before / factor, signal, factor)),
        ]
        if low < DIP_V:
            below = sum(1 for v in volts[a : (end if end is not None else len(volts))] if v < DIP_V)
            ev.evidence.append(
                (f"Below {number(DIP_V)} V", f"{duration(until - start)}, {plural_frames(below)}")
            )
        if ref is not None:
            ev.evidence.append(("Passing run lowest", with_unit(ref.lo, signal, factor)))
        events.append(ev)
    return events


def _never_reached(
    tr: TraceData,
    key: Key,
    info: MessageInfo,
    signal: SignalInfo,
    column: Column,
    ref: SignalStats,
) -> Event | None:
    if not signal.choice_labels or signal.is_float or not ref.first_seen:
        return None
    seen = frozenset(cast("list[int]", column.raw))
    missing = [
        (t, v) for v, t in ref.first_seen.items()
        if v not in seen and not is_invalid_label(_label_of(signal, v) or "")
    ]  # fmt: skip
    if not missing:
        return None
    t, value = min(missing)
    label = _label_of(signal, value) or ""
    who = f"{info.name}.{signal.name}"
    here = ", ".join(f"{_label_of(signal, v) or '?'} ({v})" for v in sorted(seen)[:6])
    ev = Event(
        kind="differs_from_reference",
        t=t + tr.t0,  # the reference's time, placed on the failing trace's axis
        until=None,
        severity="warn",
        label=f"Passing run: {who} reached {label}",
        title=f"{who} never reached {label} ({value})",
        key=key,
        name=info.name,
        signal=signal.name,
        mark=f"{label} in the passing run",
    )
    ev.facts.append(f"In the passing run {who} reached {label} ({value}) at {secs(t)}.")
    ev.facts.append("In the failing run it never did.")
    ev.evidence += [
        ("Here", here),
        ("Passing run", f"{label} ({value}) at {secs(t)}"),
    ]
    return ev

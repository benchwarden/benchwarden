"""Failure triage: "why did my test fail?" (docs/tools/TRACE_TRIAGE.md §4).

`analyze_failure(trace, fmt, ...)` reads the failing trace once (and the passing reference
once), finds events, ranks the likely causes of the failure and returns a `FailureReport`.
Times are seconds on the failing trace's own axis (ASC and BLF: from the measurement start;
a CSV whose timestamps are Unix times is shifted so its first frame is 0).

**Failure time**, first found: `failure_time_s` (typed in) > the first failed step of the test
log that has a time > the start of the strongest fail-severity event ("inferred") > none.

**Events** (cause kinds), with the thresholds used:

- `ecu_reset` / `node_silent` (DBC): a node is the transmitter of `BO_` messages. It is silent
  when one of its cyclic messages has a gap of at least 3 cycles (`SILENT_CYCLES`) and none of
  its other cyclic messages sends inside that gap (one still sending means the node is alive:
  that gap is `message_missing`). A silence that ends is an `ecu_reset` when a counter signal
  (named like `AliveCounter`) of the node restarts at 0 or 1 (and not as the next value), or a
  non-cyclic message of the node (at most 5 frames, e.g. a boot or version message) appears
  from the silence until 0.5 s after it ends; else a `node_silent` (warn). A silence to the end
  of the trace is a `node_silent` (fail). `at_s` is the node's last frame, `until_s` its first
  frame after the silence.
- Without a DBC the same rules run per message, overlapping silences are grouped as one ECU,
  and counters are guessed: a byte, or its low or high 4 bits, that stepped +1 (wrapping) in
  at least 90 % of the 16 frames before the silence. These causes are `heuristic`.
- `supply_dip`: a signal named like a supply voltage (see `signals.supply_factor`) whose median
  is 10 to 16 V falls below 9.0 V or drops more than 2.0 V from one frame to the next; it
  lasts until it is back at or above 9.0 V and within 2.0 V of the value before. Warn: a
  stimulus, not a failure.
- `signal_out_of_range`: decoded values outside the DBC [min, max] (when min < max), per run
  of consecutive frames; fail from 2 frames or for a labelled value (e.g. 255 "Invalid").
- `signal_stuck`: a run of at least 5 frames at one value that is labelled invalid (`VAL_`
  text like "Invalid", "Signal not available", "SNA", "Error", "Fault", "Init") or, with a
  reference, is the DBC min or max and never occurs in the reference; the signal changed before
  the run or in the reference, and the message's other bits changed during it or the signal
  varied in the reference.
- `message_missing`: gaps by the rule of `timing.py` (the triage's `missing`), unless they are
  part of a silence above.
- `error_burst`: error frames each within 100 ms of the previous, at least 2; fail from 16 (16
  errors can take a transmitter error-passive: +8 each to a counter that passes at 128).
- `differs_from_reference`: a labelled signal value (a state such as RUN) the reference reached
  and the failing run never did; an id with at least 3 frames in the reference that the failing
  trace never has.

A `supply_dip` that starts at most 1 s before a reset or silence is named in it ("EngineECU
reset 40 ms after the supply fell to 6.4 V"): a timing link, never a proven cause.

**Ranking.** score = 0.55 x kind weight + 0.35 x closeness + 0.10 x evidence (0 to 4 facts).
Weights: ecu_reset 1.0, node_silent 0.9, signal_out_of_range 0.8, signal_stuck 0.75,
supply_dip 0.7, error_burst 0.65, message_missing 0.6, differs_from_reference 0.45; heuristic
causes x 0.85. Closeness uses the distance from the failure to the event's span: inside
[-2 s, +0.5 s] it is 0.9 to 1.0, further away 0.5 falling by 0.05 a second (at least 0.05);
0.5 without a failure time. Ties go to the earlier event.

**Verdict.** `high`: the top cause is a fail-severity, non-heuristic event within the window of
a failure time from the test log or typed in; `medium`: the top cause is fail-severity, or
within the window; else `low`, and with no fail-severity event and no failure time the headline
says there is no clear cause.

Bounded: at most `max_causes` causes, `max_timeline_events` timeline events (the causes' first,
then those nearest the failure), `max_signals` plots of at most `max_signal_points` points
(min/max per bucket, `signals.downsample`), 50 events per source (largest first); the rest is
counted in `omitted`. Roughly linear: each trace is read once, signals are decoded per column.

**Plots.** The signal each cause names and its linked supply dip. A cause about whole
messages (no signal: a silence, a gap, a message never sent, an error burst next to a node
going silent within `LINK_S`) plots the most telling signal of its message: not a counter or
checksum; with a unit first, then with a DBC range, then DBC order; the first of those that
changes inside the window (failing run, else reference; at most `TELLING_TRIES` decoded), else
the first. A message never sent also plots the first changed signal range of the comparison
(with a unit first), and its own plot has no points, only `reference_points`. Marks are the
events of the signal, events about its whole message, its node's resets and silences (one to
the end of the trace runs to the window end) and error bursts linked to them.

**Reference points.** With a passing reference, each plot also has `reference_points`: the same
signal in the reference over the same window numbers, at most `max_signal_points` points
(min/max per bucket). The reference keeps its own time axis (from its own start); nothing
aligns the two runs. None without a reference, or when the reference has no frames of the
message or they can't be decoded.
"""

from __future__ import annotations

import bisect
import math
import struct
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, BinaryIO, TextIO, cast

from benchwarden.analysis.collect import Bitrate, Key
from benchwarden.analysis.dbc import Dbc, SignalInfo, load_dbc
from benchwarden.analysis.errors import AnalysisError
from benchwarden.analysis.events import (
    CYCLE_CHANGE,
    CYCLE_CHANGE_MS,
    LINK_S,
    MAX_EVIDENCE,
    MAX_PER_SOURCE,
    RANGE_CHANGE,
    REF_MIN_FRAMES,
    UNIX_1990,
    WEIGHTS,
    WHAT_HAPPENED_MAX,
    WINDOW,
    Event,
    Ticker,
    TraceData,
    bursts,
    guessed_node_events,
    missing_events,
    node_events,
)
from benchwarden.analysis.limits import DEFAULT_LIMITS, Limits, OnStage, Progress
from benchwarden.analysis.load import TraceFormat, read_trace
from benchwarden.analysis.model import (
    MAX_ABS_TS,
    r6,
)
from benchwarden.analysis.report import (
    Cause,
    CauseKind,
    Comparison,
    Confidence,
    CycleChange,
    Failure,
    FailureReport,
    Mark,
    MessageRef,
    RangeChange,
    Severity,
    SignalPlot,
    Source,
    TimelineEvent,
    Verdict,
    duration,
    hex_id,
    number,
    secs,
)
from benchwarden.analysis.sigchecks import (
    SigId,
    SignalStats,
    reference_stats,
    signal_events,
)
from benchwarden.analysis.signals import (
    Decoder,
    downsample,
)
from benchwarden.analysis.testlog import (
    TestLog,
    TestLogFormat,
    TestStep,
    asc_start_us,
    civil_us,
    place,
    read_test_log,
)
from benchwarden.analysis.timing import cycle_of
from benchwarden.analysis.triage import analyze_pass, bus_loads, is_checksum_name, is_counter_name

__all__ = ["FailureReport", "Prepared", "analyze_failure", "analyze_prepared", "prepare"]

TELLING_TRIES = 8  # signals of one message decoded to find one that changes (bounds the work)


# ------------------------------------------------------------------ reading
def _prefix(source: Source, size: int) -> bytes:
    if isinstance(source, str):
        return source[:size].encode("utf-8", errors="replace")
    if isinstance(source, bytes | bytearray | memoryview):
        return bytes(source[:size])
    return b""


def _blf_start_us(head: bytes) -> int | None:
    """The BLF file header's start time (a Windows SYSTEMTIME at offset 40), or None."""
    if len(head) < 56 or head[:4] != b"LOGG":
        return None
    year, month, _, day, hour, minute, second, ms = struct.unpack_from("<8H", head, 40)
    if not (1990 <= year <= 2200 and 1 <= month <= 12 and 1 <= day <= 31):
        return None
    if hour > 23 or minute > 59 or second > 59 or ms > 999:
        return None
    return civil_us(year, month, day, hour, minute, second, ms * 1000)


def _read(
    source: Source,
    fmt: str,
    name: str,
    dbc: Dbc | None,
    *,
    bitrate: Bitrate,
    lim: Limits,
    ticker: Ticker,
    with_triage: bool,
) -> TraceData:
    if hasattr(source, "read"):
        source = cast("TextIO | BinaryIO", source).read(lim.max_input_bytes + 1)
    stream = read_trace(
        source,
        cast("TraceFormat", fmt),  # read_trace raises TraceFormatError for an unknown format
        limits=lim,
        progress=ticker.offset(ticker.frames),
    )
    collected, summary, triage = analyze_pass(
        stream, dbc, bitrate=bitrate, limits=lim, keep_payloads=True, with_triage=with_triage
    )
    ticker.frames += collected.frames
    start: int | None = None
    t0 = 0.0
    if fmt == "asc":
        start = asc_start_us(_prefix(source, 65536))
    elif fmt == "blf":
        start = _blf_start_us(_prefix(source, 64))
    elif collected.first is not None and collected.first >= UNIX_1990:
        t0 = collected.first
        start = round(t0 * 1_000_000)
    return TraceData(name, fmt, collected, summary, triage, t0, start, dbc)


# ------------------------------------------------------------------ comparison
def _observed_cycle(ts: Sequence[float]) -> float | None:
    if len(ts) < REF_MIN_FRAMES:
        return None
    step = max(1, (len(ts) - 1) // 10_000)  # a strided sample of the gaps bounds the sort
    gaps = sorted(ts[i] - ts[i - 1] for i in range(1, len(ts), step))
    return gaps[len(gaps) // 2]


def _by_id(tr: TraceData) -> dict[tuple[int, bool], Key]:
    out: dict[tuple[int, bool], Key] = {}
    for key in tr.ordered_keys():
        out.setdefault((key[1], key[2]), key)
    return out


def _busiest(tr: TraceData, bitrate: Bitrate) -> float | None:
    if bitrate is None:
        return None
    loads = bus_loads(tr.collected, bitrate)
    return max((b.estimate_pct for b in loads), default=None)


def _comparison(
    fail: TraceData,
    ref: TraceData,
    fail_stats: Mapping[SigId, tuple[MessageRef, SignalInfo, SignalStats]],
    ref_stats: Mapping[SigId, SignalStats],
    bitrate: Bitrate,
    lim: Limits,
    omitted: dict[str, int],
) -> tuple[Comparison, list[Event]]:
    f_ids, r_ids = _by_id(fail), _by_id(ref)
    cap = lim.max_findings
    missing = [
        (ref.ref(k), len(ref.collected.keys[k].stamps))
        for i, k in sorted(r_ids.items()) if i not in f_ids
    ]  # fmt: skip
    new = [
        (fail.ref(k), len(fail.collected.keys[k].stamps))
        for i, k in sorted(f_ids.items()) if i not in r_ids
    ]  # fmt: skip
    cycles: list[CycleChange] = []
    for i, fk in sorted(f_ids.items()):
        rk = r_ids.get(i)
        if rk is None:
            continue
        fc = _observed_cycle(fail.collected.keys[fk].stamps)
        rc = _observed_cycle(ref.collected.keys[rk].stamps)
        if fc is None or rc is None or rc <= 0:
            continue
        if abs(fc - rc) >= CYCLE_CHANGE * rc and abs(fc - rc) * 1000 >= CYCLE_CHANGE_MS:
            cycles.append(CycleChange(fail.ref(fk), fc * 1000, rc * 1000))
    ranges: list[RangeChange] = []
    for sid in sorted(fail_stats):
        rs = ref_stats.get(sid)
        if rs is None:
            continue
        message, signal, fs = fail_stats[sid]
        span = max(rs.hi - rs.lo, abs(float(signal.scale)))
        if signal.minimum is not None and signal.maximum is not None:
            span = max(span, float(signal.maximum - signal.minimum))
        tol = RANGE_CHANGE * span
        if abs(fs.lo - rs.lo) > tol or abs(fs.hi - rs.hi) > tol:
            ranges.append(
                RangeChange(message, signal.name, signal.unit.strip() or None,
                            (fs.lo, fs.hi), (rs.lo, rs.hi))
            )  # fmt: skip
    for name, items in (("missing_ids", missing), ("new_ids", new), ("cycle_changes", cycles),
                        ("signal_range_changes", ranges)):  # fmt: skip
        if len(items) > cap:
            omitted[f"comparison_{name}"] = len(items) - cap
    events: list[Event] = []
    for message, frames in missing[:MAX_PER_SOURCE]:
        if frames < REF_MIN_FRAMES:
            continue
        rk = r_ids[(message.can_id, message.extended)]
        first = ref.collected.keys[rk].stamps[0] - ref.t0
        label = message.name or hex_id(message.can_id)
        ev = Event(
            kind="differs_from_reference",
            t=first + fail.t0,
            until=None,
            severity="warn",
            label=f"{label} never sent",
            title=f"{label} was never sent",
            key=(message.channel, message.can_id, message.extended),
            name=message.name,
            mark="never sent",
        )
        ev.facts.append(
            f"The passing run has {frames} frames of {label} ({hex_id(message.can_id)}) from "
            f"{secs(first)}; the failing run has none."
        )
        ev.evidence += [("Passing run", f"{frames} frames from {secs(first)}"), ("Here", "none")]
        events.append(ev)
    comparison = Comparison(
        reference_name=ref.name,
        missing_ids=tuple(missing[:cap]),
        new_ids=tuple(new[:cap]),
        cycle_changes=tuple(cycles[:cap]),
        signal_range_changes=tuple(ranges[:cap]),
        failing_load_pct=_busiest(fail, bitrate),
        reference_load_pct=_busiest(ref, bitrate),
    )
    return comparison, events


# ------------------------------------------------------------------ ranking and verdict
def _closeness(ev: Event, failure: float | None) -> float:
    if failure is None:
        return 0.5
    end = ev.until if ev.until is not None else ev.t
    # the distance from the failure to the event's span (0 inside it), negative before
    d = 0.0 if ev.t <= failure <= end else (ev.t - failure if ev.t > failure else end - failure)
    if WINDOW[0] <= d <= WINDOW[1]:
        return 1.0 - 0.1 * abs(d) / abs(WINDOW[0])
    excess = (WINDOW[0] - d) if d < WINDOW[0] else (d - WINDOW[1])
    return max(0.05, 0.5 - 0.05 * excess)


def _score(ev: Event, failure: float | None) -> float:
    weight = WEIGHTS[ev.kind] * (0.85 if ev.heuristic else 1.0)
    facts = min(len(ev.evidence), MAX_EVIDENCE) / MAX_EVIDENCE
    return 0.55 * weight + 0.35 * _closeness(ev, failure) + 0.10 * facts


def _link_dips(events: Sequence[Event], tr: TraceData) -> None:
    dips = [e for e in events if e.kind == "supply_dip"]
    for ev in events:
        if ev.kind not in ("ecu_reset", "node_silent"):
            continue
        before = [d for d in dips if d.t <= ev.t and ev.t - d.t <= LINK_S]
        if not before:
            continue
        dip = max(before, key=lambda d: d.t)
        ev.dip = dip
        ev.links.append(dip)
        low = dip.shown
        gap = duration(ev.t - dip.t)
        verb = "reset" if ev.kind == "ecu_reset" else "went silent"
        if ev.title.endswith(verb):
            ev.title += f" {gap} after the supply fell to {low}"
        ev.facts.append(f"The supply fell to {low} {gap} before ({dip.name}.{dip.signal}).")
        supply = ("Supply", f"{low} at {secs(dip.t - tr.t0)}, {gap} before")
        last = len(ev.evidence) - (1 if ev.evidence and ev.evidence[-1][0] == "Messages" else 0)
        ev.evidence.insert(last, supply)  # the list of messages stays last (cut first)


def _relation(ev: Event, failure: float | None, what: str = "the failure") -> str | None:
    if failure is None:
        return None
    d = ev.t - failure
    if abs(d) < 0.0005:
        return f"at {what}" if what == "the failure" else f"as {what}"
    return f"{duration(d)} {'before' if d < 0 else 'after'} {what}"


def _failure_time(
    user: float | None, log: TestLog | None, events: Sequence[Event], t0: float
) -> tuple[Failure, float | None]:
    step = log.first_failed if log is not None else None
    name = step.name if step is not None else None
    message = step.message if step is not None else None
    if user is not None:
        return Failure(user, "user", name, message), user + t0
    if step is not None and step.t_s is not None:
        return Failure(step.t_s, "test_log", name, message), step.t_s + t0
    fails = [e for e in events if e.severity == "fail" and e.cause]
    if fails:
        best = min(fails, key=lambda e: (-WEIGHTS[e.kind], e.t))
        return Failure(best.t - t0, "inferred", name, message), best.t
    return Failure(None, "none", name, message), None


def _verdict(causes: Sequence[Event], failure: Failure, raw_failure: float | None) -> Verdict:
    top = causes[0] if causes else None
    if top is None or (failure.source == "none" and top.severity != "fail"):
        headline = "No clear cause found in the trace."
        if top is not None:
            headline += f" The strongest finding: {top.title} at {secs(top.t)}."
        return Verdict(headline, None, "low")
    known = failure.source in ("test_log", "user")
    near = _closeness(top, raw_failure) >= 0.9
    if top.severity == "fail" and not top.heuristic and known and near:
        confidence: Confidence = "high"
    elif top.severity == "fail" or (known and near):
        confidence = "medium"
    else:
        confidence = "low"
    if failure.source == "inferred":
        headline = (
            f"{top.title} (no failure time is known; the failure is placed at this finding, "
            f"{secs(failure.time_s or 0.0)})."
        )
    else:
        what = (
            f"{failure.step} failed" if failure.step is not None and failure.source == "test_log"
            else "the failure"
        )  # fmt: skip
        headline = f"{top.title}, {_relation(top, raw_failure, what)}."
    return Verdict(headline, cast("CauseKind", top.kind), confidence)


# ------------------------------------------------------------------ plots
def _window(
    causes: Sequence[Event], failure: float | None, tr: TraceData
) -> tuple[float, float] | None:
    if failure is not None:
        lo, hi = failure + WINDOW[0], failure + WINDOW[1]
        for ev in causes[:3]:
            lo = max(min(lo, ev.t - 0.1), failure - 10.0)
            hi = min(max(hi, (ev.until if ev.until is not None else ev.t) + 0.1), failure + 5.0)
    elif causes:
        top = causes[0]
        lo, hi = top.t - 1.0, (top.until if top.until is not None else top.t) + 1.0
    else:
        return None
    lo, hi = max(lo, tr.first), min(hi, tr.last)
    return (lo, hi) if lo < hi else None


def _plot_target(ev: Event, tr: TraceData) -> tuple[Key, SignalInfo] | None:
    if ev.key is None or ev.signal is None:
        return None
    info = tr.info(ev.key)
    if info is None:
        return None
    signal = next((s for s in info.signals if s.name == ev.signal), None)
    return None if signal is None else (ev.key, signal)


def _series_in(
    tr: TraceData, key: Key, signal: SignalInfo, lo: float, hi: float, max_points: int
) -> list[tuple[float, float]] | None:
    """`signal` of `key` in `tr` between `lo` and `hi` (raw axis of `tr`), shifted to the output
    axis and downsampled; None when it can't be decoded from these frames."""
    info = tr.info(key)
    if info is None:
        return None
    data = tr.collected.keys[key]
    column = Decoder(data, info).column(signal)
    if column is None:
        return None
    stamps = [data.stamps[p] for p in column.positions]
    a, b = bisect.bisect_left(stamps, lo), bisect.bisect_right(stamps, hi)
    return downsample(
        [t - tr.t0 for t in stamps[a:b]], [float(v) for v in column.values[a:b]], max_points
    )


def _varies(tr: TraceData, key: Key, signal: SignalInfo, lo: float, hi: float) -> bool:
    """True when `signal` takes two or more values in `tr` between `lo` and `hi` (raw axis)."""
    info = tr.info(key)
    data = tr.collected.keys.get(key)
    if info is None or data is None:
        return False
    column = Decoder(data, info).column(signal)
    if column is None:
        return False
    stamps = [data.stamps[p] for p in column.positions]
    a, b = bisect.bisect_left(stamps, lo), bisect.bisect_right(stamps, hi)
    values = column.values[a:b]
    return bool(values) and min(values) != max(values)


def _telling(
    tr: TraceData,
    ref: TraceData | None,
    key: Key,
    window: tuple[float, float],
) -> SignalInfo | None:
    """The most telling signal of a message for a cause about the whole message: not a counter
    or checksum; one with a unit, then a DBC range (min < max), then DBC order; the first of
    those that changes inside the window (in the failing run, else in the reference), else
    the first of them. At most `TELLING_TRIES` signals are decoded. None without one."""
    info = tr.info(key)
    if info is None:
        return None
    plain = [
        s for s in info.signals
        if s.multiplexer is None and not s.is_multiplexer
        and not is_counter_name(s.name) and not is_checksum_name(s.name)
    ]  # fmt: skip
    if not plain:
        return None
    plain.sort(key=lambda s: (not s.unit.strip(), not _ranged(s)))  # stable: DBC order
    lo, hi = window
    ref_key = _by_id(ref).get((key[1], key[2])) if ref is not None else None
    for signal in plain[:TELLING_TRIES]:
        if _varies(tr, key, signal, lo, hi):
            return signal
        if ref is not None and ref_key is not None:
            shift = ref.t0 - tr.t0
            if _varies(ref, ref_key, signal, lo + shift, hi + shift):
                return signal
    return plain[0]


def _ranged(signal: SignalInfo) -> bool:
    lo, hi = signal.minimum, signal.maximum
    return lo is not None and hi is not None and lo < hi


def _linked_nodes(burst: Event, events: Sequence[Event]) -> list[Event]:
    """Resets and silences that start within LINK_S of an error burst."""
    return [
        e for e in events
        if e.kind in ("ecu_reset", "node_silent") and abs(e.t - burst.t) <= LINK_S
    ]  # fmt: skip


def _message_targets(
    ev: Event,
    tr: TraceData,
    ref: TraceData | None,
    events: Sequence[Event],
    window: tuple[float, float],
    comparison: Comparison | None,
) -> list[tuple[Key, SignalInfo]]:
    """Plots for a cause about whole messages (it names no signal): the telling signal of its
    message; for a message never sent, also the first changed signal range of the comparison
    (one with a unit first); for an error burst, the telling signal of a node that went silent
    or reset within LINK_S of it."""
    keys: list[Key] = []
    if ev.kind in ("ecu_reset", "node_silent", "message_missing", "differs_from_reference"):
        keys = [ev.key] if ev.key is not None else []
    elif ev.kind == "error_burst":
        keys = [n.key for n in _linked_nodes(ev, events) if n.key is not None]
    out: list[tuple[Key, SignalInfo]] = []
    for key in keys:
        signal = _telling(tr, ref, key, window)
        if signal is not None:
            out.append((key, signal))
    if ev.kind == "differs_from_reference" and comparison is not None:
        ids = _by_id(tr)
        changes = sorted(comparison.signal_range_changes, key=lambda c: c.unit is None)
        for change in changes:
            found = ids.get((change.message.can_id, change.message.extended))
            info = tr.info(found) if found is not None else None
            names = {s.name: s for s in info.signals} if info is not None else {}
            if found is not None and change.signal in names:
                out.append((found, names[change.signal]))
                break
    return out


def _mine(ev: Event, key: Key, signal: SignalInfo, events: Sequence[Event]) -> bool:
    """Whether event `ev` is marked on the plot of `signal` of `key`."""
    if ev.key == key and ev.signal == signal.name:
        return True
    if ev.kind in ("ecu_reset", "node_silent"):
        return key in ev.keys
    if ev.kind == "error_burst":
        return any(key in n.keys for n in _linked_nodes(ev, events))
    return ev.signal is None and ev.key is not None and ev.key[1:] == key[1:]


def _plots(
    tr: TraceData,
    causes: Sequence[Event],
    events: Sequence[Event],
    window: tuple[float, float] | None,
    lim: Limits,
    omitted: dict[str, int],
    ref: TraceData | None = None,
    comparison: Comparison | None = None,
) -> list[SignalPlot]:
    """The plots of the causes' signals (and, for causes about whole messages, of their most
    telling signals); with `ref`, each also carries the reference's values over the same
    window numbers on the reference's own axis (`reference_points`)."""
    if window is None:
        return []
    targets: list[tuple[Key, SignalInfo]] = []
    for ev in causes:
        found = [_plot_target(c, tr) for c in (ev, ev.dip) if c is not None]
        if ev.signal is None:
            found += _message_targets(ev, tr, ref, events, window, comparison)
        for target in found:
            if target is not None and all(
                (t[0][1:], t[1].name) != (target[0][1:], target[1].name) for t in targets
            ):
                targets.append(target)
    if len(targets) > lim.max_signals:
        omitted["signals"] = len(targets) - lim.max_signals
    plots: list[SignalPlot] = []
    lo, hi = window
    ref_keys = _by_id(ref) if ref is not None else {}
    for key, signal in targets[: lim.max_signals]:
        ghost = None
        ref_key = ref_keys.get((key[1], key[2]))
        if ref is not None and ref_key is not None:
            # the same window numbers on the reference's own axis (from its own start)
            shift = ref.t0 - tr.t0
            ghost = _series_in(ref, ref_key, signal, lo + shift, hi + shift,
                               lim.max_signal_points)  # fmt: skip
        if key in tr.collected.keys:
            points = _series_in(tr, key, signal, lo, hi, lim.max_signal_points)
        else:  # a message only the reference sent: its plot is the reference alone
            points = [] if ghost else None
        if points is None:
            continue
        marks: list[Mark] = []
        for ev in events:
            end = ev.until if ev.until is not None else ev.t
            if ev.kind == "node_silent" and ev.until is None:
                end = tr.last  # silent until the end of the trace
            if _mine(ev, key, signal, events) and ev.t <= hi and end >= lo:
                marks.append(
                    Mark(max(ev.t, lo) - tr.t0, min(end, hi) - tr.t0, ev.kind, ev.mark or ev.label)
                )
        marks.sort(key=lambda m: (m.from_s, m.kind, m.label))
        has_range = signal.minimum is not None and signal.maximum is not None
        plots.append(
            SignalPlot(
                message=tr.ref(key),
                signal=signal.name,
                unit=signal.unit.strip() or None,
                dbc_min=signal.minimum if has_range else None,
                dbc_max=signal.maximum if has_range else None,
                window=(lo - tr.t0, hi - tr.t0),
                points=tuple(points),
                marks=tuple(marks),
                reference_points=None if ghost is None else tuple(ghost),
            )
        )
    return plots


# ------------------------------------------------------------------ bug report
def _running_step(steps: Sequence[TestStep], t: float, failed: TestStep | None) -> str | None:
    previous_end: float | None = None
    for step in steps:
        if step.t_s is None:
            continue
        start = step.start_s if step.start_s is not None else previous_end
        if (start is None or start <= t) and t <= step.t_s:
            return None if failed is not None and step.name == failed.name else step.name
        previous_end = step.t_s
    return None


def _bug_report(
    tr: TraceData,
    causes: Sequence[Event],
    timeline: Sequence[Event],
    failure: Failure,
    verdict: Verdict,
    log: TestLog | None,
    comparison: Comparison | None,
    names: Mapping[str, str | None],
    relations: Sequence[str | None],
) -> tuple[str, str]:
    failed = log.first_failed if log is not None else None
    if failure.step is not None and failure.time_s is not None:
        suffix = f" ({failure.step} failed at {secs(failure.time_s)})"
    elif failure.time_s is not None and failure.source != "inferred":
        suffix = f" (failure at {secs(failure.time_s)})"
    else:
        suffix = ""
    top = causes[0] if causes and verdict.cause_kind is not None else None
    if top is None and failure.step is not None:
        when = f" at {secs(failure.time_s)}" if failure.time_s is not None else ""
        title = f"{failure.step} failed{when}: no clear cause in the trace"
    elif top is None:
        title = f"No clear cause in {tr.name}{suffix}"
    else:
        steps = log.steps if log is not None else ()
        running = _running_step(steps, top.t - tr.t0, failed)
        during = f" during {running}" if running else ""
        supply = ""
        if top.dip is not None and top.dip.value is not None:
            supply = f" at {top.dip.shown} supply"
        if top.kind == "ecu_reset":
            title = f"{top.who} resets{during}{supply}"
        elif top.kind == "node_silent":
            title = f"{top.who} goes silent{during}{supply}"
        elif top.kind == "supply_dip":
            title = f"Supply dips to {top.shown}{during}"
        else:
            title = top.title + during
        title += suffix
    lines = ["## Summary", "", f"{verdict.headline} Confidence: {verdict.confidence}.", ""]
    lines += ["## Test", ""]
    if log is not None:
        lines.append(
            f"- Test log: {names['test_log']} ({log.total_steps} steps, {log.failed_steps} failed)"
        )
    if failure.step is not None:
        when = f" at {secs(failure.time_s)}" if failure.time_s is not None else ""
        message = f": {failure.message}" if failure.message else ""
        lines.append(f"- Failed step: {failure.step}{when}{message}")
    source = {
        "test_log": "from the test log",
        "user": "typed in",
        "inferred": "inferred from the trace",
        "none": "",
    }[failure.source]
    if failure.time_s is not None:
        lines.append(f"- Failure time: {secs(failure.time_s)} ({source})")
    else:
        lines.append("- Failure time: not known")
    lines.append(f"- Trace: {tr.name} ({tr.summary.frames} frames, {secs(tr.summary.duration_s)})")
    lines += ["", "## What happened", ""]
    if timeline:
        lines += [f"- {secs(e.t - tr.t0)}: {e.label}" for e in timeline]
    else:
        lines.append("- Nothing notable was found in the trace.")
    lines += ["", "## Evidence", ""]
    if not causes:
        lines.append("No likely cause was found.")
    for i, ev in enumerate(causes, start=1):
        lines += [f"### {i}. {ev.title}", ""]
        relation = relations[i - 1]
        text = " ".join(ev.facts)
        lines.append(f"{relation[0].upper() + relation[1:]}. {text}" if relation else text)
        lines.append("")
        lines += [f"- {label}: {value}" for label, value in ev.evidence[:MAX_EVIDENCE]]
        lines.append("")
    if comparison is not None:
        lines += ["## Compared with the passing run", ""]
        lines += _comparison_lines(comparison)
        lines.append("")
    lines += ["## Attachments", ""]
    for label, key in (("failing trace", "trace"), ("DBC", "dbc"), ("passing run", "reference"),
                       ("test log", "test_log")):  # fmt: skip
        if names.get(key):
            lines.append(f"- {names[key]} ({label})")
    return title, "\n".join(lines).rstrip() + "\n"


def _comparison_lines(c: Comparison) -> list[str]:
    out: list[str] = []
    for m, frames in c.missing_ids[:5]:
        out.append(f"- {m.name or hex_id(m.can_id)} ({hex_id(m.can_id)}) is missing here "
                   f"({frames} frames in the passing run).")  # fmt: skip
    for m, frames in c.new_ids[:5]:
        out.append(
            f"- {m.name or hex_id(m.can_id)} ({hex_id(m.can_id)}) is new here ({frames} frames)."
        )
    for cc in c.cycle_changes[:5]:
        out.append(
            f"- {cc.message.name or hex_id(cc.message.can_id)} cycle: {number(cc.failing_ms, 0.1)} "
            f"ms here, {number(cc.reference_ms, 0.1)} ms in the passing run."
        )
    for rc in c.signal_range_changes[:5]:
        unit = f" {rc.unit}" if rc.unit else ""
        who = f"{rc.message.name}.{rc.signal}"
        out.append(
            f"- {who}: {number(rc.failing[0], 0.001)} to {number(rc.failing[1], 0.001)}{unit} "
            f"here, {number(rc.reference[0], 0.001)} to {number(rc.reference[1], 0.001)}{unit} "
            "in the passing run."
        )
    if c.failing_load_pct is not None and c.reference_load_pct is not None:
        out.append(
            f"- Bus load: {c.failing_load_pct:.1f} % here, {c.reference_load_pct:.1f} % in the "
            "passing run."
        )
    return out or ["- No difference found in ids, cycle times, signal ranges or bus load."]


# ------------------------------------------------------------------ the entry point
def _check_time(value: float | None) -> float | None:
    if value is None:
        return None
    try:
        t = float(value)
    except (TypeError, ValueError):
        t = math.nan
    if not math.isfinite(t) or abs(t) > MAX_ABS_TS:
        raise AnalysisError(
            f"The failure time {value!r} is not a finite number of seconds within ±{MAX_ABS_TS:g}.",
            hint="Type the failure time in seconds from the trace start, e.g. 12.6.",
        )
    return t


def _rank(ev: Event) -> tuple[float, float, str, int, str]:
    """Highest score first (rounded so float noise never reorders), then the event order."""
    return (-round(ev.score, 9), *ev.order())


def _timeline(
    events: Sequence[Event],
    causes: Sequence[Event],
    steps: Sequence[TestStep],
    failure: float | None,
    tr: TraceData,
    lim: Limits,
    omitted: dict[str, int],
) -> list[Event]:
    """Every event and timed test step, at most `max_timeline_events`: the causes' events and
    their links first, then the nearest to the failure; in time order, ids e1, e2, ..."""
    pool = list(events)
    for step in steps:
        if step.t_s is not None:
            text = f"{step.name} {step.status}" + (f": {step.message}" if step.message else "")
            severity: Severity = "fail" if step.failed else "info"
            pool.append(Event(kind="test_step", t=step.t_s + tr.t0, until=None,
                              severity=severity, label=text, cause=False))  # fmt: skip
    linked = {id(x) for c in causes for x in (c, *c.links)}
    centre = failure if failure is not None else (causes[0].t if causes else tr.first)
    pool.sort(key=lambda e: (id(e) not in linked, abs(e.t - centre), *e.order()))
    shown = pool[: lim.max_timeline_events]
    omitted["timeline_events"] = len(pool) - len(shown)
    shown.sort(key=lambda e: (*e.order(), e.label))
    for i, ev in enumerate(shown, start=1):
        ev.eid = f"e{i}"
    return shown


def _timeline_item(ev: Event, tr: TraceData) -> TimelineEvent:
    return TimelineEvent(
        ev.eid, ev.t - tr.t0, None if ev.until is None else ev.until - tr.t0, ev.kind,
        ev.severity, ev.label, tr.ref(ev.key) if ev.key is not None else None, ev.signal,
    )  # fmt: skip


def _cause(rank: int, ev: Event, relation: str | None, tr: TraceData) -> Cause:
    refs = sorted((x.eid for x in (ev, *ev.links) if x.eid), key=lambda e: int(e[1:]))
    return Cause(
        rank=rank,
        kind=cast("CauseKind", ev.kind),
        title=ev.title,
        detail=" ".join(ev.facts),
        at_s=ev.t - tr.t0,
        until_s=None if ev.until is None else ev.until - tr.t0,
        relation_to_failure=relation,
        node=ev.node,
        message=tr.ref(ev.key) if ev.key is not None else None,
        signal=ev.signal,
        evidence=tuple(ev.evidence[:MAX_EVIDENCE]),
        score=ev.score,
        heuristic=ev.heuristic,
        timeline_refs=tuple(refs),
    )


def _notes(
    db: Dbc | None,
    fail: TraceData,
    ref: TraceData | None,
    log: TestLog | None,
    user_time: float | None,
) -> tuple[str, ...]:
    """One sentence each: what was not checked, guessed or estimated, and why."""
    notes: list[str] = []
    if db is None:
        notes.append(
            "No DBC: resets are guessed from timing and counter-like bytes, and the supply, "
            "range, stuck and reference-signal checks need a DBC."
        )
    if ref is None:
        notes.append("No passing reference trace: nothing is compared with a good run.")
    if log is None and user_time is None:
        notes.append("No test log and no failure time: the failure time is inferred, if at all.")
    if log is not None:
        notes += log.notes
    for tr in (fail, ref):
        if tr is not None and tr.collected.payloads_dropped:
            notes.append(
                f"{tr.name} is too large for the signal checks (Limits.max_payload_bytes): "
                "they were skipped."
            )
        if tr is not None and tr.summary.truncated:
            notes.append(f"Only the first {tr.summary.frames} frames of {tr.name} were read.")
    if db is not None and any(m.multiplexed for m in db.messages):
        notes.append("Multiplexed signals (m<n>) are not checked; plain signals are.")
    return tuple(notes)


def _inputs(
    fmt: str,
    fail: TraceData,
    db: Dbc | None,
    ref: TraceData | None,
    ref_fmt: str,
    log: TestLog | None,
    names: Mapping[str, str | None],
) -> dict[str, Any]:
    trace = {
        "name": fail.name,
        "format": fmt,
        "frames": fail.summary.frames,
        "duration_s": r6(fail.summary.duration_s),
        "channels": sorted(c for c in fail.collected.channels if c is not None),
        "truncated": fail.summary.truncated,
    }
    dbc = None if db is None else {
        "name": names["dbc"],
        "messages": len(db.messages),
        "signals": sum(len(m.signals) for m in db.messages),
    }  # fmt: skip
    reference = None if ref is None else {
        "name": ref.name,
        "format": ref_fmt,
        "frames": ref.summary.frames,
        "duration_s": r6(ref.summary.duration_s),
    }  # fmt: skip
    test_log = None if log is None else {
        "name": names["test_log"],
        "format": log.format,
        "steps": log.total_steps,
        "failed_steps": log.failed_steps,
    }  # fmt: skip
    return {"trace": trace, "dbc": dbc, "reference": reference, "test_log": test_log}


@dataclass
class Prepared:
    """The inputs of a failure analysis, read once: the loaded DBC, the failing trace (with
    its triage when read `with_triage`), the passing reference and the placed test log.
    `analyze_failure(...)` is `analyze_prepared(prepare(...))`; `benchwarden.analysis.ask`
    keeps the same object to answer questions without reading the traces again."""

    fmt: str
    reference_fmt: str
    db: Dbc | None
    fail: TraceData
    ref: TraceData | None
    log: TestLog | None
    user_time: float | None
    bitrate: Bitrate
    lim: Limits
    names: dict[str, str | None]


def prepare(
    trace: Source,
    fmt: str,
    *,
    dbc: Dbc | str | bytes | bytearray | memoryview | None = None,
    reference: Source | None = None,
    reference_fmt: str | None = None,
    test_log: str | bytes | bytearray | memoryview | None = None,
    test_log_fmt: TestLogFormat | None = None,
    failure_time_s: float | None = None,
    bitrate: Bitrate = None,
    limits: Limits | None = None,
    progress: Progress | None = None,
    trace_name: str = "trace",
    dbc_name: str = "dbc",
    reference_name: str = "reference",
    test_log_name: str = "test log",
    with_triage: bool = True,
    on_stage: OnStage | None = None,
) -> Prepared:
    """Read the inputs of `analyze_failure` (the same arguments) once; `with_triage=False`
    skips the failing trace's triage (then `analyze_prepared` refuses it). `progress(frames)`
    counts the frames of both traces; returning False cancels; `on_stage("reading")` is called
    first. Raises `AnalysisError`. Pure apart from calling `progress` and `on_stage`."""
    lim = limits or DEFAULT_LIMITS
    user_time = _check_time(failure_time_s)
    if on_stage is not None:
        on_stage("reading")
    ticker = Ticker(progress)
    db = load_dbc(dbc, limits=lim) if dbc is not None and not isinstance(dbc, Dbc) else dbc
    # Read the test log first: a bad one fails before the traces are read.
    raw_log = read_test_log(test_log, test_log_fmt, limits=lim) if test_log is not None else None
    fail = _read(trace, fmt, trace_name, db, bitrate=bitrate, lim=lim, ticker=ticker,
                 with_triage=with_triage)  # fmt: skip
    ref = None
    if reference is not None:
        ref = _read(reference, reference_fmt or fmt, reference_name, db, bitrate=bitrate,
                    lim=lim, ticker=ticker, with_triage=False)  # fmt: skip
    log = place(raw_log, fail.start_us) if raw_log is not None else None
    ticker()
    names = {
        "trace": trace_name,
        "dbc": dbc_name if dbc is not None else None,
        "reference": reference_name if reference is not None else None,
        "test_log": test_log_name if log is not None else None,
    }
    return Prepared(fmt, reference_fmt or fmt, db, fail, ref, log, user_time, bitrate, lim, names)


def analyze_prepared(
    p: Prepared, progress: Progress | None = None, on_stage: OnStage | None = None
) -> FailureReport:
    """The failure report of inputs read by `prepare` (with the triage). `progress` is called
    between the analysis steps with the frames read; returning False cancels. `on_stage(name)`
    is called before each step: "events", "decoding" (with a DBC), "comparing" (with a
    reference), "ranking". Raises `AnalysisError`. Pure apart from calling `progress` and
    `on_stage`; `p` is not changed."""

    def stage(name: str) -> None:
        if on_stage is not None:
            on_stage(name)

    fail, ref, db, lim, log = p.fail, p.ref, p.db, p.lim, p.log
    if fail.triage is None:
        raise AnalysisError(
            "The failing trace was read without its triage.",
            hint="Read it with prepare(..., with_triage=True).",
        )
    ticker = Ticker(progress)
    ticker.frames = fail.collected.frames + (ref.collected.frames if ref is not None else 0)
    omitted: dict[str, int] = {}
    cycles: dict[Key, float] = {}
    stage("events")
    for key in fail.ordered_keys():
        info = fail.info(key)
        found = cycle_of(fail.collected.keys[key].stamps, info.cycle_time_ms if info else None)
        if found is not None:
            cycles[key] = found[0]
    silences = node_events(fail, cycles) if db is not None else guessed_node_events(fail, cycles)
    events: list[Event] = list(silences)
    events += missing_events(fail, cycles, silences)
    events += bursts(fail)
    if db is not None:
        stage("decoding")
    ref_stats = reference_stats(ref, ticker) if ref is not None else None
    fail_stats: dict[SigId, tuple[MessageRef, SignalInfo, SignalStats]] = {}
    events += signal_events(fail, ref_stats, ticker, fail_stats)
    comparison = None
    if ref is not None:
        stage("comparing")
        comparison, differs = _comparison(
            fail, ref, fail_stats, ref_stats or {}, p.bitrate, lim, omitted
        )
        events += differs
    ticker()
    stage("ranking")
    _link_dips(events, fail)
    failure, raw_failure = _failure_time(p.user_time, log, events, fail.t0)
    for ev in events:
        ev.score = _score(ev, raw_failure)
    ranked = sorted((e for e in events if e.cause), key=_rank)
    causes = ranked[: lim.max_causes]
    omitted["causes"] = len(ranked) - len(causes)
    steps = log.steps if log is not None else ()
    shown = _timeline(events, causes, steps, raw_failure, fail, lim, omitted)
    verdict = _verdict(causes, failure, raw_failure)
    relations = [_relation(ev, raw_failure) for ev in causes]
    ticker()
    window = _window(causes, raw_failure, fail)
    plots = _plots(fail, causes, events, window, lim, omitted, ref, comparison)
    if window is not None and raw_failure is not None:
        lo, hi = raw_failure + WINDOW[0], raw_failure + WINDOW[1]
    else:
        lo, hi = window or (fail.first, fail.last)
    happened = [e for e in shown if lo <= e.t <= hi][:WHAT_HAPPENED_MAX]
    bug = _bug_report(fail, causes, happened, failure, verdict, log, comparison, p.names,
                      relations)  # fmt: skip
    if log is not None:
        omitted["steps"] = log.total_steps - len(log.steps)
    for name in ("causes", "timeline_events", "signals", "steps"):
        omitted.setdefault(name, 0)
    return FailureReport(
        inputs=_inputs(p.fmt, fail, db, ref, p.reference_fmt, log, p.names),
        failure=failure,
        verdict=verdict,
        causes=tuple(
            _cause(i, ev, rel, fail)
            for i, (ev, rel) in enumerate(zip(causes, relations, strict=True), start=1)
        ),
        timeline=tuple(_timeline_item(ev, fail) for ev in shown),
        signals=tuple(plots),
        comparison=comparison,
        steps=steps,
        bug_report=bug,
        triage=fail.triage,
        summary=fail.summary,
        notes=_notes(db, fail, ref, log, p.user_time),
        omitted=omitted,
    )


def analyze_failure(
    trace: Source,
    fmt: str,
    *,
    dbc: Dbc | str | bytes | bytearray | memoryview | None = None,
    reference: Source | None = None,
    reference_fmt: str | None = None,
    test_log: str | bytes | bytearray | memoryview | None = None,
    test_log_fmt: TestLogFormat | None = None,
    failure_time_s: float | None = None,
    bitrate: Bitrate = None,
    limits: Limits | None = None,
    progress: Progress | None = None,
    trace_name: str = "trace",
    dbc_name: str = "dbc",
    reference_name: str = "reference",
    test_log_name: str = "test log",
    on_stage: OnStage | None = None,
) -> FailureReport:
    """Why did the test fail? Reads the failing `trace` (and the passing `reference`) once,
    finds resets, silences, supply dips, invalid and stuck signals, missing messages, error
    bursts and differences from the reference, and ranks them against the failure time (see
    the module docstring). Inputs are text or bytes (a `memoryview` from JavaScript), never
    paths; `dbc` may be a loaded `Dbc`. `progress(frames)` counts the frames of both traces
    and is also called between analysis steps; returning False cancels. `on_stage(name)` is
    called as each step starts: "reading", "events", "decoding" (with a DBC), "comparing"
    (with a reference), "ranking"; its return value is ignored and an exception it raises
    propagates. Raises `AnalysisError` (TraceFormatError, DbcError, TestLogError,
    AnalysisCancelled). Pure apart from the callbacks."""
    prepared = prepare(
        trace, fmt, dbc=dbc, reference=reference, reference_fmt=reference_fmt,
        test_log=test_log, test_log_fmt=test_log_fmt, failure_time_s=failure_time_s,
        bitrate=bitrate, limits=limits, progress=progress, trace_name=trace_name,
        dbc_name=dbc_name, reference_name=reference_name, test_log_name=test_log_name,
        on_stage=on_stage,
    )  # fmt: skip
    return analyze_prepared(prepared, progress, on_stage)

"""Event detection for failure triage: silences and resets, missing frames and error bursts
(the rules and thresholds are in `failure.py`'s module docstring). Internal.
"""

from __future__ import annotations

import bisect
import itertools
import math
import operator
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from benchwarden.analysis.collect import Collected, Key, KeyData
from benchwarden.analysis.dbc import Dbc, MessageInfo, SignalInfo, decode_message
from benchwarden.analysis.errors import AnalysisCancelled
from benchwarden.analysis.limits import Progress
from benchwarden.analysis.model import (
    TraceSummary,
    TriageFindings,
)
from benchwarden.analysis.report import (
    MessageRef,
    Severity,
    duration,
    hex_id,
    join,
    number,
    plural_frames,
    secs,
)
from benchwarden.analysis.signals import (
    decodable,
)
from benchwarden.analysis.timing import LATE_FACTOR, SHORT_FACTOR
from benchwarden.analysis.triage import is_counter_name

# Thresholds and caps of failure triage (documented in failure.py's module docstring).
SILENT_CYCLES = 3
RESTART_MAX = 1
BOOT_MAX_FRAMES = 5
BOOT_AFTER_S = 0.5
COUNTER_SAMPLE = 16
COUNTER_SHARE = 0.9
DIP_V = 9.0
STEP_V = 2.0
NOMINAL_V = (10.0, 16.0)
BURST_GAP_S = 0.1
BURST_FAIL = 16
STUCK_MIN_FRAMES = 5
WINDOW = (-2.0, 0.5)
LINK_S = 1.0
MAX_PER_SOURCE = 50
REF_MIN_FRAMES = 3
CYCLE_CHANGE = 0.2
CYCLE_CHANGE_MS = 0.5
RANGE_CHANGE = 0.05
WHAT_HAPPENED_MAX = 15
MAX_EVIDENCE = 4
UNIX_1990 = 631_152_000.0  # timestamps from here on are Unix times, not seconds since start
WEIGHTS: Mapping[str, float] = {
    "ecu_reset": 1.0,
    "node_silent": 0.9,
    "signal_out_of_range": 0.8,
    "signal_stuck": 0.75,
    "supply_dip": 0.7,
    "error_burst": 0.65,
    "message_missing": 0.6,
    "differs_from_reference": 0.45,
}


@dataclass(eq=False)
class Event:
    """An event found in the failing trace, on the trace's raw time axis."""

    kind: str
    t: float
    until: float | None
    severity: Severity
    label: str
    title: str = ""
    facts: list[str] = field(default_factory=list)
    evidence: list[tuple[str, str]] = field(default_factory=list)
    node: str | None = None
    who: str = ""  # resets and silences: the node, or "The ECU sending 0x100" without a DBC
    key: Key | None = None
    name: str | None = None
    signal: str | None = None
    heuristic: bool = False
    cause: bool = True
    keys: tuple[Key, ...] = ()  # node events: every key whose plot shows the silence
    mark: str = ""
    links: list[Event] = field(default_factory=list)
    dip: Event | None = None  # a supply dip just before (resets and silences)
    value: float | None = None  # supply_dip: the lowest voltage
    shown: str = ""  # supply_dip: the lowest voltage for people ("6.4 V")
    score: float = 0.0
    eid: str = ""

    def order(self) -> tuple[float, str, int, str]:
        """A deterministic order: time, kind, id, signal."""
        k = self.key
        return (self.t, self.kind, -1 if k is None else k[1], self.signal or "")


@dataclass
class TraceData:
    """One trace read for failure triage: the collected frames (with payload rows), summary,
    triage (failing trace only), the time shift to the output axis and the start date."""

    name: str
    fmt: str
    collected: Collected
    summary: TraceSummary
    triage: TriageFindings | None
    t0: float
    start_us: int | None
    dbc: Dbc | None

    @property
    def first(self) -> float:
        return self.collected.first or 0.0

    @property
    def last(self) -> float:
        return self.collected.last or 0.0

    def info(self, key: Key) -> MessageInfo | None:
        return self.dbc.message(key[1], key[2]) if self.dbc is not None else None

    def ref(self, key: Key) -> MessageRef:
        info = self.info(key)
        return MessageRef(key[1], key[2], key[0], info.name if info is not None else None)

    def label(self, key: Key) -> str:
        info = self.info(key)
        return info.name if info is not None else hex_id(key[1])

    def message_name(self, key: Key) -> str | None:
        info = self.info(key)
        return info.name if info is not None else None

    def ordered_keys(self) -> list[Key]:
        return sorted(self.collected.keys, key=lambda k: (k[1], k[2], k[0] or ""))


class Ticker:
    """Calls `progress` with the frames read so far between analysis steps, so a long
    analysis can be cancelled after the reading too."""

    def __init__(self, progress: Progress | None) -> None:
        self.progress = progress
        self.frames = 0

    def offset(self, base: int) -> Progress | None:
        progress = self.progress
        if progress is None:
            return None
        return lambda n: progress(base + n)

    def __call__(self) -> None:
        if self.progress is not None and self.progress(self.frames) is False:
            raise AnalysisCancelled(
                f"The analysis was cancelled after {self.frames} frames.", hint="Start it again."
            )


# ------------------------------------------------------------------ gaps and silences
def _candidates(ts: Sequence[float], threshold: float) -> list[int]:
    """Indices i with ts[i] - ts[i-1] >= threshold (C-speed iterators: this scans every frame)."""
    deltas = map(operator.sub, itertools.islice(ts, 1, None), ts)
    return list(itertools.compress(range(1, len(ts)), map(threshold.__le__, deltas)))


def _missing_gaps(ts: Sequence[float], cycle: float) -> list[tuple[int, int]]:
    """(index ending the gap, missing frames) by the rule of `timing.py`."""
    n = len(ts)
    out: list[tuple[int, int]] = []
    for i in _candidates(ts, LATE_FACTOR * cycle):
        r = (ts[i] - ts[i - 1]) / cycle
        if i + 1 < n:
            r_next = (ts[i + 1] - ts[i]) / cycle
            if r_next < SHORT_FACTOR:
                missing = math.floor(r + r_next + 0.5) - 2
                if missing > 0:
                    out.append((i, missing))
                continue
        out.append((i, math.floor(r + 0.5) - 1))
    return out


def _silences(ts: Sequence[float], cycle: float, last: float) -> list[tuple[float, float | None]]:
    """Gaps of at least SILENT_CYCLES cycles as (last frame, next frame | None at the end)."""
    out: list[tuple[float, float | None]] = [
        (ts[i - 1], ts[i]) for i in _candidates(ts, SILENT_CYCLES * cycle)
    ]
    if ts and last - ts[-1] >= SILENT_CYCLES * cycle:
        out.append((ts[-1], None))
    if len(out) > MAX_PER_SOURCE:  # keep the longest
        out.sort(key=lambda g: -(math.inf if g[1] is None else g[1] - g[0]))
        out = sorted(out[:MAX_PER_SOURCE])
    return out


def _sends_inside(ts: Sequence[float], start: float, end: float | None) -> bool:
    j = bisect.bisect_right(ts, start)
    return j < len(ts) and (end is None or ts[j] < end)


def _row(key: KeyData, pos: int) -> bytes:
    payload = key.payload or b""
    return bytes(payload[pos * key.width : (pos + 1) * key.width])


def _raw_at(key: KeyData, info: MessageInfo, signal: SignalInfo, pos: int) -> int | None:
    if not key.payload or key.lengths is None or not 0 <= pos < len(key.lengths):
        return None
    if key.lengths[pos] < info.length:
        return None
    values = decode_message(info, _row(key, pos), raw=True)
    value = None if values is None else values.get(signal.name)
    return value if isinstance(value, int) else None


@dataclass(frozen=True, slots=True)
class _Restart:
    what: str  # "Engine.Alive" or "0x100 byte 0 (low 4 bits)"
    before: int
    after: int


def _counter_restart(tr: TraceData, key: Key, start: float, end: float) -> _Restart | None:
    data = tr.collected.keys[key]
    info = tr.info(key)
    ts = data.stamps
    before_pos = bisect.bisect_right(ts, start) - 1
    after_pos = bisect.bisect_left(ts, end)
    if before_pos < 0 or after_pos >= len(ts):
        return None
    if info is not None:
        for s in info.signals:
            if not (is_counter_name(s.name) and not s.is_signed and not s.is_float):
                continue
            if s.length > 32 or not decodable(info, s, data.width):
                continue
            before, after = _raw_at(data, info, s, before_pos), _raw_at(data, info, s, after_pos)
            if before is None or after is None:
                continue
            if after <= RESTART_MAX and after != (before + 1) % (1 << s.length):
                return _Restart(f"{info.name}.{s.name}", before, after)
        return None
    return _guessed_restart(data, before_pos, after_pos, key[1])


_FIELDS = (("low 4 bits", 0, 0xF), ("high 4 bits", 4, 0xF), ("", 0, 0xFF))


def _guessed_restart(
    data: KeyData, before_pos: int, after_pos: int, can_id: int
) -> _Restart | None:
    """No DBC: a byte or nibble that counted +1 before the silence and restarts near 0."""
    if not data.payload or data.lengths is None:
        return None
    first = max(0, before_pos - COUNTER_SAMPLE)
    rows = [_row(data, p) for p in range(first, before_pos + 1)]
    sizes = [data.lengths[p] for p in range(first, before_pos + 1)]
    after_row, after_size = _row(data, after_pos), data.lengths[after_pos]
    if len(rows) < COUNTER_SAMPLE // 2:
        return None
    for byte in range(min(8, min(sizes), after_size)):
        for what, shift, mask in _FIELDS:
            values = [(r[byte] >> shift) & mask for r in rows]
            steps = sum(1 for a, b in itertools.pairwise(values) if b == (a + 1) % (mask + 1))
            if steps < COUNTER_SHARE * (len(values) - 1):
                continue
            after = (after_row[byte] >> shift) & mask
            if after <= RESTART_MAX and after != (values[-1] + 1) % (mask + 1):
                label = f"{hex_id(can_id)} byte {byte}" + (f" ({what})" if what else "")
                return _Restart(label, values[-1], after)
    return None


def _boot(tr: TraceData, keys: Iterable[Key], start: float, end: float) -> tuple[Key, float] | None:
    """The earliest frame of a non-cyclic (at most BOOT_MAX_FRAMES frames) message among
    `keys` from `start` until BOOT_AFTER_S after `end`."""
    found: tuple[Key, float] | None = None
    for key in keys:
        ts = tr.collected.keys[key].stamps
        if len(ts) > BOOT_MAX_FRAMES:
            continue
        j = bisect.bisect_left(ts, start)
        if j < len(ts) and ts[j] <= end + BOOT_AFTER_S and (found is None or ts[j] < found[1]):
            found = (key, ts[j])
    return found


def _silence_event(
    tr: TraceData,
    who: str,
    node: str | None,
    key: Key,
    keys: tuple[Key, ...],
    cyclic: Sequence[Key],
    others: Iterable[Key],
    start: float,
    end: float | None,
    heuristic: bool,
) -> Event | None:
    restart: _Restart | None = None
    boot: tuple[Key, float] | None = None
    if end is not None:
        for k in cyclic:
            restart = _counter_restart(tr, k, start, end)
            if restart is not None:
                break
        boot = _boot(tr, others, start, end)
    names = join([tr.label(k) for k in cyclic])
    guess = " (a guess: no DBC)" if heuristic else ""
    ev = Event(
        kind="ecu_reset" if restart or boot else "node_silent",
        t=start,
        until=end,
        severity="fail",
        label="",
        node=node,
        who=who,
        key=key,
        name=tr.message_name(key),
        heuristic=heuristic,
        keys=keys,
    )
    ev.evidence.append(
        ("Silent", f"{secs(start - tr.t0)} to "
         + (f"{secs(end - tr.t0)} ({duration(end - start)})" if end is not None
            else f"the end of the trace ({secs(tr.last - tr.t0)})"))
    )  # fmt: skip
    if ev.kind == "ecu_reset":
        ev.label = f"{who} reset"
        ev.title = f"{who} reset{guess}"
        ev.mark = "reset"
        assert end is not None  # noqa: S101 - a reset needs the silence to end
        ev.facts.append(
            f"{who} sent its last frame at {secs(start - tr.t0)} and nothing from {names} until "
            f"{secs(end - tr.t0)} ({duration(end - start)})."
        )
        if restart is not None:
            ev.signal = restart.what.rsplit(".", 1)[-1] if not heuristic else None
            ev.facts.append(
                f"{restart.what} restarted at {restart.after} (it was {restart.before})."
            )
            ev.evidence.append(("Counter", f"{restart.what} restarted at {restart.after} "
                                f"(was {restart.before})"))  # fmt: skip
        if boot is not None:
            label = tr.label(boot[0])
            ev.facts.append(f"{label}, a message sent only at start-up, appeared at "
                            f"{secs(boot[1] - tr.t0)}.")  # fmt: skip
            ev.evidence.append(("Boot message", f"{label} at {secs(boot[1] - tr.t0)}"))
    elif end is None:
        ev.label = f"{who} silent"
        ev.title = f"{who} went silent until the end of the trace{guess}"
        ev.mark = "silent"
        ev.facts.append(
            f"{who} sent its last frame at {secs(start - tr.t0)} and nothing from {names} until "
            f"the end of the trace at {secs(tr.last - tr.t0)}."
        )
    else:
        if heuristic:
            return None  # without a DBC a gap without a restart is only message_missing
        ev.label = f"{who} silent"
        ev.title = f"{who} went silent for {duration(end - start)}"
        ev.severity = "warn"
        ev.mark = "silent"
        ev.facts.append(
            f"{who} sent nothing from {names} between {secs(start - tr.t0)} and "
            f"{secs(end - tr.t0)} ({duration(end - start)}), then resumed without a counter "
            "restart or a start-up message."
        )
    ev.evidence.append(("Messages", names))
    return ev


def node_events(tr: TraceData, cycles: Mapping[Key, float]) -> list[Event]:
    """Silences and resets per DBC node (see the module docstring)."""
    nodes: dict[str, list[Key]] = {}
    for key in tr.ordered_keys():
        info = tr.info(key)
        if info is not None and info.sender is not None:
            nodes.setdefault(info.sender, []).append(key)
    out: list[Event] = []
    for node in sorted(nodes):
        keys = nodes[node]
        cyclic = [k for k in keys if k in cycles]
        if not cyclic:
            continue
        found: list[tuple[float, float | None, Key]] = []
        for key in cyclic:
            ts = tr.collected.keys[key].stamps
            for start, end in _silences(ts, cycles[key], tr.last):
                stamps = (tr.collected.keys[o].stamps for o in cyclic if o != key)
                if not any(_sends_inside(o, start, end) for o in stamps):
                    found.append((start, end, key))
        kept: list[tuple[float, float | None, Key]] = []
        for start, end, key in sorted(found, key=lambda g: (g[0], cycles[g[2]], g[2][1])):
            if kept and (kept[-1][1] is None or start < kept[-1][1]):
                continue  # the same silence seen from a slower message
            kept.append((start, end, key))
        others = [k for k in keys if k not in cycles]
        for start, end, key in kept[:MAX_PER_SOURCE]:
            ev = _silence_event(
                tr, node, node, key, tuple(keys), cyclic, others, start, end, heuristic=False
            )
            if ev is not None:
                out.append(ev)
    return out


def guessed_node_events(tr: TraceData, cycles: Mapping[Key, float]) -> list[Event]:
    """Without a DBC: silences per message, overlapping ones grouped as one ECU."""
    found: list[tuple[float, float | None, Key]] = []
    for key in tr.ordered_keys():
        if key in cycles:
            ts = tr.collected.keys[key].stamps
            found.extend((s, e, key) for s, e in _silences(ts, cycles[key], tr.last))
    found.sort(key=lambda g: (g[0], g[2][1]))
    groups: list[list[tuple[float, float | None, Key]]] = []
    for item in found:
        if groups:
            start = max(g[0] for g in groups[-1])
            ends = [g[1] for g in groups[-1] if g[1] is not None]
            end = min(ends) if ends else None
            overlaps = end is None or item[0] < end
            if overlaps and (item[1] is None or item[1] > start):
                groups[-1].append(item)
                continue
        groups.append([item])
    out: list[Event] = []
    sparse = [k for k in tr.ordered_keys() if len(tr.collected.keys[k].stamps) <= BOOT_MAX_FRAMES]
    for group in groups[:MAX_PER_SOURCE]:
        keys = tuple(sorted({g[2] for g in group}, key=lambda k: (k[1], k[2], k[0] or "")))
        start = max(g[0] for g in group)
        ends = [g[1] for g in group if g[1] is not None]
        end = min(ends) if len(ends) == len(group) else None
        who = "The ECU sending " + join([hex_id(k[1]) for k in keys])
        others = [k for k in sparse if k not in keys]
        ev = _silence_event(tr, who, None, keys[0], keys, keys, others, start, end, True)
        if ev is not None:
            out.append(ev)
    return out


def missing_events(
    tr: TraceData, cycles: Mapping[Key, float], silences: Sequence[Event]
) -> list[Event]:
    """Gaps with missing frames per cyclic message; a gap inside a silence of its node is
    linked to that silence instead of being an event of its own."""
    out: list[Event] = []
    for key in tr.ordered_keys():
        cycle = cycles.get(key)
        if cycle is None:
            continue
        ts = tr.collected.keys[key].stamps
        gaps = _missing_gaps(ts, cycle)
        if len(gaps) > MAX_PER_SOURCE:
            gaps = sorted(sorted(gaps, key=lambda g: -g[1])[:MAX_PER_SOURCE])
        label = tr.label(key)
        for i, missing in gaps:
            start, end = ts[i - 1], ts[i]
            owner = next(
                (s for s in silences if key in s.keys and start < (s.until or math.inf)
                 and end > s.t), None,
            )  # fmt: skip
            ev = Event(
                kind="message_missing",
                t=start,
                until=end,
                severity="warn",
                label=f"{label}: {plural_frames(missing)} missing",
                title=f"{label} missing for {duration(end - start)}",
                key=key,
                name=tr.message_name(key),
                mark="missing",
            )
            ev.facts.append(
                f"{label} ({hex_id(key[1])}) sent no frame between {secs(start - tr.t0)} and "
                f"{secs(end - tr.t0)}: about {plural_frames(missing)} missing at a "
                f"{number(cycle * 1000, 0.001)} ms cycle."
            )
            ev.evidence += [
                ("Gap", f"{secs(start - tr.t0)} to {secs(end - tr.t0)} ({duration(end - start)})"),
                ("Missing", plural_frames(missing)),
                ("Cycle", f"{number(cycle * 1000, 0.001)} ms"),
            ]
            if owner is not None:
                owner.links.append(ev)
                continue
            out.append(ev)
    return out


def bursts(tr: TraceData) -> list[Event]:
    """Error frames each within BURST_GAP_S of the previous, at least 2."""
    times = sorted(tr.collected.error_times or ())
    clusters: list[tuple[float, float, int]] = []
    if times:
        start = last = times[0]
        count = 1
        for t in times[1:]:
            if t - last <= BURST_GAP_S:
                count += 1
            else:
                clusters.append((start, last, count))
                start, count = t, 1
            last = t
        clusters.append((start, last, count))
    clusters = [c for c in clusters if c[2] >= 2]
    if len(clusters) > MAX_PER_SOURCE:
        clusters = sorted(sorted(clusters, key=lambda c: -c[2])[:MAX_PER_SOURCE])
    out: list[Event] = []
    for start, end, count in clusters:
        ev = Event(
            kind="error_burst",
            t=start,
            until=end,
            severity="fail" if count >= BURST_FAIL else "warn",
            label=f"{count} error frames",
            title=f"{count} error frames in {duration(end - start)}",
            mark="errors",
        )
        ev.facts.append(
            f"{count} error frames, each within {round(BURST_GAP_S * 1000)} ms of the previous, "
            f"from {secs(start - tr.t0)} to {secs(end - tr.t0)}."
        )
        if count >= BURST_FAIL:
            ev.facts.append(
                "That many errors can take a transmitter error-passive (each adds 8 to its "
                "error counter; 128 is error-passive)."
            )
        ev.evidence += [
            ("Error frames", str(count)),
            ("From", secs(start - tr.t0)),
            ("To", secs(end - tr.t0)),
        ]
        out.append(ev)
    return out

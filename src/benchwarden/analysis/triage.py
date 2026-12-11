"""Trace triage: what in a CAN trace deserves a look (ADR-0020).

`triage_trace(frames, dbc=None, bitrate=None)` reads the frames once and reports, per
(channel, id, id type) and signal:

- `error_frames`: error frames, per channel;
- `missing` / `late`: per cyclic id, by the rule of `timing.py` (the summary's `gaps` are the
  same `missing` gaps). The cycle is the DBC's `GenMsgCycleTime`, else the observed median gap
  (ids with fewer than 3 frames are not checked);
- `absent`: DBC messages with a cycle time that never appear (on any channel);
- `dlc_mismatch`: frames whose length differs from the DBC message length (remote frames are
  not checked);
- `unknown_id`: ids the DBC does not define;
- `counter_break` / `checksum_stuck` (`heuristic: true`), only for signals whose names look like
  a counter or a checksum (`is_counter_name` / `is_checksum_name`: the last word of the name,
  split at `_` and camelCase). A counter must step +1 per frame and wrap at its range (unsigned,
  at most 32 bits). A checksum is stuck when it keeps its value over `stuck_run(bits)`
  consecutive frames whose payload changed: a working n-bit checksum does that by chance with
  probability (2^-n)^k, and k is chosen so that this is at most 2^-30 per run (about one false
  alarm in a billion frames); the algorithm itself is unknown, so it is never verified;
- a bus load estimate per channel when `bitrate` is given (see `_bus_load`).

Findings carry the count and the first `Limits.max_refs` timestamps and frame indices (0-based
positions in the trace, error frames included); at most `Limits.max_findings` per kind, the rest
counted in `omitted.findings`.
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from benchwarden.analysis.collect import Bitrate, BusData, Collected, Key, Refs, collect
from benchwarden.analysis.collect import frame_bits as frame_bits
from benchwarden.analysis.dbc import Dbc, MessageInfo, SignalInfo
from benchwarden.analysis.limits import DEFAULT_LIMITS, Limits
from benchwarden.analysis.model import (
    MIN_SPAN_S,
    BusLoad,
    Finding,
    FindingKind,
    Frame,
    TraceSummary,
    TriageFindings,
)
from benchwarden.analysis.summary import summary_of
from benchwarden.analysis.timing import cycle_of, irregular_gaps

COUNTER_WORDS = frozenset(("counter", "cnt", "cntr", "ctr", "alive", "seq", "sqc", "seqcnt"))
COUNTER_PAIRS = frozenset(
    (("seq", "no"), ("seq", "num"), ("seq", "nr"), ("sequence", "number"), ("seq", "number"))
)
CHECKSUM_WORDS = frozenset(("crc", "checksum", "chksum", "chks", "chk", "cks", "csum"))
CHECKSUM_PAIRS = frozenset((("chk", "sum"), ("check", "sum")))
CHANCE_BITS = 30  # a stuck-checksum run must be at most 2^-30 likely by chance
MAX_COUNTER_BITS = 32
FULL_WINDOW = 0.9  # seconds of a bus-load window that must lie inside the trace
_WORDS = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")


def name_words(name: str) -> list[str]:
    """The words of a signal name, lower case, split at `_` and camelCase; numbers dropped
    (`AliveCounter_2` -> ["alive", "counter"], `CRC8` -> ["crc"])."""
    return [w.lower() for w in _WORDS.findall(name) if not w.isdigit()]


def _matches(name: str, words: frozenset[str], pairs: frozenset[tuple[str, str]]) -> bool:
    parts = name_words(name)
    if not parts:
        return False
    return parts[-1] in words or (len(parts) >= 2 and (parts[-2], parts[-1]) in pairs)


def is_counter_name(name: str) -> bool:
    """True for names ending in a counter word (`AliveCounter`, `EngSpd_Cnt`, `MotorSeqNo`);
    False for `Throttle_Pcnt`, `SequenceMode`, `AliveTime`, `Discnt`, `Seq_Valid`."""
    return _matches(name, COUNTER_WORDS, COUNTER_PAIRS)


def is_checksum_name(name: str) -> bool:
    """True for names ending in a checksum word (`Checksum`, `E2E_CRC8`, `ChkSum`); False for
    `ChkEngineLamp`."""
    return _matches(name, CHECKSUM_WORDS, CHECKSUM_PAIRS)


def stuck_run(bits: int) -> int:
    """Consecutive changed payloads with an unchanged n-bit checksum that make it `stuck`."""
    return max(1, math.ceil(CHANCE_BITS / max(1, bits)))


@dataclass
class _Counter:
    signal: SignalInfo
    refs: Refs
    previous: int | None = None


@dataclass
class _Checksum:
    signal: SignalInfo
    refs: Refs
    need: int
    previous: int | float | None = None
    previous_data: bytes | None = None
    run: int = 0
    run_ts: float = 0.0
    run_index: int = 0
    stuck_frames: int = 0
    longest: int = 0


class _DbcChecks:
    """The per-frame DBC checks of triage (a `FrameCheck`)."""

    def __init__(self, dbc: Dbc, max_refs: int) -> None:
        self.dbc = dbc
        self.max_refs = max_refs
        self.infos: dict[Key, MessageInfo | None] = {}
        self.unknown: dict[Key, Refs] = {}
        self.dlc: dict[Key, Refs] = {}
        self.dlc_seen: dict[Key, set[int]] = defaultdict(set)
        self.counters: dict[Key, list[_Counter]] = {}
        self.checksums: dict[Key, list[_Checksum]] = {}

    def __call__(self, frame: Frame, index: int, key: Key) -> None:
        if key in self.infos:
            info = self.infos[key]
        else:
            info = self.infos[key] = self.dbc.message(key[1], key[2])
            if info is not None:
                self.counters[key] = [
                    _Counter(s, Refs(self.max_refs))
                    for s in info.signals
                    if is_counter_name(s.name)
                    and not s.is_signed
                    and not s.is_float
                    and s.length <= MAX_COUNTER_BITS
                ]
                self.checksums[key] = [
                    _Checksum(s, Refs(self.max_refs), stuck_run(s.length))
                    for s in info.signals
                    if is_checksum_name(s.name) and not s.is_float
                ]
        if info is None:
            refs = self.unknown.get(key)
            if refs is None:
                refs = self.unknown[key] = Refs(self.max_refs)
            refs.add(frame.ts, index)
            return
        if frame.is_remote:
            return  # no data to check
        if frame.length != info.length:
            refs = self.dlc.get(key)
            if refs is None:
                refs = self.dlc[key] = Refs(self.max_refs)
            refs.add(frame.ts, index)
            self.dlc_seen[key].add(frame.length)
            return
        counters, checksums = self.counters[key], self.checksums[key]
        if counters or checksums:
            values = self.dbc.decode(frame, raw=True)
            if values is not None:
                _watch(frame, index, values, counters, checksums)


def _watch(
    frame: Frame,
    index: int,
    values: Mapping[str, Any],
    counters: list[_Counter],
    checksums: list[_Checksum],
) -> None:
    for c in counters:
        value = values.get(c.signal.name)
        if not isinstance(value, int):
            continue  # not decoded in this frame (another multiplexer value)
        if c.previous is not None and value != (c.previous + 1) % (1 << c.signal.length):
            c.refs.add(frame.ts, index)
        c.previous = value
    for s in checksums:
        value = values.get(s.signal.name)
        if not isinstance(value, int):
            continue
        if s.previous_data is not None and frame.data != s.previous_data:
            if value == s.previous:
                if s.run == 0:
                    s.run_ts, s.run_index = frame.ts, index
                s.run += 1
                if s.run == s.need:
                    s.refs.add(s.run_ts, s.run_index)
                    s.stuck_frames += s.need
                elif s.run > s.need:
                    s.stuck_frames += 1
                s.longest = max(s.longest, s.run)
            else:
                s.run = 0
        s.previous, s.previous_data = value, frame.data


def _hex(can_id: int) -> str:
    return f"0x{can_id:X}"


def _label(key: Key, info: MessageInfo | None, multi: bool) -> str:
    channel, can_id, _ = key
    text = f"{_hex(can_id)} ({info.name})" if info is not None else _hex(can_id)
    return f"{text} on channel {channel}" if multi and channel is not None else text


class _Findings:
    """Findings per kind, at most `limit` each; the rest is counted."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.items: list[Finding] = []
        self.per_kind: dict[str, int] = defaultdict(int)
        self.omitted: dict[str, int] = defaultdict(int)

    def add(
        self,
        kind: FindingKind,
        message: str,
        refs: Refs | None,
        *,
        key: Key | None = None,
        channel: str | None = None,
        signal: str | None = None,
        heuristic: bool = False,
        details: dict[str, Any] | None = None,
        count: int | None = None,
    ) -> None:
        if self.per_kind[kind] >= self.limit:
            self.omitted[kind] += 1
            return
        self.per_kind[kind] += 1
        self.items.append(
            Finding(
                kind=kind,
                message=message,
                count=refs.count if refs is not None else (count or 1),
                can_id=None if key is None else key[1],
                extended=None if key is None else key[2],
                channel=channel if key is None else key[0],
                signal=signal,
                timestamps=tuple(refs.timestamps) if refs is not None else (),
                frame_indices=tuple(refs.indices) if refs is not None else (),
                heuristic=heuristic,
                details=details or {},
            )
        )


def triage_trace(
    frames: Iterable[Frame],
    dbc: Dbc | None = None,
    *,
    bitrate: Bitrate = None,
    limits: Limits | None = None,
) -> TriageFindings:
    """Triage `frames` (one pass). `bitrate` (bit/s) is one rate for every channel or a
    mapping channel -> rate. See the module docstring for the checks. Pure."""
    return analyze_trace(frames, dbc, bitrate=bitrate, limits=limits)[1]


def analyze_trace(
    frames: Iterable[Frame],
    dbc: Dbc | None = None,
    *,
    bitrate: Bitrate = None,
    limits: Limits | None = None,
) -> tuple[TraceSummary, TriageFindings]:
    """The summary and the triage of `frames` from one pass (a browser reads the trace once).
    Pure."""
    _, summary, triage = analyze_pass(frames, dbc, bitrate=bitrate, limits=limits)
    assert triage is not None  # noqa: S101 - with_triage is on
    return summary, triage


def analyze_pass(
    frames: Iterable[Frame],
    dbc: Dbc | None = None,
    *,
    bitrate: Bitrate = None,
    limits: Limits | None = None,
    keep_payloads: bool = False,
    with_triage: bool = True,
) -> tuple[Collected, TraceSummary, TriageFindings | None]:
    """The collected frames (with payload rows when `keep_payloads`), the summary and, when
    `with_triage`, the triage, from one pass (failure triage needs all three). Pure."""
    lim = limits or DEFAULT_LIMITS
    checks = _DbcChecks(dbc, lim.max_refs) if dbc is not None and with_triage else None
    collected = collect(
        frames,
        max_ids=lim.max_ids,
        max_refs=lim.max_refs,
        bitrate=bitrate,
        check=checks,
        keep_payloads=keep_payloads,
        max_payload_bytes=lim.max_payload_bytes,
    )
    summary = summary_of(collected, dbc, lim)
    if not with_triage:
        return collected, summary, None
    return collected, summary, _triage(collected, dbc, checks, bitrate, lim)


def bus_loads(collected: Collected, bitrate: Bitrate) -> tuple[BusLoad, ...]:
    """The bus load per channel of collected frames (the triage's estimate, without notes)."""
    return _bus_loads(collected, bitrate, [])


def _triage(
    collected: Collected,
    dbc: Dbc | None,
    checks: _DbcChecks | None,
    bitrate: Bitrate,
    lim: Limits,
) -> TriageFindings:
    out = _Findings(lim.max_findings)
    notes: list[str] = []
    multi = len(collected.channels) > 1
    for channel in sorted(collected.errors, key=lambda c: c or ""):
        refs = collected.errors[channel]
        where = f"channel {channel}" if multi and channel is not None else "the bus"
        out.add(
            "error_frames",
            f"{refs.count} error frame(s) on {where}.",
            refs,
            channel=channel,
        )
    _cyclic(collected, dbc, multi, out, lim.max_refs)
    if dbc is not None and checks is not None:
        _dbc_findings(collected, dbc, checks, multi, out)
        if dbc.skipped:
            notes.append(
                f"{len(dbc.skipped)} DBC message(s) longer than 64 bytes were not used "
                f"({', '.join(dbc.skipped[:5])})."
            )
    else:
        notes.append(
            "No DBC: cycle times are the observed medians; the DLC, unknown-id, counter and "
            "checksum checks need a DBC."
        )
    loads = _bus_loads(collected, bitrate, notes)
    if collected.omitted_ids:
        notes.append(
            f"{collected.omitted_ids} id(s) beyond the first {lim.max_ids} were not analysed "
            f"({collected.omitted_id_frames} frame(s))."
        )
    for kind, n in sorted(out.omitted.items()):
        notes.append(f"{n} more {kind} finding(s) are not listed.")
    first, last = collected.first, collected.last
    return TriageFindings(
        frames=collected.frames,
        duration_s=(last - first) if first is not None and last is not None else 0.0,
        findings=tuple(sorted(out.items, key=Finding.sort_key)),
        bus_load=loads,
        notes=tuple(notes),
        truncated=collected.truncated,
        dbc_used=dbc is not None,
        omitted_ids=collected.omitted_ids,
        omitted_id_frames=collected.omitted_id_frames,
        omitted_findings=dict(out.omitted),
    )


def _cyclic(
    collected: Collected, dbc: Dbc | None, multi: bool, out: _Findings, max_refs: int
) -> None:
    for key in sorted(collected.keys, key=lambda k: (k[1], k[2], k[0] or "")):
        data = collected.keys[key]
        data.sort()
        ts, indices = data.stamps, data.indices
        info = dbc.message(key[1], key[2]) if dbc is not None else None
        found = cycle_of(ts, info.cycle_time_ms if info is not None else None)
        if found is None:
            continue
        cycle, source = found
        late, missing = Refs(max_refs), Refs(max_refs)
        missing_frames = 0
        worst_late = worst_missing = 0.0
        for i, is_late, n in irregular_gaps(ts, cycle):
            gap = ts[i] - ts[i - 1]
            if is_late:
                late.add(ts[i], indices[i])
                worst_late = max(worst_late, gap)
            else:
                missing.add(ts[i], indices[i])
                missing_frames += n
                worst_missing = max(worst_missing, gap)
        cycle_ms = cycle * 1000
        label = _label(key, info, multi)
        common = {"cycle_ms": cycle_ms, "cycle_source": source}
        if missing.count:
            out.add(
                "missing",
                f"{label} missed about {missing_frames} frame(s) in {missing.count} gap(s) "
                f"(cycle {cycle_ms:g} ms).",
                missing,
                key=key,
                details={
                    **common,
                    "missing_frames": missing_frames,
                    "worst_gap_ms": worst_missing * 1000,
                },
            )
        if late.count:
            out.add(
                "late",
                f"{label} arrived late {late.count} time(s) (a gap of 1.5 cycles or more, "
                f"made up by the next frame; cycle {cycle_ms:g} ms).",
                late,
                key=key,
                details={**common, "worst_gap_ms": worst_late * 1000},
            )


def _dbc_findings(
    collected: Collected, dbc: Dbc, checks: _DbcChecks, multi: bool, out: _Findings
) -> None:
    if collected.frames:
        seen = {(k[1], k[2]) for k in collected.keys}
        for m in dbc.messages:
            if m.cycle_time_ms is not None and (m.frame_id, m.extended) not in seen:
                out.add(
                    "absent",
                    f"{_hex(m.frame_id)} ({m.name}) never appeared; the DBC gives it a "
                    f"{m.cycle_time_ms:g} ms cycle.",
                    None,
                    key=(None, m.frame_id, m.extended),
                    details={"cycle_ms": m.cycle_time_ms},
                )
    for key in sorted(checks.dlc, key=lambda k: (k[1], k[2], k[0] or "")):
        refs = checks.dlc[key]
        info = checks.infos[key]
        if info is None:  # never: a DLC mismatch needs the message
            continue
        out.add(
            "dlc_mismatch",
            f"{_label(key, info, multi)} had {refs.count} frame(s) with a length other than the "
            f"DBC's {info.length} bytes.",
            refs,
            key=key,
            details={"expected": info.length, "observed": sorted(checks.dlc_seen[key])},
        )
    for key in sorted(checks.unknown, key=lambda k: (k[1], k[2], k[0] or "")):
        refs = checks.unknown[key]
        out.add(
            "unknown_id",
            f"{_label(key, None, multi)} is not in the DBC ({refs.count} frame(s)).",
            refs,
            key=key,
        )
    for key in sorted(checks.counters, key=lambda k: (k[1], k[2], k[0] or "")):
        info = checks.infos[key]
        name = info.name if info is not None else _hex(key[1])
        where = f" on channel {key[0]}" if multi and key[0] is not None else ""
        for c in checks.counters[key]:
            if c.refs.count:
                out.add(
                    "counter_break",
                    f"{name}.{c.signal.name}{where} skipped or repeated {c.refs.count} time(s) "
                    "(expected +1 per frame).",
                    c.refs,
                    key=key,
                    signal=c.signal.name,
                    heuristic=True,
                    details={"bits": c.signal.length},
                )
        for s in checks.checksums[key]:
            if s.refs.count:
                out.add(
                    "checksum_stuck",
                    f"{name}.{s.signal.name}{where} kept its value over {s.need} or more "
                    f"consecutive changed payloads ({s.refs.count} time(s)).",
                    s.refs,
                    key=key,
                    signal=s.signal.name,
                    heuristic=True,
                    details={
                        "bits": s.signal.length,
                        "min_run": s.need,
                        "longest_run": s.longest,
                        "stuck_frames": s.stuck_frames,
                    },
                )


def _bus_loads(collected: Collected, bitrate: Bitrate, notes: list[str]) -> tuple[BusLoad, ...]:
    if bitrate is None:
        notes.append("No bitrate given: the bus load is not estimated.")
        return ()
    loads: list[BusLoad] = []
    short: list[str] = []
    no_rate: list[str] = []
    fd = 0
    for channel in sorted(collected.buses, key=lambda c: c or ""):
        bus = collected.buses[channel]
        label = channel if channel is not None else "(none)"
        if bus.bitrate <= 0:
            no_rate.append(label)
            continue
        load = _bus_load(channel, bus)
        if load is None:
            short.append(label)
            continue
        fd += load.fd_frames
        loads.append(load)
    if short:
        notes.append(f"Too few frames to estimate the bus load on channel(s) {', '.join(short)}.")
    if no_rate:
        notes.append(f"No bitrate for channel(s) {', '.join(no_rate)}: no bus load there.")
    if fd:
        notes.append("CAN FD frames are counted at the nominal bitrate (an overestimate).")
    if loads and collected.error_count:
        notes.append("Error frames are not included in the bus load.")
    return tuple(loads)


def _bus_load(channel: str | None, bus: BusData) -> BusLoad | None:
    """Bus load of one channel. The time base is the span plus one mean frame interval:
    N frames sent at a steady rate cover N intervals, not N - 1 (the span alone overestimates
    short traces: 3 frames 1 ms apart are 3 frames in 3 ms). The busiest second is the busiest
    window [first + w, first + w + 1) that lies at least 90 % inside that time base, its bits
    divided by the time it covers; it is at least the mean."""
    if bus.frames < 2:
        return None
    span = bus.last - bus.first
    if span < MIN_SPAN_S:
        return None
    base = span * bus.frames / (bus.frames - 1)
    capacity = bus.bitrate * base
    low = 100.0 * bus.min_bits / capacity
    high = 100.0 * bus.max_bits / capacity
    estimate = (low + high) / 2
    end = bus.first + base
    peak = estimate
    for w, bits in bus.windows.items():
        start = bus.anchor + w
        covered = min(start + 1, end) - max(start, bus.first)
        if covered >= FULL_WINDOW:
            peak = max(peak, 100.0 * bits / 2 / (bus.bitrate * covered))
    return BusLoad(
        channel=channel,
        bitrate=bus.bitrate,
        frames=bus.frames,
        min_pct=low,
        max_pct=high,
        estimate_pct=estimate,
        peak_pct=peak,
        fd_frames=bus.fd,
    )

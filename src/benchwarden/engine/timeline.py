"""The Timeline: one streaming pass from frames to what checks and the diff need (ENGINE_SPEC §2).

Per key `(channel, id, extended)` it keeps the timestamps (`array('q')`, ns) and DLCs and, for
ids the DBCs know, one payload row per frame (8 or 64 bytes), so a signal is decoded per column
afterwards (`analysis.signals.Decoder`, a shift and a mask per frame). Unknown ids keep their
timestamps and DLCs and are counted, never dropped. Error frames are kept per channel.

Events (bounded by `max_events`, the earliest kept): every error frame, gaps of at least
`gap_cycles` expected periods (the DBC's `GenMsgCycleTime`, else the observed median period of
an id with at least 3 frames), the first and last frame of each id, and the state changes of
labelled (`VAL_`) signals.
"""

from __future__ import annotations

import heapq
import itertools
import math
import statistics
from array import array
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

from benchwarden.analysis.collect import KeyData
from benchwarden.analysis.dbc import MessageInfo, SignalInfo
from benchwarden.analysis.errors import TraceFormatError
from benchwarden.analysis.signals import Decoder
from benchwarden.engine.decode import DbcSet
from benchwarden.engine.model import (
    Event,
    Frame,
    Json,
    Key,
    TraceMeta,
    id_text,
    key_text,
)
from benchwarden.engine.readers import TraceFormat, detect_format, file_digest, open_frames

MIN_FRAMES_FOR_PERIOD = 3


@dataclass(frozen=True, slots=True)
class TimelineOptions:
    max_frames: int = 50_000_000
    max_events: int = 100_000
    max_ids: int = 65_536  # distinct (channel, id, id type) keys; a real bus has far fewer
    gap_cycles: float = 2.0


class KeyRows(KeyData):
    """The data frames of one key: `ns`/`dlcs` always, payload rows (inherited) for known ids.
    Remote frames are requests, not transmissions of the message: they are kept apart in
    `remote_ns` and take no part in timing or decoding."""

    __slots__ = ("dlcs", "ns", "ns_last", "remote", "remote_ns")

    def __init__(self, width: int) -> None:
        super().__init__(width)
        self.ns: array[int] = array("q")
        self.dlcs: array[int] = array("B")
        self.ns_last = -(2**63)
        self.remote = 0
        self.remote_ns: array[int] = array("q")

    def sort_by_time(self) -> None:
        """Put the rows in time order (stable for equal times)."""
        if self.ordered:
            return
        order = sorted(range(len(self.ns)), key=self.ns.__getitem__)
        self.ns = array("q", (self.ns[i] for i in order))
        self.dlcs = array("B", (self.dlcs[i] for i in order))
        if self.payload is not None and self.lengths is not None:
            w, rows = self.width, memoryview(self.payload)
            self.payload = bytearray(b"".join(rows[i * w : (i + 1) * w] for i in order))
            self.lengths = array("B", (self.lengths[i] for i in order))
        self.ordered = True

    def widen(self) -> None:
        """Rows of 8 bytes become rows of 64 (a CAN FD frame after classic ones)."""
        if self.payload is None or self.width == 64:
            return
        old, w = bytes(self.payload), self.width
        self.payload = bytearray(
            b"".join(old[i : i + w].ljust(64, b"\x00") for i in range(0, len(old), w))
        )
        self.width = 64


@dataclass(frozen=True, slots=True)
class SignalSeries:
    """One decoded signal over a key's frames (time order)."""

    key: Key
    message: MessageInfo
    signal: SignalInfo
    ts_ns: Sequence[int]
    values: Sequence[float | int]
    raw: Sequence[int | float]

    def label(self, raw: int | float) -> str | None:
        for number, text in self.signal.choice_labels:
            if number == raw:
                return text
        return None


@dataclass
class Timeline:
    meta: TraceMeta
    keys: dict[Key, KeyRows]
    infos: dict[Key, MessageInfo]
    error_frames: dict[str | None, array[int]]
    events: tuple[Event, ...]
    events_omitted: int
    dbcs: DbcSet
    _decoders: dict[Key, Decoder] = field(default_factory=dict, repr=False)

    def ordered_keys(self) -> list[Key]:
        return sorted(self.keys, key=lambda k: (k[0] or "", k[1], k[2]))

    def keys_of(self, info: MessageInfo) -> list[Key]:
        """Every key the DBC message matched (one per channel; J1939: per source address)."""
        return [k for k in self.ordered_keys() if self.infos.get(k) is info]

    def period_ns(self, key: Key) -> tuple[int, str] | None:
        """The expected period of a key: (ns, "dbc") or (ns, "observed"), or None."""
        info = self.infos.get(key)
        if info is not None and info.cycle_time_ms:
            return round(info.cycle_time_ms * 1_000_000), "dbc"
        ns = self.keys[key].ns
        if len(ns) < MIN_FRAMES_FOR_PERIOD:
            return None
        gaps = [b - a for a, b in itertools.pairwise(ns)]
        median = int(statistics.median(gaps))
        return (median, "observed") if median > 0 else None

    def decoder(self, key: Key) -> Decoder | None:
        info = self.infos.get(key)
        rows = self.keys.get(key)
        if info is None or rows is None or rows.payload is None:
            return None
        dec = self._decoders.get(key)
        if dec is None:
            dec = self._decoders[key] = Decoder(rows, info)
        return dec

    def signal(self, key: Key, signal: SignalInfo) -> SignalSeries | None:
        """`signal` decoded over the frames of `key`, or None (unknown id, multiplexed signal,
        no decodable frame)."""
        dec = self.decoder(key)
        if dec is None:
            return None
        col = dec.column(signal)
        if col is None or not col.positions:
            return None
        ns = self.keys[key].ns
        ts, values, raw = [], [], []
        for i, v, r in zip(col.positions, col.values, col.raw, strict=True):
            if math.isfinite(v):  # a hostile scale can push a value past the float range
                ts.append(ns[i])
                values.append(v)
                raw.append(r)
        if not ts:
            return None
        return SignalSeries(key, self.infos[key], signal, ts, values, raw)

    def last_ns(self) -> int | None:
        return self.meta.last_ts_ns


def _width(info: MessageInfo | None, frame: Frame) -> int:
    if info is None:
        return 0
    return 64 if max(info.length, frame.dlc) > 8 else 8


def build_timeline(
    frames: Iterable[Frame],
    dbcs: DbcSet,
    *,
    file: str = "",
    fmt: str = "",
    sha256: str = "",
    size: int = 0,
    options: TimelineOptions | None = None,
) -> Timeline:
    """Read `frames` once into a Timeline. Pure apart from consuming `frames`."""
    opts = options or TimelineOptions()
    keys: dict[Key, KeyRows] = {}
    infos: dict[Key, MessageInfo] = {}
    errors: dict[str | None, array[int]] = {}
    lookup = dbcs.lookup
    count = 0
    truncated = False
    first: int | None = None
    last: int | None = None
    for frame in frames:
        if count >= opts.max_frames:
            truncated = True
            break
        count += 1
        ts = frame.timestamp_ns
        if first is None or ts < first:
            first = ts
        if last is None or ts > last:
            last = ts
        if frame.is_error_frame:
            errors.setdefault(frame.channel, array("q")).append(ts)
            continue
        key = (frame.channel, frame.arbitration_id, frame.is_extended)
        rows = keys.get(key)
        if rows is None:
            if len(keys) >= opts.max_ids:
                raise TraceFormatError(
                    f"The trace {Path(file).name or '(unnamed)'} has more than {opts.max_ids} "
                    "distinct CAN ids (per channel).",
                    hint="Check that the file is a CAN trace; random data reads as many ids.",
                )
            info = lookup(frame.arbitration_id, frame.is_extended)
            rows = keys[key] = KeyRows(_width(info, frame))
            if info is not None:
                infos[key] = info
        if frame.is_remote:
            rows.remote += 1
            rows.remote_ns.append(ts)
            continue
        if ts < rows.ns_last:
            rows.ordered = False
        else:
            rows.ns_last = ts
        rows.ns.append(ts)
        rows.dlcs.append(min(frame.dlc, 255))
        payload = rows.payload
        if payload is not None and rows.lengths is not None:
            data = frame.data
            if len(data) > rows.width:
                rows.widen()
                payload = cast("bytearray", rows.payload)  # widen keeps a payload
            width = rows.width
            payload += data[:width].ljust(width, b"\x00") if len(data) < width else data[:width]
            rows.lengths.append(len(data))
    for rows in keys.values():
        rows.sort_by_time()
        if any(b < a for a, b in itertools.pairwise(rows.remote_ns)):
            rows.remote_ns = array("q", sorted(rows.remote_ns))
    for stamps in errors.values():
        if any(b < a for a, b in itertools.pairwise(stamps)):
            stamps[:] = array("q", sorted(stamps))
    error_count = sum(len(v) for v in errors.values())
    channels = {k[0] for k in keys} | set(errors)
    meta = TraceMeta(
        file=Path(file).name,
        format=fmt,
        sha256=sha256,
        bytes=size,
        frames=count,
        error_frames=error_count,
        first_ts_ns=first,
        last_ts_ns=last,
        channels=tuple(sorted(c for c in channels if c is not None)),
        frames_per_id={
            key_text(k): len(v.ns) + v.remote for k, v in sorted(keys.items(), key=_sort_key)
        },
        unknown_ids={
            key_text(k): len(v.ns) + v.remote
            for k, v in sorted(keys.items(), key=_sort_key)
            if k not in infos
        },
        truncated=truncated,
    )
    tl = Timeline(meta, keys, infos, errors, (), 0, dbcs)
    total = 0

    def counted() -> Iterator[Event]:
        nonlocal total
        for event in _events(tl, opts):
            total += 1
            yield event

    # The earliest `max_events`, holding at most that many at a time (a trace of error frames
    # would otherwise build one Event per frame).
    tl.events = tuple(heapq.nsmallest(opts.max_events, counted(), key=Event.order))
    tl.events_omitted = total - len(tl.events)
    return tl


def _sort_key(item: tuple[Key, KeyRows]) -> tuple[str, int, bool]:
    k = item[0]
    return (k[0] or "", k[1], k[2])


def _subject(tl: Timeline, key: Key) -> str:
    info = tl.infos.get(key)
    ident = id_text(key[1], key[2])
    return f"{info.name} ({ident})" if info is not None else ident


def _events(tl: Timeline, opts: TimelineOptions) -> Iterator[Event]:
    for channel, stamps in sorted(tl.error_frames.items(), key=lambda kv: kv[0] or ""):
        subject = f"CAN {channel}"
        for ts in stamps:
            yield Event("error_frame", ts, channel, subject)
    for key in tl.ordered_keys():
        ns = tl.keys[key].ns
        if not ns:
            continue  # only remote frames (requests)
        subject = _subject(tl, key)
        yield Event("first_frame", ns[0], key[0], subject)
        yield Event("last_frame", ns[-1], key[0], subject)
        period = tl.period_ns(key)
        if period is not None:
            expected, source = period
            limit = opts.gap_cycles * expected
            for a, b in itertools.pairwise(ns):
                if b - a >= limit:
                    details: dict[str, Json] = {
                        "gap_ns": b - a,
                        "expected_ns": expected,
                        "period_source": source,
                        "until_ns": b,
                    }
                    yield Event("gap", a, key[0], subject, details)
        info = tl.infos.get(key)
        if info is None:
            continue
        for signal in info.signals:
            if not signal.choice_labels:
                continue
            series = tl.signal(key, signal)
            if series is None:
                continue
            previous: int | float | None = None
            for t, raw in zip(series.ts_ns, series.raw, strict=True):
                if raw != previous:
                    label = series.label(raw)
                    yield Event(
                        "state_change",
                        t,
                        key[0],
                        f"{info.name}.{signal.name}",
                        {
                            "raw": raw,
                            "label": label,
                            "from_raw": previous,
                            "initial": previous is None,
                        },
                    )
                    previous = raw


def timeline_of_file(
    path: Path,
    dbcs: DbcSet,
    *,
    fmt: TraceFormat | None = None,
    options: TimelineOptions | None = None,
) -> Timeline:
    """The Timeline of a trace file (its sha256 first, then one streaming pass)."""
    kind = fmt or detect_format(path)
    sha, size = file_digest(path)
    with open_frames(path, kind) as frames:
        return build_timeline(
            frames, dbcs, file=path.name, fmt=kind, sha256=sha, size=size, options=options
        )

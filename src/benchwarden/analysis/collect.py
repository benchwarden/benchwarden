"""The single pass over a trace that the summary and triage share (internal).

Per (channel, id, id type) key it keeps the timestamps and frame indices in `array`s (16 bytes
a frame instead of a tuple of two boxed numbers, ~5x less memory), at most `max_ids` keys
(further keys are only counted); per channel the error frames and, with a bitrate, the bus-load
bit counts. Triage adds its DBC checks through `FrameCheck`.

Failure triage (`keep_payloads`) also keeps every payload as a fixed-width row per key (8 bytes,
or 64 when the key's first frame is longer than 8) with the frame's real length beside it, so
signals can be decoded per column after the single pass (`array("Q")` reads 8-byte rows at C
speed), and every error frame's timestamp. Rows cost 9 bytes a classic frame; beyond
`max_payload_bytes` all rows are dropped (`payloads_dropped`) and signal checks are skipped.
"""

from __future__ import annotations

import math
from array import array
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field

from benchwarden.analysis.errors import TraceFormatError
from benchwarden.analysis.load import FrameStream
from benchwarden.analysis.model import Frame

Key = tuple[str | None, int, bool]  # (channel, CAN id, extended)
Bitrate = int | Mapping[str | None, int] | None
MAX_CHANNELS = 1024


@dataclass
class Refs:
    """Occurrences of one finding: the count and the first `limit` references."""

    limit: int
    count: int = 0
    timestamps: list[float] = field(default_factory=list)
    indices: list[int] = field(default_factory=list)

    def add(self, ts: float, index: int) -> None:
        self.count += 1
        if len(self.indices) < self.limit:
            self.timestamps.append(ts)
            self.indices.append(index)


class KeyData:
    """The frames of one key, in file order (`sort()` puts them in time order)."""

    __slots__ = ("indices", "last", "lengths", "ordered", "payload", "stamps", "width")

    def __init__(self, width: int = 0) -> None:
        self.stamps = array("d")
        self.indices = array("q")
        self.ordered = True
        self.last = -math.inf  # the latest timestamp so far, to notice out-of-order frames
        # Payload rows (failure triage only): `width` bytes per frame, zero-padded, and the
        # frame's own length (0 for remote frames) so short frames are never decoded.
        self.width = width
        self.payload: bytearray | None = bytearray() if width else None
        self.lengths: array[int] | None = array("B") if width else None

    def sort(self) -> None:
        if self.ordered:
            return
        order = sorted(range(len(self.stamps)), key=self.stamps.__getitem__)
        self.stamps = array("d", (self.stamps[i] for i in order))
        self.indices = array("q", (self.indices[i] for i in order))
        if self.payload and self.lengths is not None:
            w, rows = self.width, memoryview(self.payload)
            self.payload = bytearray(b"".join(rows[i * w : (i + 1) * w] for i in order))
            self.lengths = array("B", (self.lengths[i] for i in order))
        self.ordered = True


@dataclass
class BusData:
    """Bus-load accounting of one channel. Windows are whole seconds counted from the
    channel's first frame in file order (`anchor`): window w is [anchor + w, anchor + w + 1)."""

    bitrate: int
    anchor: float
    first: float
    last: float
    frames: int = 0
    min_bits: int = 0
    max_bits: int = 0
    fd: int = 0
    windows: dict[int, int] = field(default_factory=dict)  # window -> min + max bits


def frame_bits(frame: Frame) -> tuple[int, int]:
    """(bits without stuffing, bits with worst-case stuffing) of a data or remote frame
    (classic CAN formula; a remote frame carries no data bits; CAN FD frames use the same
    formula with their data length, at the nominal bitrate: an overestimate)."""
    return _bits(frame.extended, 0 if frame.is_remote else frame.length)[:2]


def _bits(extended: bool, n: int) -> tuple[int, int, int]:
    if extended:
        base, stuffable = 67 + 8 * n, 54 + 8 * n
    else:
        base, stuffable = 47 + 8 * n, 34 + 8 * n
    high = base + (stuffable - 1) // 4
    return base, high, base + high


FrameCheck = Callable[[Frame, int, Key], None]


@dataclass
class Collected:
    frames: int = 0
    first: float | None = None
    last: float | None = None
    keys: dict[Key, KeyData] = field(default_factory=dict)
    errors: dict[str | None, Refs] = field(default_factory=dict)
    error_count: int = 0
    buses: dict[str | None, BusData] = field(default_factory=dict)
    channels: set[str | None] = field(default_factory=set)
    omitted_ids: int = 0
    omitted_id_frames: int = 0
    truncated: bool = False
    error_times: array[float] | None = None  # every error frame's timestamp (keep_payloads)
    payloads_dropped: bool = False  # the rows exceeded max_payload_bytes and were dropped


def _bitrate_of(bitrate: Bitrate, channel: str | None) -> int | None:
    if bitrate is None:
        return None
    if isinstance(bitrate, int):
        return bitrate
    return bitrate.get(channel)


def collect(
    frames: Iterable[Frame],
    *,
    max_ids: int,
    max_refs: int,
    bitrate: Bitrate = None,
    check: FrameCheck | None = None,
    keep_payloads: bool = False,
    max_payload_bytes: int = 0,
) -> Collected:
    """One pass over `frames`. `check(frame, index, key)` runs for every tracked data frame.
    `keep_payloads` keeps the payload rows and error timestamps (see the module docstring)."""
    out = Collected()
    keep = keep_payloads
    error_times = out.error_times = array("d") if keep else None
    stored = 0
    keys = out.keys
    omitted: set[int] = set()  # packed keys, ints: a million of them stay ~60 MB, not ~150 MB
    channel_numbers: dict[str | None, int] = {}
    bits_cache: dict[tuple[bool, int], tuple[int, int, int]] = {}  # (min, max, min + max)
    buses = out.buses
    first = last = 0.0
    count = 0
    for index, frame in enumerate(frames):
        ts, can_id, data, extended, fd, is_error, dlc, channel, remote, _ = frame
        if count == 0:
            first = last = ts
        elif ts < first:
            first = ts
        elif ts > last:
            last = ts
        count += 1
        if channel not in channel_numbers:
            if len(channel_numbers) >= MAX_CHANNELS:
                raise TraceFormatError(
                    f"The trace has more than {MAX_CHANNELS} channels.",
                    hint="Check the channel column or field.",
                )
            channel_numbers[channel] = len(channel_numbers)
        if is_error:
            if error_times is not None:
                error_times.append(ts)
            out.error_count += 1
            refs = out.errors.get(channel)
            if refs is None:
                refs = out.errors[channel] = Refs(max_refs)
            refs.add(ts, index)
            continue
        key = (channel, can_id, extended)
        entry = keys.get(key)
        if entry is None:
            if len(keys) >= max_ids:
                omitted.add((channel_numbers[channel] << 30) | (extended << 29) | can_id)
                out.omitted_id_frames += 1
                continue
            entry = keys[key] = KeyData((64 if fd or len(data) > 8 else 8) if keep else 0)
        if ts < entry.last:
            entry.ordered = False
        else:
            entry.last = ts
        entry.stamps.append(ts)
        entry.indices.append(index)
        if keep:
            rows = entry.payload
            if rows is not None and entry.lengths is not None:
                width = entry.width
                size = len(data)
                rows += data if size == width else data[:width].ljust(width, b"\0")
                entry.lengths.append(size)
                stored += width + 1
                if stored > max_payload_bytes:
                    keep = False
                    out.payloads_dropped = True
                    for k in keys.values():
                        k.payload, k.lengths = None, None
        if bitrate is not None:
            bus = buses.get(channel)
            if bus is None:
                rate = _bitrate_of(bitrate, channel)
                bus = buses[channel] = BusData(rate if rate and rate > 0 else 0, ts, ts, ts)
            length = 0 if remote else (dlc if dlc >= 0 else len(data))
            bits = bits_cache.get((extended, length))
            if bits is None:
                bits = bits_cache[(extended, length)] = _bits(extended, length)
            bus.frames += 1
            bus.min_bits += bits[0]
            bus.max_bits += bits[1]
            bus.fd += fd
            if ts < bus.first:
                bus.first = ts
            elif ts > bus.last:
                bus.last = ts
            windows = bus.windows
            window = int((ts - bus.anchor) // 1)
            windows[window] = windows.get(window, 0) + bits[2]
        if check is not None:
            check(frame, index, key)
    out.frames = count
    out.first, out.last = (first, last) if count else (None, None)
    out.channels = set(channel_numbers)
    out.omitted_ids = len(omitted)
    out.truncated = isinstance(frames, FrameStream) and frames.truncated
    return out

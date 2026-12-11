"""Signal columns for failure triage: decode one DBC signal over every frame of a message at once
from the payload rows the single pass kept (`collect.py`), and thin a series for a plot.

Rows of 8 bytes are read as an `array("Q")` (C speed) and each signal is a shift and a mask
per frame, so a signal costs about 0.1 µs a frame instead of a full `decode_message` call.
Frames shorter than the DBC message (and remote frames) are left out, as `Dbc.decode` leaves
them out. Multiplexed signals (`m<n>`) are not decoded here; their message's plain signals are.
"""

from __future__ import annotations

import itertools
import math
import re
import struct
from array import array
from collections.abc import Sequence
from dataclasses import dataclass

from benchwarden.analysis.collect import KeyData
from benchwarden.analysis.dbc import MessageInfo, Number, SignalInfo

_LITTLE = array("Q", b"\x01" + bytes(7))[0] == 1  # the machine's byte order (wasm: little)
_WORDS = re.compile(r"[A-Z]+[0-9]*(?![a-z])|[A-Z]?[a-z]+[0-9]*|[0-9]+")
SUPPLY_WORDS = frozenset(
    ("volt", "volts", "voltage", "vbat", "vbatt", "ubat", "ubatt", "kl30", "vsupply", "vsup")
)
_SUPPLY_PAIRS = frozenset((("v", "bat"), ("v", "batt"), ("u", "bat"), ("u", "batt")))
_VOLT_UNITS = {"v": 1.0, "volt": 1.0, "volts": 1.0, "mv": 0.001}


def words(name: str) -> list[str]:
    """The words of a signal name, lower case, split at `_` and camelCase, digits kept with
    their word (`KL30_Volt` -> ["kl30", "volt"], `BattVoltage` -> ["batt", "voltage"])."""
    return [w.lower() for w in _WORDS.findall(name)]


def supply_factor(signal: SignalInfo) -> float | None:
    """Volts per signal unit when the signal is named like a supply voltage, else None.

    Whole words only: a voltage word (`Volt`, `Voltage`, `KL30`, `VBat`, `UBatt`, ...), or a
    word starting with `batt` when the unit is volts (`BattVoltage`, `Batt_U` in V; not
    `BatteryTemp` in degC). The unit must be empty, V or mV."""
    unit = signal.unit.strip().lower()
    factor = _VOLT_UNITS.get(unit)
    if unit and factor is None:
        return None
    parts = words(signal.name)
    volt = any(w in SUPPLY_WORDS for w in parts) or any(
        pair in _SUPPLY_PAIRS for pair in itertools.pairwise(parts)
    )
    if volt:
        return factor or 1.0
    if factor is not None and any(w.startswith("batt") for w in parts):
        return factor
    return None


@dataclass(frozen=True, slots=True)
class Column:
    """One signal over a message's frames: `positions` index the key's rows (time order),
    `raw` the integer values (float signals: their IEEE values), `values` the physical ones.
    Frames that can't be decoded (short, remote, a non-finite float) are left out."""

    positions: Sequence[int]
    raw: list[int | float]
    values: list[Number]


def decodable(info: MessageInfo, signal: SignalInfo, width: int) -> bool:
    """Whether `column` can decode `signal` from rows of `width` bytes."""
    return (
        signal.multiplexer is None
        and info.length <= width
        and (signal.network_start + signal.length <= 8 * width)
    )


def _rows(key: KeyData) -> list[int] | array[int] | None:
    """Each row as an unsigned little-endian integer."""
    payload = key.payload
    if not payload:
        return None
    if key.width == 8:
        rows = array("Q")
        rows.frombytes(payload)
        if not _LITTLE:
            rows.byteswap()
        return rows
    view = memoryview(payload)
    w = key.width
    return [int.from_bytes(view[i : i + w], "little") for i in range(0, len(payload), w)]


class Decoder:
    """Decodes signals of one key's rows; the rows are converted once and shared."""

    def __init__(self, key: KeyData, info: MessageInfo) -> None:
        self.key = key
        self.info = info
        self._little = _rows(key)
        self._big: list[int] | array[int] | None = None
        lengths = key.lengths
        n = 0 if self._little is None else len(self._little)
        if lengths is not None and n and min(lengths) < info.length:
            need = info.length
            self.positions: Sequence[int] = [i for i, size in enumerate(lengths) if size >= need]
        else:
            self.positions = range(n)

    @property
    def rows(self) -> list[int] | array[int] | None:
        """Each row as an unsigned little-endian integer; None without rows."""
        return self._little

    def big_rows(self) -> list[int] | array[int]:
        """Each row as an unsigned big-endian integer (for Motorola signals), cached."""
        if self._big is None:
            little = self._little or []
            if self.key.width == 8 and isinstance(little, array):
                big = array("Q", little)
                big.byteswap()
                self._big = big
            else:
                w = self.key.width
                self._big = [int.from_bytes(x.to_bytes(w, "little"), "big") for x in little]
        return self._big

    def column(self, signal: SignalInfo) -> Column | None:
        """`signal` over the decodable frames, or None (no rows, multiplexed, too long)."""
        if self._little is None or not decodable(self.info, signal, self.key.width):
            return None
        length = signal.length
        mask = (1 << length) - 1
        if signal.little_endian:
            shift, source = signal.start, self._little
        else:
            shift = 8 * self.key.width - signal.network_start - length
            source = self.big_rows()
        positions = self.positions
        if isinstance(positions, range):
            raw: list[int | float] = [(x >> shift) & mask for x in source]
        else:
            raw = [(source[i] >> shift) & mask for i in positions]
        if signal.is_float:
            fmt = ">f" if length == 32 else ">d"
            floats = [struct.unpack(fmt, int(v).to_bytes(length // 8, "big"))[0] for v in raw]
            keep = [i for i, v in enumerate(floats) if math.isfinite(v)]
            if len(keep) != len(floats):
                positions = [positions[i] for i in keep]
                floats = [floats[i] for i in keep]
            raw = list(floats)
        elif signal.is_signed:
            top, full = 1 << (length - 1), 1 << length
            raw = [v - full if v >= top else v for v in raw]
        scale, offset = signal.scale, signal.offset
        values: list[Number] = (
            list(raw) if scale == 1 and offset == 0 else [v * scale + offset for v in raw]
        )
        return Column(positions, raw, values)


def downsample(
    stamps: Sequence[float], values: Sequence[float], max_points: int
) -> list[tuple[float, float]]:
    """At most `max_points` (t, value) points of a time-ordered series that keep its shape:
    the time span is cut into `max_points // 2` equal buckets and each bucket keeps its
    smallest and largest value, in time order (a spike or a dip always survives). Pure."""
    n = len(stamps)
    if n <= max_points:
        return list(zip(stamps, values, strict=True))
    buckets = max(1, max_points // 2)
    first, last = stamps[0], stamps[-1]
    span = last - first
    out: list[tuple[float, float]] = []
    current = -1
    lo = hi = 0
    for i in range(n):
        b = min(buckets - 1, int((stamps[i] - first) / span * buckets)) if span > 0 else 0
        if b != current:
            if current >= 0:
                out.extend(_pair(stamps, values, lo, hi))
            current, lo, hi = b, i, i
        else:
            v = values[i]
            if v < values[lo]:
                lo = i
            if v > values[hi]:
                hi = i
    out.extend(_pair(stamps, values, lo, hi))
    return out


def _pair(
    stamps: Sequence[float], values: Sequence[float], lo: int, hi: int
) -> list[tuple[float, float]]:
    if lo == hi:
        return [(stamps[lo], values[lo])]
    a, b = (lo, hi) if lo < hi else (hi, lo)
    return [(stamps[a], values[a]), (stamps[b], values[b])]

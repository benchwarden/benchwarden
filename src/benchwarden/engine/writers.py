"""Trace writers: ASC, BLF and CSV (ENGINE_SPEC §7). Deterministic: the output depends only on
the frames (no writing time), so the same frames give the same bytes.

- ASC keeps each frame's own timestamp (evidence slices line up with the report); 6 decimals,
  or 9 when a timestamp has sub-microsecond digits.
- BLF: a `LOGG` header, zlib `LOG_CONTAINER`s (about 128 KiB inflated each) of `CAN_MESSAGE`,
  `CAN_FD_MESSAGE_64` and `CAN_ERROR_EXT` objects with nanosecond timestamps; the layout
  python-can's `BLFWriter` writes. The header's object count and sizes are written on `close()`,
  so the output must be seekable.
- CSV: BenchWarden's CSV with every column the reader knows; or, with a DBC, one row per decoded
  signal ("long" CSV).
"""

from __future__ import annotations

import struct
import zlib
from collections.abc import Iterable
from typing import BinaryIO

from benchwarden.analysis.asc import FD_LENGTHS, asc_date
from benchwarden.analysis.dbc import decode_message
from benchwarden.analysis.errors import TraceFormatError
from benchwarden.engine.decode import DbcSet
from benchwarden.engine.model import NS, Frame

_DLC_TO_LEN = (0, 1, 2, 3, 4, 5, 6, 7, 8, 12, 16, 20, 24, 32, 48, 64)


def seconds_text(ns: int, *, digits: int | None = None) -> str:
    """Integer ns as decimal seconds, exactly (no float): 6 decimals unless sub-µs digits."""
    sign = "-" if ns < 0 else ""
    whole, frac = divmod(abs(ns), NS)
    if digits is None:
        digits = 6 if frac % 1000 == 0 else 9
    frac_text = f"{frac:09d}"[:digits]
    return f"{sign}{whole}.{frac_text}"


MAX_CHANNEL = 255  # BLF's CAN FD object stores the channel in one byte


def _channel_number(channel: str | None) -> int:
    """The channel number ASC and BLF store. A frame without a channel (a CSV without the
    column) is written as channel 1, as Vector tools number from 1; any other value is written
    as it is or refused, never replaced (a name like "CAN2" only fits a CSV)."""
    if channel is None:
        return 1
    if channel.isascii() and channel.isdigit() and int(channel) <= MAX_CHANNEL:
        return int(channel)
    raise TraceFormatError(
        f"The channel {channel[:20]!r} can't be written to ASC or BLF.",
        hint=f"ASC and BLF number channels 0 to {MAX_CHANNEL}; write a CSV to keep the name.",
    )


def _time(ts_ns: int) -> int:
    if ts_ns < 0:
        raise TraceFormatError(
            f"A frame at {seconds_text(ts_ns)} s can't be written: ASC and BLF times start at 0.",
            hint="Shift the trace so its first frame is at 0 s or later, or write a CSV.",
        )
    return ts_ns


# ------------------------------------------------------------------ ASC
ASC_FOOTER = "End TriggerBlock"


def asc_header(comment: str | None = None) -> list[str]:
    """The header lines of an ASC trace (`base hex`, `timestamps absolute`, dated 1970)."""
    date = asc_date(0.0)
    out = [f"date {date}", "base hex  timestamps absolute", "internal events logged"]
    if comment:
        out.extend(f"// {line}" for line in comment.splitlines())
    out += [f"Begin Triggerblock {date}", "0.000000 Start of measurement"]
    return out


def asc_line(f: Frame) -> str:
    """One frame as an ASC line (its own timestamp)."""
    ts = seconds_text(_time(f.timestamp_ns))
    channel = _channel_number(f.channel)
    direction = "Tx" if f.direction == "tx" else "Rx"
    if f.is_error_frame:
        return f"{ts} {channel}  ErrorFrame"
    arb = f"{f.arbitration_id:X}" + ("x" if f.is_extended else "")
    data = f.data.hex(" ").upper()
    if f.is_fd:
        dlc = _DLC_TO_LEN.index(f.dlc) if f.dlc in FD_LENGTHS else 15
        length = 0 if f.is_remote else len(f.data)
        return (
            f"{ts} CANFD {channel:>3} {direction}   {arb:>8}  {'':>32} 0 0 {dlc:x} "
            f"{length:>2} {data} {0:>8} {0:>4} {0x1000:>8X} "
            f"{0:>8} {0:>8} {0:>8} {0:>8} {0:>8}"
        )
    if f.is_remote:
        return f"{ts} {channel}  {arb:<15} {direction}   r {f.dlc:x} "
    return f"{ts} {channel}  {arb:<15} {direction}   d {f.dlc:x} {data}".rstrip()


def asc_lines(frames: Iterable[Frame], *, comment: str | None = None) -> Iterable[str]:
    """The lines of an ASC trace of `frames` (timestamps as given, `base hex`)."""
    yield from asc_header(comment)
    for f in frames:
        yield asc_line(f)
    yield ASC_FOOTER


def write_asc(frames: Iterable[Frame], out: BinaryIO, *, comment: str | None = None) -> None:
    """Write an ASC trace of `frames` to `out` (a binary stream)."""
    for line in asc_lines(frames, comment=comment):
        out.write(line.encode("ascii", errors="replace") + b"\n")


def to_asc_bytes(frames: Iterable[Frame], *, comment: str | None = None) -> bytes:
    return b"".join(
        line.encode("ascii", errors="replace") + b"\n"
        for line in asc_lines(frames, comment=comment)
    )


# ------------------------------------------------------------------ BLF
FILE_HEADER = struct.Struct("<4sLBBBBBBBBQQLL8H8H")
FILE_HEADER_SIZE = 144
OBJ_BASE = struct.Struct("<4sHHLL")
OBJ_V1 = struct.Struct("<LHHQ")
CONTAINER = struct.Struct("<H6xL4x")
CAN_MSG = struct.Struct("<HBBL8s")
CAN_FD_MSG_64 = struct.Struct("<BBBBLLLLLLLHBBL")
CAN_ERROR_EXT = struct.Struct("<HHLBBBxLLH2x8s")
CAN_MESSAGE, LOG_CONTAINER, CAN_ERROR_EXT_TYPE, CAN_FD_MESSAGE_64 = 1, 10, 73, 101
TIME_ONE_NANS = 2
CONTAINER_BYTES = 128 * 1024
_EPOCH_SYSTEMTIME = (1970, 1, 4, 1, 0, 0, 0, 0)  # year, month, weekday, day, h, m, s, ms


def _systemtime(ns: int | None) -> tuple[int, ...]:
    """A SYSTEMTIME of the 1970 epoch plus `ns` within its first day (relative traces carry no
    calendar date; this keeps the header valid and deterministic)."""
    if ns is None or ns < 0:
        return _EPOCH_SYSTEMTIME
    ms_total = min(ns // 1_000_000, 86_399_999)
    h, rem = divmod(ms_total, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return (1970, 1, 4, 1, h, m, s, ms)


def _object(kind: int, ts_ns: int, body: bytes) -> bytes:
    size = OBJ_BASE.size + OBJ_V1.size + len(body)
    head = OBJ_BASE.pack(b"LOBJ", OBJ_BASE.size + OBJ_V1.size, 1, size, kind)
    obj = head + OBJ_V1.pack(TIME_ONE_NANS, 0, 0, _time(ts_ns)) + body
    return obj + bytes(size % 4)


def blf_object(f: Frame) -> bytes:
    """The BLF object of one frame."""
    channel = _channel_number(f.channel)
    if f.is_error_frame:
        return _object(
            CAN_ERROR_EXT_TYPE,
            f.timestamp_ns,
            CAN_ERROR_EXT.pack(channel, 0, 0, 0, 0, 0, 0, 0, 0, bytes(8)),
        )
    raw_id = f.arbitration_id | (0x80000000 if f.is_extended else 0)
    tx = f.direction == "tx"
    if f.is_fd:
        flags = 0x1000 | (0x0010 if f.is_remote else 0)
        dlc = _DLC_TO_LEN.index(f.dlc) if f.dlc in FD_LENGTHS else 15
        data = b"" if f.is_remote else f.data
        body = CAN_FD_MSG_64.pack(
            channel, dlc, len(data), 0, raw_id, 0, flags, 0, 0, 0, 0, 0, 1 if tx else 0, 0, 0
        )
        return _object(CAN_FD_MESSAGE_64, f.timestamp_ns, body + data)
    flags = (0x80 if f.is_remote else 0) | (0x01 if tx else 0)
    data = b"" if f.is_remote else f.data
    return _object(
        CAN_MESSAGE,
        f.timestamp_ns,
        CAN_MSG.pack(channel, flags, f.dlc, raw_id, data.ljust(8, b"\x00")),
    )


class BlfWriter:
    """Writes frames as BLF to a seekable binary stream. Call `close()` to finish the header."""

    def __init__(self, out: BinaryIO, *, level: int = 6) -> None:
        self.out = out
        self.level = level
        self.buf = bytearray()
        self.objects = 0
        self.uncompressed = FILE_HEADER_SIZE
        self.first: int | None = None
        self.last: int | None = None
        self.start = out.tell()
        out.write(bytes(FILE_HEADER_SIZE))

    def write(self, frame: Frame) -> None:
        if self.first is None:
            self.first = frame.timestamp_ns
        self.last = frame.timestamp_ns
        self.buf += blf_object(frame)
        self.objects += 1
        if len(self.buf) >= CONTAINER_BYTES:
            self._flush()

    def _flush(self) -> None:
        if not self.buf:
            return
        data = bytes(self.buf)
        packed = zlib.compress(data, self.level)
        size = OBJ_BASE.size + CONTAINER.size + len(packed)
        self.out.write(OBJ_BASE.pack(b"LOBJ", OBJ_BASE.size, 1, size, LOG_CONTAINER))
        self.out.write(CONTAINER.pack(2, len(data)))
        self.out.write(packed + bytes(size % 4))
        self.uncompressed += OBJ_BASE.size + CONTAINER.size + len(data)
        self.buf.clear()

    def close(self) -> None:
        self._flush()
        end = self.out.tell()
        header = FILE_HEADER.pack(
            b"LOGG",
            FILE_HEADER_SIZE,
            0,  # application id: unknown (not a Vector tool)
            0,
            0,
            0,
            4,
            0,
            0,
            0,
            end - self.start,
            self.uncompressed,
            self.objects,
            0,
            *_systemtime(self.first),
            *_systemtime(self.last),
        )
        self.out.seek(self.start)
        self.out.write(header.ljust(FILE_HEADER_SIZE, b"\x00"))
        self.out.seek(end)


def write_blf(frames: Iterable[Frame], out: BinaryIO) -> None:
    writer = BlfWriter(out)
    for f in frames:
        writer.write(f)
    writer.close()


# ------------------------------------------------------------------ CSV
CSV_HEADER = "timestamp,id,data_hex,extended,dlc,error,fd,channel,remote,direction"
DECODED_HEADER = "timestamp,channel,id,message,signal,value,unit,label"


def _csv_text(value: str) -> str:
    """A CSV cell: quoted when needed; cells starting with = + - @ are prefixed with ' so a
    spreadsheet never runs them as a formula."""
    text = value
    if text[:1] in ("=", "+", "-", "@", "\t", "\r"):
        text = "'" + text
    if any(c in text for c in ',"\n\r'):
        text = '"' + text.replace('"', '""') + '"'
    return text


def csv_lines(frames: Iterable[Frame]) -> Iterable[str]:
    yield CSV_HEADER
    for f in frames:
        yield ",".join(
            (
                seconds_text(f.timestamp_ns, digits=9),
                f"0x{f.arbitration_id:X}",
                f.data.hex(),
                "1" if f.is_extended else "0",
                str(f.dlc),
                "1" if f.is_error_frame else "0",
                "1" if f.is_fd else "0",
                _csv_text(f.channel or ""),
                "1" if f.is_remote else "0",
                f.direction or "",
            )
        )


def _number_text(value: float | int) -> str:
    if isinstance(value, int):
        return str(value)
    return repr(round(value, 9))


def decoded_csv_lines(frames: Iterable[Frame], dbcs: DbcSet) -> Iterable[str]:
    """One row per decoded signal of each frame the DBCs know (frames they don't are skipped)."""
    yield DECODED_HEADER
    for f in frames:
        if f.is_error_frame or f.is_remote:
            continue
        info = dbcs.lookup(f.arbitration_id, f.is_extended)
        if info is None:
            continue
        values = decode_message(info, f.data)
        raws = decode_message(info, f.data, raw=True)
        if values is None or raws is None:
            continue
        ts = seconds_text(f.timestamp_ns, digits=9)
        ident = f"0x{f.arbitration_id:X}"
        for signal in info.signals:
            if signal.name not in values:
                continue
            label = dict(signal.choice_labels).get(raws[signal.name], "")
            yield ",".join(
                (
                    ts,
                    _csv_text(f.channel or ""),
                    ident,
                    _csv_text(info.name),
                    _csv_text(signal.name),
                    _number_text(values[signal.name]),
                    _csv_text(signal.unit),
                    _csv_text(label),
                )
            )


def write_lines(lines: Iterable[str], out: BinaryIO) -> None:
    for line in lines:
        out.write(line.encode("utf-8") + b"\n")

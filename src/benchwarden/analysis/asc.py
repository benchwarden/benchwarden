"""Vector ASC reading and writing, bounded and dependency-free (ADR-0020).

Reading follows what python-can's `ASCReader` accepts, for the lines a CAN trace is made of:

- header: `date ...`, `base hex|dec  timestamps absolute|relative`, `internal events logged`,
  `// comments`, `Begin Triggerblock ...`, `<ts> Start of measurement`, `End TriggerBlock`;
- classic frames: `<ts> <ch> <id>[x] Rx|Tx d <dlc> <bytes...> [extra fields]`, remote frames
  `<ts> <ch> <id>[x] Rx|Tx r [<dlc>]`, error frames `<ts> <ch> ErrorFrame ...`;
- CAN FD frames: `<ts> CANFD <ch> Rx|Tx <id>[x] [<name>] <brs> <esi> <dlc> <len> <bytes...>
  [extra fields]` and `<ts> CANFD <ch> Rx|Tx ErrorFrame ...`.

Other lines (statistics, J1939, comments) are skipped. Differences from python-can, on purpose:

- channels keep the file's numbering ("1" is CAN 1; python-can subtracts one);
- `timestamps relative` means what Vector means: each event's time is relative to the previous
  event (python-can reads them as absolute);
- invalid frames raise `TraceFormatError` with the line number instead of being accepted: a
  standard id above 0x7FF, an extended id above 0x1FFFFFFF, fewer data bytes than the DLC says,
  a classic DLC above 15, an invalid CAN FD length, or a line longer than `max_line_bytes`;
- a classic DLC of 9 to 15 means 8 data bytes (ISO 11898-1), not 12 to 64;
- input with no CAN frame and lines that are not ASC raises `TraceFormatError`
  ("No CAN frames found"); a header-only file (a capture of a silent bus) is 0 frames.
"""

from __future__ import annotations

import binascii
import io
import re
from collections.abc import Iterable, Iterator
from typing import BinaryIO

from benchwarden.analysis.errors import TraceFormatError
from benchwarden.analysis.model import MAX_ABS_TS, Frame

MAX_STD_ID = 0x7FF
MAX_EXT_ID = 0x1FFFFFFF
FD_LENGTHS = frozenset((0, 1, 2, 3, 4, 5, 6, 7, 8, 12, 16, 20, 24, 32, 48, 64))
_DLC_TO_LEN = (0, 1, 2, 3, 4, 5, 6, 7, 8, 12, 16, 20, 24, 32, 48, 64)

# The frame-line prefix (python-can's ASC_MESSAGE_REGEX, anchored and split into groups):
# 1 timestamp, 2 channel, 3 id (classic), 4 Tx|Rx (classic), 5 "ErrorFrame" (classic),
# 6 "CANFD".
_FRAME = re.compile(
    rb"[ \t]*(\d+\.\d+)[ \t]+(?:(\d+)[ \t]+(?:(\w+)[ \t]+(Tx|Rx)|(ErrorFrame))|(CANFD))",
    re.IGNORECASE | re.ASCII,
)
_BASE = re.compile(
    rb"[ \t]*base[ \t]+(hex|dec)(?:[ \t]+timestamps[ \t]+(absolute|relative))?",
    re.IGNORECASE | re.ASCII,
)
_DIRECTIONS = {b"rx": "rx", b"tx": "tx"}
_EVENT_TS = re.compile(rb"[ \t]*(\d+\.\d+)[ \t]", re.ASCII)
# Lines that belong to an ASC file without being frames: they make a header-only file valid.
_KNOWN = re.compile(
    rb"[ \t]*(?:date[ \t]|base[ \t]|(?:no[ \t]+)?internal[ \t]+events[ \t]+logged|//|"
    rb"begin[ \t]+triggerblock|end[ \t]+triggerblock|\d+\.\d+[ \t]+start[ \t]+of[ \t]+measurement)",
    re.IGNORECASE | re.ASCII,
)
_HINT = (
    "Check that the file is a Vector ASC trace with CAN frame lines "
    "(e.g. ' 0.010 1 100 Rx d 1 FF')."
)


def _fail(lineno: int, what: str) -> TraceFormatError:
    return TraceFormatError(f"ASC line {lineno}: {what}.", hint=_HINT)


def _can_id(token: bytes, base: int, lineno: int) -> tuple[int, bool]:
    extended = token[-1:] in (b"x", b"X")
    try:
        can_id = int(token[:-1] if extended else token, base)
    except ValueError:
        raise _fail(lineno, f"{token.decode('ascii', 'replace')!r} is not a CAN id") from None
    if can_id < 0 or can_id > (MAX_EXT_ID if extended else MAX_STD_ID):
        kind = "an extended" if extended else "a standard"
        raise _fail(lineno, f"0x{can_id:X} is out of range for {kind} id")
    return can_id, extended


def _data(tokens: list[bytes], count: int, base: int, lineno: int) -> bytes:
    if len(tokens) < count:
        raise _fail(lineno, f"the frame has {len(tokens)} data byte(s), not {count}")
    used = tokens[:count]
    try:
        if base == 16 and all(len(t) == 2 for t in used):
            return binascii.unhexlify(b"".join(used))  # the common case: one C call
        values = [int(t, base) for t in used]
    except (ValueError, binascii.Error):
        raise _fail(lineno, "a data byte is not a number in the file's base") from None
    if any(v < 0 or v > 255 for v in values):
        raise _fail(lineno, "a data byte is out of range (0 to 255)")
    return bytes(values)


def _number(token: bytes, base: int, lineno: int, what: str) -> int:
    try:
        return int(token, base)
    except ValueError:
        shown = token.decode("ascii", "replace")
        raise _fail(lineno, f"the {what} {shown!r} is not a number") from None


def _hex_run(body: bytes, count: int) -> bytes | None:
    """The first `count` bytes of `body` when it starts with exactly `count` two-digit hex
    tokens separated by single spaces (what Vector writes), else None. One C call instead of
    a split and a conversion per byte: the reader's hot path."""
    width = 3 * count - 1
    if len(body) < width or not (len(body) == width or body[width : width + 1].isspace()):
        return None
    try:
        data = bytes.fromhex(body[:width].decode("ascii"))
    except (ValueError, UnicodeDecodeError):
        return None
    return data if len(data) == count else None


def _classic(
    rest: bytes, ts: float, channel: str, id_token: bytes, base: int, n: int, direction: str | None
) -> Frame:
    can_id, extended = _can_id(id_token, base, n)
    parts = rest.split(None, 2)  # type, dlc, the data and extra fields unsplit
    if not parts:
        raise _fail(n, "the frame has no type (d or r) and DLC")
    if parts[0][:1] in (b"r", b"R"):  # remote frame: a requested length, no data
        dlc = _number(parts[1], base, n, "DLC") if len(parts) > 1 and parts[1].isdigit() else 0
        if dlc > 15:
            raise _fail(n, f"the DLC {dlc} is above 15")
        return Frame(ts, can_id, b"", extended, False, False, min(dlc, 8), channel, True, direction)
    if len(parts) < 2:
        raise _fail(n, "the frame has no DLC")
    dlc = _number(parts[1], base, n, "DLC")
    if dlc < 0 or dlc > 15:
        raise _fail(n, f"the DLC {dlc} is out of range (0 to 15)")
    length = dlc if dlc < 8 else 8  # classic CAN: a DLC of 9 to 15 means 8 bytes
    if not length:
        return Frame(ts, can_id, b"", extended, False, False, 0, channel, False, direction)
    body = parts[2] if len(parts) > 2 else b""
    data = _hex_run(body, length) if base == 16 else None
    if data is None:
        data = _data(body.split(None, length), length, base, n)
    return Frame(ts, can_id, data, extended, False, False, length, channel, False, direction)


def _fd(rest: bytes, ts: float, base: int, n: int) -> Frame:
    tokens = rest.split(None, 80)  # channel, dir, id, [name], brs, esi, dlc, len, 64 bytes, ...
    if len(tokens) < 3 or not tokens[0].isdigit():
        raise _fail(n, "the CAN FD line has no channel, direction and id")
    channel = tokens[0].decode("ascii")
    direction = _DIRECTIONS.get(tokens[1].lower())
    if tokens[2].lower().startswith(b"errorframe"):
        return Frame(ts, 0, b"", False, True, True, 0, channel, False)
    can_id, extended = _can_id(tokens[2], base, n)
    k = 3 if len(tokens) > 3 and tokens[3].isdigit() else 4  # an optional symbolic name
    if len(tokens) < k + 4:
        raise _fail(n, "the CAN FD line lacks BRS, ESI, DLC or data length")
    dlc = _number(tokens[k + 2], base, n, "DLC")
    length = _number(tokens[k + 3], 10, n, "data length")
    if dlc < 0 or dlc > 15:
        raise _fail(n, f"the DLC {dlc} is out of range (0 to 15)")
    if length not in FD_LENGTHS:
        raise _fail(n, f"the data length {length} is not a CAN FD length")
    if length == 0 and dlc > 0:  # python-can's convention for an FD line without data
        return Frame(
            ts, can_id, b"", extended, True, False, _DLC_TO_LEN[dlc], channel, True, direction
        )
    data = _data(tokens[k + 4 :], length, base, n)
    return Frame(ts, can_id, data, extended, True, False, length, channel, False, direction)


def asc_frames(data: bytes, *, max_line_bytes: int) -> Iterator[Frame]:
    """Frames of ASC bytes, in file order. Raises TraceFormatError (see the module docstring).
    Pure: reads only `data`."""
    return asc_frames_stream(io.BytesIO(data), max_line_bytes=max_line_bytes)


def asc_frames_stream(stream: BinaryIO, *, max_line_bytes: int) -> Iterator[Frame]:
    """Frames of an ASC trace read line by line from a binary file object, in file order: only
    one line (at most `max_line_bytes`) is held at a time. Raises TraceFormatError (see the
    module docstring). Reads only `stream`; the caller opens and closes it."""
    base = 16
    relative = False
    in_header = True
    seen_header = False
    previous = 0.0  # the last event time, for `timestamps relative`
    skipped = 0
    frames = 0
    channels: dict[bytes, str] = {}
    match_frame = _FRAME.match
    nonblank = False
    readline = stream.readline
    limit = max_line_bytes + 1
    n = 0
    while True:
        line = readline(limit)
        if not line:
            break
        n += 1
        if len(line) >= limit and not line.endswith(b"\n"):
            raise _fail(n, f"the line is longer than {max_line_bytes} bytes")
        m = match_frame(line)
        if m is None:
            if in_header and (b := _BASE.match(line)) is not None:
                base = 10 if b.group(1).lower() == b"dec" else 16
                relative = (b.group(2) or b"").lower() == b"relative"
                seen_header = True
            elif _KNOWN.match(line) is not None:
                seen_header = True
            elif line.strip():
                skipped += 1
            if not nonblank and line.strip():
                nonblank = True
            if relative and (e := _EVENT_TS.match(line)) is not None:
                previous += float(e.group(1))
            continue
        in_header = False
        stamp, raw_channel, id_token, dir_token, error, fd = m.groups()
        nonblank = True
        ts = float(stamp)
        if relative:
            ts = previous = previous + ts
        if ts > MAX_ABS_TS:
            raise _fail(n, f"the timestamp is above {MAX_ABS_TS:g} s")
        rest = line[m.end() :]
        if fd is not None:
            frame = _fd(rest, ts, base, n)
        else:
            channel = channels.get(raw_channel)
            if channel is None:
                channel = channels[raw_channel] = raw_channel.decode("ascii")
            if error is not None:
                frame = Frame(ts, 0, b"", False, False, True, 0, channel, False)
            else:
                direction = "tx" if dir_token[:1] in (b"T", b"t") else "rx"
                frame = _classic(rest, ts, channel, id_token, base, n, direction)
        frames += 1
        yield frame
    if frames == 0 and (skipped or not seen_header) and nonblank:
        raise TraceFormatError(
            "No CAN frames found in the ASC trace.",
            hint=f"{_HINT} {skipped} line(s) were not CAN frames.",
        )


# ------------------------------------------------------------------ writing
_DAYS = ("Thu", "Fri", "Sat", "Sun", "Mon", "Tue", "Wed")  # 1970-01-01 was a Thursday
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _civil(days: int) -> tuple[int, int, int]:
    """(year, month, day) of a day count since 1970-01-01 (H. Hinnant's civil_from_days).
    Pure arithmetic: the package has no clock and no `datetime`."""
    z = days + 719468
    era = (z if z >= 0 else z - 146096) // 146097
    doe = z - era * 146097
    yoe = (doe - doe // 1460 + doe // 36524 - doe // 146096) // 365
    doy = doe - (365 * yoe + yoe // 4 - yoe // 100)
    mp = (5 * doy + 2) // 153
    day = doy - (153 * mp + 2) // 5 + 1
    month = mp + 3 if mp < 10 else mp - 9
    return yoe + era * 400 + (month <= 2), month, day


def asc_date(epoch_s: float) -> str:
    """Vector's header date (`Thu Jan 01 00:00:00.000 1970`, UTC) of a Unix time; times before
    1990 (not a Unix time, e.g. a monotonic clock) give the epoch itself."""
    ms_total = round(epoch_s * 1000) if 631152000 <= epoch_s <= MAX_ABS_TS else 0
    days, ms_day = divmod(ms_total, 86_400_000)
    year, month, day = _civil(days)
    hours, rem = divmod(ms_day, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, ms = divmod(rem, 1000)
    weekday = _DAYS[days % 7]
    clock = f"{hours:02d}:{minutes:02d}:{seconds:02d}.{ms:03d}"
    return f"{weekday} {_MONTHS[month - 1]} {day:02d} {clock} {year}"


def _channel_number(channel: str | None) -> int:
    return int(channel) if channel is not None and channel.isdigit() and channel != "0" else 1


def to_asc(frames: Iterable[Frame]) -> bytes:
    """An ASC trace of `frames` (the layout python-can's ASCWriter writes; timestamps relative to
    the earliest frame, the header dated from it in UTC). Pure: returns the bytes."""
    items = list(frames)
    start = min((f.ts for f in items), default=0.0)
    date = asc_date(start)
    out = [
        f"date {date}",
        "base hex  timestamps absolute",
        "internal events logged",
        f"Begin Triggerblock {date}",
        f"{0.0: 9.6f} Start of measurement",
    ]
    for f in items:
        ts = f.ts - start
        channel = _channel_number(f.channel)
        arb = f"{f.can_id:X}" + ("x" if f.extended else "")
        if f.is_error:
            out.append(f"{ts: 9.6f} {channel}  ErrorFrame")
            continue
        data = f.data.hex(" ").upper()
        if f.fd:
            dlc = _DLC_TO_LEN.index(f.length) if f.length in FD_LENGTHS else 15
            out.append(
                f"{ts: 9.6f} CANFD {channel:>3} Rx   {arb:>8}  {'':>32} 0 0 {dlc:x} "
                f"{0 if f.is_remote else len(f.data):>2} {data} {0:>8} {0:>4} {0x1000:>8X} "
                f"{0:>8} {0:>8} {0:>8} {0:>8} {0:>8}"
            )
        elif f.is_remote:
            out.append(f"{ts: 9.6f} {channel}  {arb:<15} Rx   r {f.length:x} ")
        else:
            out.append(f"{ts: 9.6f} {channel}  {arb:<15} Rx   d {f.length:x} {data}")
    out.append("End TriggerBlock")
    return ("\n".join(out) + "\n").encode("ascii")

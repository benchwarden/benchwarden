"""Trace loading (ASC, BLF, CSV) and ASC writing. Inputs are `str`/`bytes`/file-like objects,
never paths: the caller does the I/O.

Readers are streaming: `read_*` returns a `FrameStream`, an iterable that can be consumed once
and reads at most `max_frames` frames; after the iteration `truncated` says whether more were
left. Error frames are part of the stream (`Frame.is_error`). Every frame is validated
(finite timestamp within `MAX_ABS_TS`, id within 0..0x7FF or 0..0x1FFFFFFF, data length within
8 or 64 bytes); every problem raises `TraceFormatError`.

`progress(frames_so_far)` is called every `Limits.progress_every` frames and once at the end;
returning False cancels with `AnalysisCancelled` (a browser worker reports progress with it and
stops when the user cancels).

CSV format (BenchWarden's own, one frame per line, a header line first):

    timestamp,id,data_hex[,extended][,dlc][,error][,fd][,remote][,channel]
    0.000100,0x100,01 02 03,0,3,0

`timestamp` in seconds; `id` hex (`0x` optional); `data_hex` hex bytes, spaces optional;
`extended`/`error`/`fd`/`remote` 0/1 or true/false; `dlc` (the data length in bytes) defaults
to the data length; `channel` is free text (empty: none).
"""

from __future__ import annotations

import csv
import io
import math
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from typing import Any, BinaryIO, Literal, TextIO

from benchwarden.analysis.asc import FD_LENGTHS, MAX_EXT_ID, MAX_STD_ID, asc_frames, to_asc
from benchwarden.analysis.blf import blf_frames
from benchwarden.analysis.errors import AnalysisCancelled, TraceFormatError
from benchwarden.analysis.limits import DEFAULT_LIMITS, Limits, Progress
from benchwarden.analysis.model import MAX_ABS_TS, Frame

__all__ = [
    "MAX_FRAMES",
    "FrameStream",
    "TraceFormat",
    "frame_from_dict",
    "read_asc",
    "read_blf",
    "read_csv",
    "read_trace",
    "to_asc",
]

MAX_FRAMES = DEFAULT_LIMITS.max_frames  # frames read per trace; the rest is `truncated`
TraceFormat = Literal["asc", "blf", "csv"]
# bytearray and memoryview too: Pyodide hands a JavaScript Uint8Array over as a memoryview.
TextSource = str | bytes | bytearray | memoryview | TextIO
BinarySource = bytes | bytearray | memoryview | BinaryIO
_CSV_ID = re.compile(r"\s*(?:0[xX])?([0-9A-Fa-f]{1,8})\s*")
_CSV_MAX_COLUMNS = 64


class FrameStream:
    """A single-pass, bounded iterable of frames (at most `max_frames`). `truncated` and
    `frames_read` are valid after iterating."""

    def __init__(
        self,
        frames: Callable[[], Iterator[Frame]],
        max_frames: int | None,
        *,
        progress: Progress | None = None,
        progress_every: int = DEFAULT_LIMITS.progress_every,
    ) -> None:
        self._frames = frames
        # Read the module constant at call time: callers (and tests) may lower MAX_FRAMES.
        self._max = MAX_FRAMES if max_frames is None else max_frames
        self._progress = progress
        self._every = max(1, progress_every)
        self._used = False
        self.truncated = False
        self.frames_read = 0

    def __iter__(self) -> Iterator[Frame]:
        if self._used:
            raise TraceFormatError(
                "This frame stream was already read.", hint="Read the trace again."
            )
        self._used = True
        limit = self._max
        progress = self._progress
        every = self._every
        countdown = every
        n = 0
        source = self._frames()
        try:
            for frame in source:
                if n >= limit:
                    self.truncated = True
                    break
                n += 1
                yield frame
                if progress is not None:
                    countdown -= 1
                    if countdown == 0:
                        countdown = every
                        self._report(progress, n)
        finally:
            self.frames_read = n
            close = getattr(source, "close", None)
            if close is not None:
                close()
        if progress is not None:
            self._report(progress, n)

    @staticmethod
    def _report(progress: Progress, n: int) -> None:
        if progress(n) is False:
            raise AnalysisCancelled(
                f"The analysis was cancelled after {n} frames.", hint="Start it again."
            )


def _bytes(source: TextSource | BinarySource, limits: Limits, what: str) -> bytes:
    """The whole input as bytes, refusing more than `max_input_bytes` (read at most one byte
    more than the limit from a file-like object)."""
    cap = limits.max_input_bytes
    data: str | bytes
    if isinstance(source, str):
        if len(source) > cap:  # each character is at least one byte
            raise _too_large(what, cap)
        data = source
    elif isinstance(source, bytes | bytearray | memoryview):
        data = bytes(source)
    else:
        data = source.read(cap + 1)
    raw = data.encode("utf-8", errors="replace") if isinstance(data, str) else bytes(data)
    if len(raw) > cap:
        raise _too_large(what, cap)
    return raw


def _too_large(what: str, cap: int) -> TraceFormatError:
    return TraceFormatError(
        f"The {what} trace is larger than the {cap} byte limit.",
        hint="Cut the trace into parts, or raise Limits.max_input_bytes.",
    )


def read_asc(
    source: TextSource,
    *,
    max_frames: int | None = None,
    limits: Limits | None = None,
    progress: Progress | None = None,
) -> FrameStream:
    """Frames of a Vector ASC trace (timestamps as in the file, i.e. relative to the trace
    start). Reads `source` now (a file-like object is read to the end); parses while iterated."""
    lim = limits or DEFAULT_LIMITS
    data = _bytes(source, lim, "ASC")
    return FrameStream(
        lambda: asc_frames(data, max_line_bytes=lim.max_line_bytes),
        _max(max_frames, limits),
        progress=progress,
        progress_every=lim.progress_every,
    )


def read_blf(
    source: BinarySource,
    *,
    max_frames: int | None = None,
    limits: Limits | None = None,
    progress: Progress | None = None,
) -> FrameStream:
    """Frames of a Vector BLF trace (timestamps relative to the file's start time). Reads
    `source` now; parses while iterated."""
    lim = limits or DEFAULT_LIMITS
    data = _bytes(source, lim, "BLF")
    return FrameStream(
        lambda: blf_frames(data, lim),
        _max(max_frames, limits),
        progress=progress,
        progress_every=lim.progress_every,
    )


def _max(max_frames: int | None, limits: Limits | None) -> int | None:
    if max_frames is not None:
        return max_frames
    return None if limits is None else limits.max_frames


def _flag(value: str, line: int, column: str) -> bool:
    text = value.strip().lower()
    if text in ("", "0", "false"):
        return False
    if text in ("1", "true"):
        return True
    raise TraceFormatError(
        f"CSV line {line}: {column} must be 0/1 or true/false, not {value[:20]!r}.",
        hint="Write 0 or 1.",
    )


def check_frame(frame: Frame, where: str) -> Frame:
    """`frame` if it is valid, else TraceFormatError naming `where` (e.g. "CSV line 3")."""
    if not math.isfinite(frame.ts) or abs(frame.ts) > MAX_ABS_TS:
        raise TraceFormatError(
            f"{where}: the timestamp {frame.ts!r} is not a finite number of seconds within "
            f"±{MAX_ABS_TS:g}.",
            hint="Write the timestamp in seconds, e.g. 0.0125.",
        )
    if frame.is_error:
        return frame
    top = MAX_EXT_ID if frame.extended else MAX_STD_ID
    if not 0 <= frame.can_id <= top:
        kind = "extended" if frame.extended else "standard"
        raise TraceFormatError(
            f"{where}: the id 0x{frame.can_id:X} is out of range for a {kind} id (0 to 0x{top:X}).",
            hint="Mark 29-bit ids as extended.",
        )
    length = len(frame.data)
    if frame.fd:
        if length not in FD_LENGTHS or frame.length not in FD_LENGTHS:
            raise TraceFormatError(
                f"{where}: {length} data bytes is not a CAN FD length.",
                hint="CAN FD frames carry 0-8, 12, 16, 20, 24, 32, 48 or 64 bytes.",
            )
    elif length > 8 or frame.length > 8:
        raise TraceFormatError(
            f"{where}: a classic CAN frame carries at most 8 data bytes, not "
            f"{max(length, frame.length)}.",
            hint="Mark CAN FD frames as fd.",
        )
    if frame.is_remote:
        if length:
            raise TraceFormatError(
                f"{where}: a remote frame carries no data.", hint="Leave data_hex empty."
            )
    elif frame.dlc >= 0 and frame.dlc != length:
        raise TraceFormatError(
            f"{where}: the DLC {frame.dlc} does not match the {length} data bytes.",
            hint="Leave dlc empty to use the data length.",
        )
    return frame


def _csv_frames(data: bytes, limits: Limits) -> Iterator[Frame]:
    text = io.TextIOWrapper(io.BytesIO(data), encoding="utf-8", errors="replace", newline="")
    return _csv_rows(text)


def csv_frames_stream(
    stream: BinaryIO, *, max_line_bytes: int = DEFAULT_LIMITS.max_line_bytes
) -> Iterator[Frame]:
    """Frames of a BenchWarden CSV trace read row by row from a binary file object (one line of
    at most `max_line_bytes` characters held at a time). Reads only `stream`; the caller opens
    and closes it."""
    text = io.TextIOWrapper(stream, encoding="utf-8", errors="replace", newline="")
    try:
        yield from _csv_rows(_limited_lines(text, max_line_bytes))
    finally:
        text.detach()  # leave the caller's file open; the caller closes it


def _limited_lines(text: io.TextIOWrapper, limit: int) -> Iterator[str]:
    n = 0
    while line := text.readline(limit + 1):
        n += 1
        if len(line) > limit:
            raise TraceFormatError(
                f"CSV line {n} is longer than {limit} characters.",
                hint="Write one frame per line.",
            )
        yield line


def _csv_rows(text: Iterable[str]) -> Iterator[Frame]:
    rows = csv.reader(text)
    line = 1
    try:
        header = [h.strip().lower() for h in next(rows, [])][:_CSV_MAX_COLUMNS]
        missing = [c for c in ("timestamp", "id", "data_hex") if c not in header]
        if missing:
            raise TraceFormatError(
                f"The CSV header lacks {', '.join(missing)}.",
                hint="Start with the header: timestamp,id,data_hex,extended,dlc,error",
            )
        col = {name: i for i, name in enumerate(header)}
        for row in rows:
            line = rows.line_num
            if len(row) > _CSV_MAX_COLUMNS:
                raise TraceFormatError(
                    f"CSV line {line} has more than {_CSV_MAX_COLUMNS} columns.",
                    hint="Write one frame per line.",
                )
            if not row or not "".join(row).strip():
                continue
            yield _csv_row(row, col, line)
    except csv.Error as exc:
        raise TraceFormatError(
            f"CSV line {rows.line_num} can't be read ({exc}).",
            hint="Check the quoting; a field holds at most 128 KiB.",
        ) from None


def _csv_row(row: list[str], col: dict[str, int], line: int) -> Frame:
    cells = {name: row[i] if i < len(row) else "" for name, i in col.items()}
    where = f"CSV line {line}"
    m = _CSV_ID.fullmatch(cells["id"])
    if m is None:
        raise TraceFormatError(
            f"{where}: the id {cells['id'][:20]!r} is not 1 to 8 hex digits.",
            hint="Write the id in hex, e.g. 0x18FF0001.",
        )
    try:
        data = bytes.fromhex(cells["data_hex"].replace(" ", ""))
        ts = float(cells["timestamp"])
        dlc_text = cells.get("dlc", "").strip()
        dlc = int(dlc_text) if dlc_text else -1
    except ValueError as exc:
        raise TraceFormatError(
            f"{where} can't be read ({str(exc)[:80]}).",
            hint="Write timestamp in seconds, id in hex and data as hex bytes.",
        ) from None
    channel = cells.get("channel", "").strip() or None
    if _flag(cells.get("error", ""), line, "error"):  # an error frame has no id or data
        return check_frame(
            Frame(ts, 0, b"", False, False, True, 0, channel[:64] if channel else None), where
        )
    frame = Frame(
        ts=ts,
        can_id=int(m.group(1), 16),
        data=data,
        extended=_flag(cells.get("extended", ""), line, "extended"),
        fd=_flag(cells.get("fd", ""), line, "fd"),
        is_error=_flag(cells.get("error", ""), line, "error"),
        dlc=dlc,
        channel=channel[:64] if channel else None,
        is_remote=_flag(cells.get("remote", ""), line, "remote"),
        direction=_direction(cells.get("direction", ""), where),
    )
    return check_frame(frame, where)


def _direction(value: str, where: str) -> str | None:
    text = value.strip().lower()
    if not text:
        return None
    if text not in ("rx", "tx"):
        raise TraceFormatError(
            f"{where}: the direction {value[:10]!r} is not rx or tx.",
            hint="Write rx, tx or nothing.",
        )
    return text


def read_csv(
    source: TextSource,
    *,
    max_frames: int | None = None,
    limits: Limits | None = None,
    progress: Progress | None = None,
) -> FrameStream:
    """Frames of a BenchWarden CSV trace (see the module docstring). Reads `source` now."""
    lim = limits or DEFAULT_LIMITS
    data = _bytes(source, lim, "CSV")
    return FrameStream(
        lambda: _csv_frames(data, lim),
        _max(max_frames, limits),
        progress=progress,
        progress_every=lim.progress_every,
    )


def read_trace(
    source: TextSource | BinarySource,
    fmt: TraceFormat,
    *,
    max_frames: int | None = None,
    limits: Limits | None = None,
    progress: Progress | None = None,
) -> FrameStream:
    """Frames of a trace in `fmt` ("asc", "blf" or "csv"). See `read_asc`, `read_blf`,
    `read_csv`."""
    if fmt == "blf":
        if isinstance(source, str):
            raise TraceFormatError("A BLF trace is binary.", hint="Pass bytes or a binary file.")
        return read_blf(source, max_frames=max_frames, limits=limits, progress=progress)  # type: ignore[arg-type]  # bytes|IO
    if fmt == "asc":
        return read_asc(source, max_frames=max_frames, limits=limits, progress=progress)  # type: ignore[arg-type]  # str|bytes|IO
    if fmt == "csv":
        return read_csv(source, max_frames=max_frames, limits=limits, progress=progress)  # type: ignore[arg-type]  # str|bytes|IO
    raise TraceFormatError(f"Unknown trace format {fmt!r}.", hint="Use asc, blf or csv.")


def frame_from_dict(frame: Mapping[str, Any]) -> Frame:
    """A frame as `can_read` returns it (`ts`, `id`, `extended`, `fd`, `data_hex`). Raises
    TraceFormatError for a frame that is not valid."""
    try:
        data = bytes.fromhex(str(frame.get("data_hex", "")).replace(" ", ""))
        out = Frame(
            ts=float(frame["ts"]),
            can_id=int(frame["id"]),
            data=data,
            extended=bool(frame.get("extended", False)),
            fd=bool(frame.get("fd", False)),
            is_error=bool(frame.get("error", False)),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise TraceFormatError(
            f"The frame can't be read ({str(exc)[:80]}).",
            hint="Give ts, id and data_hex.",
        ) from None
    return check_frame(out, "The frame")

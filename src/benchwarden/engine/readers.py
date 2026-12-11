"""Trace readers of the engine: one streaming iterator of `Frame`s per file (ENGINE_SPEC §3, §5).

ASC, BLF and CSV are parsed by the bounded readers of `benchwarden.analysis` (ADR-0024),
through their streaming entry points: the file is read line by line, object by object or row by
row, never whole. MF4 goes through `engine.mf4` (optional). The format comes from the suffix.
"""

from __future__ import annotations

import hashlib
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import BinaryIO, Literal

from benchwarden.analysis.asc import asc_frames_stream
from benchwarden.analysis.blf import blf_frames_stream
from benchwarden.analysis.errors import TraceFormatError
from benchwarden.analysis.limits import DEFAULT_LIMITS, MIB, Limits
from benchwarden.analysis.load import csv_frames_stream
from benchwarden.engine.mf4 import mf4_frames
from benchwarden.engine.model import Frame, from_analysis

TraceFormat = Literal["asc", "blf", "csv", "mf4"]
SUFFIXES: dict[str, TraceFormat] = {
    ".asc": "asc",
    ".blf": "blf",
    ".csv": "csv",
    ".mf4": "mf4",
    ".mdf": "mf4",
}
_CHUNK = 1 * MIB


def detect_format(path: Path) -> TraceFormat:
    """The format of a trace file by its suffix. Raises TraceFormatError for another suffix."""
    fmt = SUFFIXES.get(path.suffix.lower())
    if fmt is None:
        raise TraceFormatError(
            f"{path.name}: the format of a '{path.suffix or 'no suffix'}' file is unknown.",
            hint="Use a .blf, .asc, .mf4 or .csv trace.",
        )
    return fmt


def limits_for(size: int) -> Limits:
    """Reader limits for a local file of `size` bytes: each BLF container stays bounded
    (16 MiB inflated), all of them together at most 64 times the file plus 512 MiB."""
    return replace(
        DEFAULT_LIMITS,
        max_blf_inflated_bytes=max(DEFAULT_LIMITS.max_blf_inflated_bytes, 64 * size + 512 * MIB),
    )


def read_frames(
    stream: BinaryIO, fmt: TraceFormat, *, limits: Limits = DEFAULT_LIMITS
) -> Generator[Frame, None, None]:
    """Frames of an ASC, BLF or CSV trace from a binary file object, in file order. Raises
    TraceFormatError. MF4 needs a path (`open_frames`)."""
    if fmt == "asc":
        source = asc_frames_stream(stream, max_line_bytes=limits.max_line_bytes)
    elif fmt == "blf":
        source = blf_frames_stream(stream, limits)
    elif fmt == "csv":
        source = csv_frames_stream(stream, max_line_bytes=limits.max_line_bytes)
    else:
        raise TraceFormatError(
            "An MF4 trace is read from its file path.", hint="Use open_frames()."
        )
    for frame in source:
        yield from_analysis(frame)


def _open(path: Path) -> BinaryIO:
    try:
        return path.open("rb")
    except OSError as exc:
        raise TraceFormatError(
            f"The trace {path.name} can't be opened ({exc.strerror or exc}).",
            hint="Check the path and the file permissions.",
        ) from None


@contextmanager
def open_frames(
    path: Path, fmt: TraceFormat | None = None
) -> Iterator[Generator[Frame, None, None]]:
    """A context whose value iterates the trace's frames once; the file is closed on exit."""
    kind = fmt or detect_format(path)
    if kind == "mf4":
        frames = mf4_frames(path)
        try:
            yield frames
        finally:
            frames.close()
        return
    with _open(path) as fh:
        size = path.stat().st_size
        frames = read_frames(fh, kind, limits=limits_for(size))
        try:
            yield frames
        finally:
            frames.close()


def file_digest(path: Path) -> tuple[str, int]:
    """(sha256 hex, size in bytes) of a file, read in 1 MiB pieces."""
    digest = hashlib.sha256()
    size = 0
    with _open(path) as fh:
        while piece := fh.read(_CHUNK):
            digest.update(piece)
            size += len(piece)
    return digest.hexdigest(), size

"""CAN trace helpers for the service layer: the file I/O around `benchwarden.analysis`
(ADR-0020). The analysis itself (loading, summaries, triage, DBC decoding) is pure and lives
in that package; this module reads files and maps errors."""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from benchwarden.analysis import (
    AnalysisError,
    Dbc,
    DbcError,
    decode_frames,
    frame_from_dict,
    load_dbc,
    read_trace,
    summarize_trace,
    to_asc,
    triage_trace,
)
from benchwarden.analysis.load import TraceFormat

__all__ = ["DbcDecoder", "asc_capture", "summarize", "trace_format", "triage"]

log = logging.getLogger(__name__)
_FORMATS: dict[str, TraceFormat] = {".asc": "asc", ".blf": "blf", ".csv": "csv"}


def trace_format(path: Path) -> TraceFormat:
    """The trace format from the file suffix. Raises ValueError for other files."""
    fmt = _FORMATS.get(path.suffix.lower())
    if fmt is None:
        raise ValueError(f"{path.name} is not a CAN trace (.asc, .blf or .csv).")
    return fmt


def summarize(path: Path, dbc: Dbc | None = None) -> dict[str, Any]:
    """`can_trace_summary` / RPT-4 for a trace file. Raises ValueError (not a trace, unreadable)
    or OSError."""
    fmt = trace_format(path)
    return summarize_trace(read_trace(path.read_bytes(), fmt), dbc).to_dict()


def triage(path: Path, dbc: Dbc | None = None, bitrate: int | None = None) -> dict[str, Any]:
    """Triage findings for a trace file. Raises ValueError or OSError."""
    fmt = trace_format(path)
    return triage_trace(read_trace(path.read_bytes(), fmt), dbc, bitrate=bitrate).to_dict()


def asc_capture(frames: Iterable[Mapping[str, Any]]) -> bytes:
    """An ASC file of frames as returned by `can_read` (`ts`, `id`, `extended`, `data_hex`)."""
    return to_asc(frame_from_dict(f) for f in frames)


class DbcDecoder:
    """Optional DBC decoding of CAN frames (DRV-13): `decoded` for frames the DBC knows.

    Needs `dbc:` on the CAN device in bench.yaml (relative to the bench directory); the parser
    is `benchwarden.analysis`'s own (standard library only). Without a DBC, frames are returned
    undecoded. Decoding errors are ignored per frame (the raw data is always there).
    """

    def __init__(self, bench_dir: Path, dbc_paths: Mapping[str, str | None]) -> None:
        self._bench_dir = bench_dir
        self._paths = {bus: p for bus, p in dbc_paths.items() if p}
        self._dbs: dict[str, Dbc | None] = {}

    def dbc(self, bus: str) -> Dbc | None:
        """The bus's loaded DBC, or None (no DBC, or unreadable: logged)."""
        if bus in self._dbs:
            return self._dbs[bus]
        db = None
        path = self._paths.get(bus)
        if path is not None:
            try:
                db = load_dbc((self._bench_dir / path).read_text(encoding="utf-8"))
            except DbcError as exc:
                log.warning("the DBC file %s is not used: %s", path, exc.message)
            except (OSError, AnalysisError):
                log.exception("the DBC file %s could not be loaded", path)
        self._dbs[bus] = db
        return db

    def decode(self, bus: str, frames: list[dict[str, Any]]) -> list[dict[str, Any]]:
        db = self.dbc(bus)
        return frames if db is None else decode_frames(frames, db)

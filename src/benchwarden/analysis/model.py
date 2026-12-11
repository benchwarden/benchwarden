"""Value objects of the analysis package (immutable, `to_dict()` for JSON).

Floats are rounded in `to_dict()` (timestamps and seconds to 6 decimals, milliseconds and
rates to 3, percentages to 2) so results are identical on every platform. Every number is
finite: inputs are validated (finite timestamps within `MAX_ABS_TS`) and divisions are guarded,
so the JSON never contains `NaN` or `Infinity` (which JavaScript's `JSON.parse` rejects).

The top-level outputs carry `schema_version` (`SCHEMA_VERSION`); their JSON Schemas are
`schemas/analysis/summary.schema.json` and `schemas/analysis/triage.schema.json`, documented in
docs/reference/analysis.md. The version changes when a field is removed or changes meaning.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, NamedTuple

SCHEMA_VERSION = 1
MAX_ABS_TS = 1e10  # seconds (~317 years): bounds every span, so rates and loads stay finite
MIN_SPAN_S = 1e-9  # spans below 1 ns give no rate (timestamps are rounded to 1 µs anyway)

FindingKind = Literal[
    "error_frames",
    "late",
    "missing",
    "absent",
    "dlc_mismatch",
    "unknown_id",
    "counter_break",
    "checksum_stuck",
]
KIND_ORDER: tuple[FindingKind, ...] = (
    "error_frames",
    "missing",
    "late",
    "absent",
    "dlc_mismatch",
    "unknown_id",
    "counter_break",
    "checksum_stuck",
)


def r6(value: float) -> float:
    return round(value, 6)


def r3(value: float) -> float:
    return round(value, 3)


def r2(value: float) -> float:
    return round(value, 2)


class Frame(NamedTuple):
    """One CAN frame. `ts` in seconds (relative to the trace start for ASC/BLF files).

    `dlc` is the data length in bytes (-1: `len(data)`); for a remote frame it is the requested
    length and `data` is empty. `channel` is the trace's own channel name (Vector channels are
    1-based: "1" is CAN 1), None when the format has none. A NamedTuple, not a dataclass: a
    reader creates up to a million of these, and tuple construction is ~3x cheaper.
    """

    ts: float
    can_id: int
    data: bytes = b""
    extended: bool = False
    fd: bool = False
    is_error: bool = False
    dlc: int = -1
    channel: str | None = None
    is_remote: bool = False
    direction: str | None = None  # "rx" or "tx" when the format records it (not in to_dict)

    @property
    def length(self) -> int:
        """The data length in bytes."""
        return self.dlc if self.dlc >= 0 else len(self.data)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ts": r6(self.ts),
            "id": self.can_id,
            "extended": self.extended,
            "fd": self.fd,
            "error": self.is_error,
            "remote": self.is_remote,
            "dlc": self.length,
            "data_hex": self.data.hex(" ").upper(),
            "channel": self.channel,
        }


@dataclass(frozen=True, slots=True)
class IdStats:
    """Statistics of one (channel, id, id type)."""

    can_id: int
    extended: bool
    channel: str | None
    count: int
    rate_hz: float | None
    min_gap_ms: float | None
    max_gap_ms: float | None
    first_ts: float
    last_ts: float
    name: str | None = None  # the DBC message name, when a DBC was given and knows the id

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.can_id,
            "extended": self.extended,
            "channel": self.channel,
            "count": self.count,
            "rate_hz": None if self.rate_hz is None else r3(self.rate_hz),
            "min_gap_ms": None if self.min_gap_ms is None else r3(self.min_gap_ms),
            "max_gap_ms": None if self.max_gap_ms is None else r3(self.max_gap_ms),
            "first_ts": r6(self.first_ts),
            "last_ts": r6(self.last_ts),
            "name": self.name,
        }


@dataclass(frozen=True, slots=True)
class Gap:
    """A gap in which frames went missing (the same rule as triage `missing`)."""

    can_id: int
    extended: bool
    channel: str | None
    at: float
    gap_ms: float
    cycle_ms: float
    missing_frames: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.can_id,
            "extended": self.extended,
            "channel": self.channel,
            "at": r6(self.at),
            "gap_ms": r3(self.gap_ms),
            "cycle_ms": r3(self.cycle_ms),
            "missing_frames": self.missing_frames,
        }


@dataclass(frozen=True, slots=True)
class TraceSummary:
    """RPT-4 / `can_trace_summary` (MCP_INTERFACE §2.6)."""

    duration_s: float
    frames: int
    per_id: tuple[IdStats, ...]
    error_frames: int
    gaps: tuple[Gap, ...]
    truncated: bool
    omitted_ids: int = 0  # keys beyond `max_ids`, not in `per_id`
    omitted_id_frames: int = 0  # their frames (counted in `frames`)
    omitted_gaps: int = 0  # gaps beyond `max_gaps`

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "duration_s": r6(self.duration_s),
            "frames": self.frames,
            "per_id": [s.to_dict() for s in self.per_id],
            "error_frames": self.error_frames,
            "gaps": [g.to_dict() for g in self.gaps],
            "truncated": self.truncated,
            "omitted": {
                "ids": self.omitted_ids,
                "id_frames": self.omitted_id_frames,
                "gaps": self.omitted_gaps,
            },
        }


@dataclass(frozen=True, slots=True)
class Finding:
    """One triage finding. `timestamps`/`frame_indices` are the first occurrences it refers to
    (at most `Limits.max_refs`); `count` is the number of occurrences. `heuristic` findings
    rest on a guess (signal names), not on the DBC's definitions. `can_id`, `extended` and
    `channel` are None when the finding is not about one id (or one channel)."""

    kind: FindingKind
    message: str
    count: int
    can_id: int | None = None
    extended: bool | None = None
    channel: str | None = None
    signal: str | None = None
    timestamps: tuple[float, ...] = ()
    frame_indices: tuple[int, ...] = ()
    heuristic: bool = False
    details: Mapping[str, Any] = field(default_factory=dict, hash=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "message": self.message,
            "count": self.count,
            "id": self.can_id,
            "extended": self.extended,
            "channel": self.channel,
            "signal": self.signal,
            "timestamps": [r6(t) for t in self.timestamps],
            "frame_indices": list(self.frame_indices),
            "heuristic": self.heuristic,
            "details": {k: _plain(v) for k, v in sorted(self.details.items())},
        }

    def sort_key(self) -> tuple[int, int, bool, str, str]:
        return (
            KIND_ORDER.index(self.kind),
            -1 if self.can_id is None else self.can_id,
            bool(self.extended),
            self.channel or "",
            self.signal or "",
        )


@dataclass(frozen=True, slots=True)
class BusLoad:
    """Bus load estimate of one channel: bit counts with no stuffing (`min_pct`) and worst-case
    stuffing (`max_pct`); `estimate_pct` is their mean; `peak_pct` is the busiest whole second
    (at least the mean)."""

    channel: str | None
    bitrate: int
    frames: int
    min_pct: float
    max_pct: float
    estimate_pct: float
    peak_pct: float
    fd_frames: int  # CAN FD frames, counted at the nominal bitrate (an overestimate)

    def to_dict(self) -> dict[str, Any]:
        return {
            "channel": self.channel,
            "bitrate": self.bitrate,
            "frames": self.frames,
            "min_pct": r2(self.min_pct),
            "max_pct": r2(self.max_pct),
            "estimate_pct": r2(self.estimate_pct),
            "peak_pct": r2(self.peak_pct),
            "fd_frames": self.fd_frames,
        }


@dataclass(frozen=True, slots=True)
class TriageFindings:
    """`triage_trace` result: findings ordered by kind, id, id type, channel, signal."""

    frames: int
    duration_s: float
    findings: tuple[Finding, ...]
    bus_load: tuple[BusLoad, ...]
    notes: tuple[str, ...]
    truncated: bool
    dbc_used: bool
    omitted_ids: int = 0
    omitted_id_frames: int = 0
    omitted_findings: Mapping[str, int] = field(default_factory=dict, hash=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "frames": self.frames,
            "duration_s": r6(self.duration_s),
            "findings": [f.to_dict() for f in self.findings],
            "bus_load": [b.to_dict() for b in self.bus_load],
            "notes": list(self.notes),
            "truncated": self.truncated,
            "dbc_used": self.dbc_used,
            "omitted": {
                "ids": self.omitted_ids,
                "id_frames": self.omitted_id_frames,
                "findings": dict(sorted(self.omitted_findings.items())),
            },
        }


def _plain(value: Any) -> Any:
    if isinstance(value, float):
        return r3(value)
    return value

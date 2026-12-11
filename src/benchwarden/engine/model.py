"""Value objects of the engine (ENGINE_SPEC §2).

Times are integer nanoseconds on the trace's own axis, so the JSON is exact on every platform.
Everything here is immutable; `to_dict()` gives the canonical JSON shape.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, NamedTuple

from benchwarden.analysis.model import Frame as AnalysisFrame

Severity = Literal["error", "warning", "info"]
SEVERITY_ORDER: dict[str, int] = {"error": 0, "warning": 1, "info": 2}
NS = 1_000_000_000
Key = tuple[str | None, int, bool]  # (channel, CAN id, extended)
Json = Any  # a JSON value: numbers, strings, booleans, None, lists and objects of those


class Frame(NamedTuple):
    """One CAN frame. A NamedTuple: readers create millions of these."""

    timestamp_ns: int
    channel: str | None
    arbitration_id: int
    is_extended: bool = False
    is_fd: bool = False
    dlc: int = 0  # the data length in bytes (a remote frame: the requested length)
    data: bytes = b""
    is_error_frame: bool = False
    direction: str | None = None  # "rx", "tx" or None
    is_remote: bool = False

    @property
    def key(self) -> Key:
        return (self.channel, self.arbitration_id, self.is_extended)


def ns_of(seconds: float) -> int:
    """Seconds (a reader's float) as integer nanoseconds."""
    return round(seconds * NS)


def from_analysis(f: AnalysisFrame) -> Frame:
    """An engine frame from a frame of the analysis readers."""
    return Frame(
        ns_of(f.ts),
        f.channel,
        f.can_id,
        f.extended,
        f.fd,
        f.length,
        f.data,
        f.is_error,
        f.direction,
        f.is_remote,
    )


def to_analysis(f: Frame) -> AnalysisFrame:
    """The analysis readers' frame of an engine frame (for the shared DBC decoder)."""
    return AnalysisFrame(
        f.timestamp_ns / NS,
        f.arbitration_id,
        f.data,
        f.is_extended,
        f.is_fd,
        f.is_error_frame,
        f.dlc,
        f.channel,
        f.is_remote,
        f.direction,
    )


def id_text(can_id: int, extended: bool) -> str:
    """`0x123` or `0x18FF0001x` (the trailing x marks an extended id, as in ASC)."""
    return f"0x{can_id:X}" + ("x" if extended else "")


def key_text(key: Key) -> str:
    """`<channel>:<id>`, e.g. `1:0x123`; `-:0x123` without a channel."""
    channel, can_id, extended = key
    return f"{channel if channel is not None else '-'}:{id_text(can_id, extended)}"


@dataclass(frozen=True, slots=True)
class DecodedSignal:
    message: str
    signal: str
    timestamp_ns: int
    value: float | int
    raw: int | float
    unit: str = ""
    label: str | None = None

    def to_dict(self) -> dict[str, Json]:
        return {
            "message": self.message,
            "signal": self.signal,
            "t_ns": self.timestamp_ns,
            "value": self.value,
            "raw": self.raw,
            "unit": self.unit,
            "label": self.label,
        }


EventKind = Literal["error_frame", "gap", "first_frame", "last_frame", "state_change"]


@dataclass(frozen=True, slots=True)
class Event:
    kind: EventKind
    timestamp_ns: int
    channel: str | None
    subject: str
    details: Mapping[str, Json] = field(default_factory=dict)

    def order(self) -> tuple[int, str, str, str]:
        return (self.timestamp_ns, self.kind, self.channel or "", self.subject)

    def to_dict(self) -> dict[str, Json]:
        return {
            "kind": self.kind,
            "t_ns": self.timestamp_ns,
            "channel": self.channel,
            "subject": self.subject,
            "details": dict(self.details),
        }


@dataclass(frozen=True, slots=True)
class Subject:
    """What a finding is about. `id` None: a whole channel (error frames)."""

    channel: str | None = None
    id: int | None = None
    extended: bool = False
    message: str | None = None
    signal: str | None = None

    def text(self) -> str:
        """A stable, readable key: `1:0x123:EngineData.Speed`, `1:*` for a channel."""
        channel = self.channel if self.channel is not None else "-"
        if self.id is None:
            return f"{channel}:*"
        out = f"{channel}:{id_text(self.id, self.extended)}"
        if self.signal is not None:
            out += f":{self.message or ''}.{self.signal}"
        return out

    def name(self) -> str:
        """For people: `EngineData.Speed`, `EngineData (0x123)`, `0x123` or `CAN 1`."""
        if self.id is None:
            return f"CAN {self.channel}" if self.channel is not None else "the bus"
        if self.signal is not None:
            return f"{self.message}.{self.signal}" if self.message else self.signal
        ident = id_text(self.id, self.extended)
        return f"{self.message} ({ident})" if self.message else ident

    def to_dict(self) -> dict[str, Json]:
        return {
            "channel": self.channel,
            "id": self.id,
            "extended": self.extended,
            "message": self.message,
            "signal": self.signal,
        }


@dataclass(frozen=True, slots=True)
class Finding:
    """One result of a check or of the diff. `id` is derived from rule, subject and time."""

    rule: str
    severity: Severity
    message: str
    subject: Subject
    t_start_ns: int | None
    t_end_ns: int | None = None
    evidence: Mapping[str, Json] = field(default_factory=dict)

    @property
    def id(self) -> str:
        at = "-" if self.t_start_ns is None else str(self.t_start_ns)
        return f"{self.rule}@{self.subject.text()}@{at}"

    def order(self) -> tuple[int, int, str, str]:
        # Untimed findings sort last; then rule and subject keep the order stable.
        t = self.t_start_ns if self.t_start_ns is not None else 2**63
        return (t, 0, self.rule, self.subject.text())

    def to_dict(self) -> dict[str, Json]:
        return {
            "id": self.id,
            "rule": self.rule,
            "severity": self.severity,
            "message": self.message,
            "subject": self.subject.to_dict(),
            "t_start_ns": self.t_start_ns,
            "t_end_ns": self.t_end_ns,
            "evidence": dict(self.evidence),
        }


@dataclass(frozen=True, slots=True)
class TraceMeta:
    file: str
    format: str
    sha256: str
    bytes: int
    frames: int
    error_frames: int
    first_ts_ns: int | None
    last_ts_ns: int | None
    channels: tuple[str, ...]
    frames_per_id: Mapping[str, int]
    unknown_ids: Mapping[str, int]
    truncated: bool

    def to_dict(self, *, full: bool = True) -> dict[str, Json]:
        out: dict[str, Json] = {
            "file": self.file,
            "format": self.format,
            "sha256": self.sha256,
            "bytes": self.bytes,
            "frames": self.frames,
            "error_frames": self.error_frames,
            "first_ts_ns": self.first_ts_ns,
            "last_ts_ns": self.last_ts_ns,
            "channels": list(self.channels),
            "ids": len(self.frames_per_id),
            "unknown_ids": len(self.unknown_ids),
            "truncated": self.truncated,
        }
        if full:
            out["frames_per_id"] = dict(self.frames_per_id)
            out["unknown_id_counts"] = dict(self.unknown_ids)
        return out

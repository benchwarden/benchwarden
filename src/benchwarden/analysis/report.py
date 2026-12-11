"""The failure report of `analyze_failure` (`FailureReport` and its parts) and the formatting
of numbers, times and units in its sentences (docs/tools/TRACE_TRIAGE.md §4).

Times inside these objects are on the failing trace's output axis; `to_dict()` rounds them
(seconds to 6 decimals, milliseconds to 3, percentages to 2) and never yields NaN or Infinity.
"""

from __future__ import annotations

import itertools
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, BinaryIO, Literal, TextIO

from benchwarden.analysis.dbc import SignalInfo
from benchwarden.analysis.model import (
    SCHEMA_VERSION,
    TraceSummary,
    TriageFindings,
    r2,
    r3,
    r6,
)
from benchwarden.analysis.signals import (
    words,
)
from benchwarden.analysis.testlog import (
    TestStep,
)

Severity = Literal["info", "warn", "fail"]
CauseKind = Literal[
    "ecu_reset",
    "node_silent",
    "supply_dip",
    "signal_out_of_range",
    "signal_stuck",
    "message_missing",
    "error_burst",
    "differs_from_reference",
]
FailureSource = Literal["test_log", "user", "inferred", "none"]
Confidence = Literal["high", "medium", "low"]
Source = str | bytes | bytearray | memoryview | TextIO | BinaryIO
INVALID_WORDS = frozenset(
    ("invalid", "sna", "error", "err", "fault", "faulty", "init", "undefined", "unavailable")
)
INVALID_PAIRS = frozenset((("not", "available"), ("not", "valid"), ("n", "a"), ("no", "signal")))


# ------------------------------------------------------------------ formatting
def secs(t: float) -> str:
    """A time in seconds for people: 3 decimals, one trailing zero dropped (12.60 s, 12.29 s,
    2.005 s)."""
    text = f"{t:.3f}"
    return (text[:-1] if text.endswith("0") else text) + " s"


def duration(dt: float) -> str:
    """A duration for people: ms below 1 s, else seconds."""
    dt = abs(dt)
    if dt < 1.0:
        return f"{round(dt * 1000)} ms"
    return f"{dt:.2f} s" if dt < 10 else f"{dt:.1f} s"


def _decimals(step: float) -> int:
    step = abs(step)
    for d in range(7):
        scaled = step * 10**d
        if abs(scaled - round(scaled)) < 1e-9 * max(1.0, scaled):
            return d
    return 6


def number(value: float, step: float = 1.0) -> str:
    """`value` with the decimals of `step` (a signal's scale), trailing zeros dropped."""
    text = f"{value:.{_decimals(step)}f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in ("-0", "") else text


def value_range(lo: float, hi: float, signal: SignalInfo, factor: float = 1.0) -> str:
    """ "0 to 250 bar": the unit once."""
    return f"{number(lo, float(signal.scale) * factor)} to {with_unit(hi, signal, factor)}"


def with_unit(value: float, signal: SignalInfo, factor: float = 1.0) -> str:
    text = number(value, float(signal.scale) * factor)
    unit = "V" if factor != 1.0 else signal.unit.strip()
    return f"{text} {unit}" if unit else text


def plural_frames(n: int) -> str:
    return "1 frame" if n == 1 else f"{n} frames"


def hex_id(can_id: int) -> str:
    return f"0x{can_id:X}"


def join(items: Sequence[str]) -> str:
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]


def is_invalid_label(label: str) -> bool:
    """True for value labels that mean "no valid value" ("Invalid", "Signal not available",
    "SNA", "Error"), by whole words."""
    parts = words(label)
    return any(w in INVALID_WORDS for w in parts) or any(
        p in INVALID_PAIRS for p in itertools.pairwise(parts)
    )


# ------------------------------------------------------------------ report model
@dataclass(frozen=True, slots=True)
class MessageRef:
    """A message: id, id type, the trace's channel and the DBC name."""

    can_id: int
    extended: bool
    channel: str | None
    name: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.can_id,
            "extended": self.extended,
            "channel": self.channel,
            "name": self.name,
        }


@dataclass(frozen=True, slots=True)
class Failure:
    """When the test failed and where that time came from."""

    time_s: float | None
    source: FailureSource
    step: str | None
    message: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "time_s": None if self.time_s is None else r6(self.time_s),
            "source": self.source,
            "step": self.step,
            "message": self.message,
        }


@dataclass(frozen=True, slots=True)
class Verdict:
    headline: str
    cause_kind: CauseKind | None
    confidence: Confidence

    def to_dict(self) -> dict[str, Any]:
        return {
            "headline": self.headline,
            "cause_kind": self.cause_kind,
            "confidence": self.confidence,
        }


@dataclass(frozen=True, slots=True)
class Cause:
    """One ranked likely cause (see the module docstring for the kinds and the score)."""

    rank: int
    kind: CauseKind
    title: str
    detail: str
    at_s: float
    until_s: float | None
    relation_to_failure: str | None
    node: str | None
    message: MessageRef | None
    signal: str | None
    evidence: tuple[tuple[str, str], ...]
    score: float
    heuristic: bool
    timeline_refs: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "rank": self.rank,
            "kind": self.kind,
            "title": self.title,
            "detail": self.detail,
            "at_s": r6(self.at_s),
            "until_s": None if self.until_s is None else r6(self.until_s),
            "relation_to_failure": self.relation_to_failure,
            "node": self.node,
            "message": None if self.message is None else self.message.to_dict(),
            "signal": self.signal,
            "evidence": [{"label": a, "value": b} for a, b in self.evidence],
            "score": r3(self.score),
            "heuristic": self.heuristic,
            "timeline_refs": list(self.timeline_refs),
        }


@dataclass(frozen=True, slots=True)
class TimelineEvent:
    id: str
    t_s: float
    until_s: float | None
    kind: str
    severity: Severity
    label: str
    message: MessageRef | None
    signal: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "t_s": r6(self.t_s),
            "until_s": None if self.until_s is None else r6(self.until_s),
            "kind": self.kind,
            "severity": self.severity,
            "label": self.label,
            "message": None if self.message is None else self.message.to_dict(),
            "signal": self.signal,
        }


@dataclass(frozen=True, slots=True)
class Mark:
    from_s: float
    to_s: float
    kind: str
    label: str

    def to_dict(self) -> dict[str, Any]:
        return {"from_s": r6(self.from_s), "to_s": r6(self.to_s), "kind": self.kind,
                "label": self.label}  # fmt: skip


@dataclass(frozen=True, slots=True)
class SignalPlot:
    """A decoded signal around the failure, for a top cause. `reference_points` is the same
    signal in the passing run over the same window numbers, on the reference's own time axis
    (from its own start); None without a reference or when the reference lacks the signal."""

    message: MessageRef
    signal: str
    unit: str | None
    dbc_min: float | None
    dbc_max: float | None
    window: tuple[float, float]
    points: tuple[tuple[float, float], ...]
    marks: tuple[Mark, ...]
    reference_points: tuple[tuple[float, float], ...] | None = None

    def to_dict(self) -> dict[str, Any]:
        ghost = self.reference_points
        return {
            "message": self.message.to_dict(),
            "signal": self.signal,
            "unit": self.unit,
            "dbc_min": self.dbc_min,
            "dbc_max": self.dbc_max,
            "window": [r6(self.window[0]), r6(self.window[1])],
            "points": [[r6(t), r6(v)] for t, v in self.points],
            "reference_points": None if ghost is None else [[r6(t), r6(v)] for t, v in ghost],
            "marks": [m.to_dict() for m in self.marks],
        }


@dataclass(frozen=True, slots=True)
class CycleChange:
    message: MessageRef
    failing_ms: float
    reference_ms: float

    def to_dict(self) -> dict[str, Any]:
        return {"message": self.message.to_dict(), "failing_ms": r3(self.failing_ms),
                "reference_ms": r3(self.reference_ms)}  # fmt: skip


@dataclass(frozen=True, slots=True)
class RangeChange:
    message: MessageRef
    signal: str
    unit: str | None
    failing: tuple[float, float]
    reference: tuple[float, float]

    def to_dict(self) -> dict[str, Any]:
        return {
            "message": self.message.to_dict(),
            "signal": self.signal,
            "unit": self.unit,
            "failing": [r6(self.failing[0]), r6(self.failing[1])],
            "reference": [r6(self.reference[0]), r6(self.reference[1])],
        }


@dataclass(frozen=True, slots=True)
class Comparison:
    """The failing run against the passing reference."""

    reference_name: str
    missing_ids: tuple[tuple[MessageRef, int], ...]  # (message, frames in the reference)
    new_ids: tuple[tuple[MessageRef, int], ...]  # (message, frames in the failing trace)
    cycle_changes: tuple[CycleChange, ...]
    signal_range_changes: tuple[RangeChange, ...]
    failing_load_pct: float | None
    reference_load_pct: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "reference_name": self.reference_name,
            "missing_ids": [{"message": m.to_dict(), "frames": n} for m, n in self.missing_ids],
            "new_ids": [{"message": m.to_dict(), "frames": n} for m, n in self.new_ids],
            "cycle_changes": [c.to_dict() for c in self.cycle_changes],
            "signal_range_changes": [c.to_dict() for c in self.signal_range_changes],
            "bus_load": {
                "failing_pct": None if self.failing_load_pct is None else r2(self.failing_load_pct),
                "reference_pct": (
                    None if self.reference_load_pct is None else r2(self.reference_load_pct)
                ),
            },
        }


@dataclass(frozen=True, slots=True)
class FailureReport:
    """`analyze_failure`'s result; `to_dict()` is the JSON contract `FailureReport`
    (schemas/analysis/failure_report.schema.json, docs/tools/TRACE_TRIAGE.md §4)."""

    inputs: Mapping[str, Any]
    failure: Failure
    verdict: Verdict
    causes: tuple[Cause, ...]
    timeline: tuple[TimelineEvent, ...]
    signals: tuple[SignalPlot, ...]
    comparison: Comparison | None
    steps: tuple[TestStep, ...]
    bug_report: tuple[str, str]  # (title, body_markdown)
    triage: TriageFindings
    summary: TraceSummary
    notes: tuple[str, ...]
    omitted: Mapping[str, int]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "kind": "failure_report",
            "inputs": dict(self.inputs),
            "failure": self.failure.to_dict(),
            "verdict": self.verdict.to_dict(),
            "causes": [c.to_dict() for c in self.causes],
            "timeline": [e.to_dict() for e in self.timeline],
            "signals": [s.to_dict() for s in self.signals],
            "comparison": None if self.comparison is None else self.comparison.to_dict(),
            "steps": [
                {
                    "name": s.name,
                    "status": s.status,
                    "t_s": None if s.t_s is None else r6(s.t_s),
                    "message": s.message,
                }
                for s in self.steps
            ],
            "bug_report": {"title": self.bug_report[0], "body_markdown": self.bug_report[1]},
            "triage": self.triage.to_dict(),
            "summary": self.summary.to_dict(),
            "notes": list(self.notes),
            "omitted": dict(sorted(self.omitted.items())),
        }

"""Resource limits of the analysis package: every input is untrusted (the public Trace Triage
tool runs it on whatever anyone drops into a web page), so every loop, buffer and output list is
bounded by one of these. The defaults are safe for a browser tab; a caller can tighten or
loosen them per call with `Limits(...)`.

Exceeding an input limit raises `TraceFormatError` / `DbcError` / `TestLogError`; exceeding
`max_frames` stops reading and sets `truncated`; exceeding an output limit (`max_ids`,
`max_findings`, `max_gaps`, `max_refs`, `max_causes`, `max_timeline_events`, ...) drops entries
and reports how many in the result's `omitted` counts.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, fields

from benchwarden.analysis.errors import AnalysisError

KIB = 1024
MIB = 1024 * KIB

# Called with the number of frames read so far; returning False (exactly) cancels the analysis
# with `AnalysisCancelled`. Any other return value continues.
Progress = Callable[[int], object]

# Called with the name of the failure-analysis step about to run ("reading", "events",
# "decoding", "comparing", "ranking"); the return value is ignored, an exception propagates.
OnStage = Callable[[str], object]


@dataclass(frozen=True, slots=True)
class Limits:
    """Per-call limits. All values are positive integers; `metadata["doc"]` of each field says
    what it bounds (docs/reference/analysis.md lists them)."""

    max_input_bytes: int = field(
        default=256 * MIB, metadata={"doc": "Trace bytes accepted; more raises TraceFormatError."}
    )
    max_frames: int = field(
        default=1_000_000,
        metadata={"doc": "Frames read; the rest is not read and `truncated` is true."},
    )
    max_ids: int = field(
        default=4096,
        metadata={"doc": "(channel, id, id type) keys analysed; more are counted in `omitted`."},
    )
    max_findings: int = field(
        default=500,
        metadata={"doc": "Findings listed per kind; more are counted in `omitted.findings`."},
    )
    max_gaps: int = field(
        default=100, metadata={"doc": "Summary `gaps` listed; more are counted in `omitted.gaps`."}
    )
    max_refs: int = field(
        default=50,
        metadata={"doc": "Timestamps and frame indices kept per finding (`count` has them all)."},
    )
    max_line_bytes: int = field(
        default=64 * KIB, metadata={"doc": "One ASC line; a longer line raises TraceFormatError."}
    )
    max_blf_object_bytes: int = field(
        default=1 * MIB, metadata={"doc": "One BLF object (CAN objects are under 200 bytes)."}
    )
    max_blf_container_bytes: int = field(
        default=16 * MIB, metadata={"doc": "One inflated BLF container (Vector writes 128 KiB)."}
    )
    max_blf_inflated_bytes: int = field(
        default=512 * MIB, metadata={"doc": "All inflated BLF containers together."}
    )
    max_dbc_bytes: int = field(default=16 * MIB, metadata={"doc": "DBC text."})
    max_dbc_messages: int = field(default=16_384, metadata={"doc": "BO_ messages in a DBC."})
    max_dbc_signals: int = field(
        default=262_144, metadata={"doc": "SG_ signals in all messages of a DBC."}
    )
    max_dbc_line_bytes: int = field(
        default=256 * KIB, metadata={"doc": "One DBC statement (a comment, a value table)."}
    )
    progress_every: int = field(
        default=10_000, metadata={"doc": "Frames between two `progress` calls."}
    )
    max_payload_bytes: int = field(
        default=256 * MIB,
        metadata={
            "doc": "Payload rows kept per trace for failure triage's signal checks (9 bytes a "
            "classic frame); beyond, the signal checks are skipped and a note says so."
        },
    )
    max_test_log_bytes: int = field(
        default=8 * MIB, metadata={"doc": "Test log bytes accepted; more raises TestLogError."}
    )
    max_test_log_elements: int = field(
        default=500_000, metadata={"doc": "XML elements in a JUnit log; more raises TestLogError."}
    )
    max_test_steps: int = field(
        default=10_000,
        metadata={"doc": "Test steps listed in a failure report; more are counted in `omitted`."},
    )
    max_causes: int = field(
        default=5, metadata={"doc": "Ranked causes in a failure report; more are counted."}
    )
    max_timeline_events: int = field(
        default=300,
        metadata={"doc": "Timeline events in a failure report (those nearest the failure)."},
    )
    max_signals: int = field(
        default=6, metadata={"doc": "Signal plots in a failure report (for the top causes)."}
    )
    max_signal_points: int = field(
        default=600,
        metadata={
            "doc": "Points per signal plot; more are thinned keeping each bucket's min and max."
        },
    )

    def __post_init__(self) -> None:
        for f in fields(self):
            value = getattr(self, f.name)
            if not isinstance(value, int) or isinstance(value, bool) or value < 1:
                raise AnalysisError(
                    f"The limit {f.name} must be a positive integer, not {value!r}.",
                    hint="Pass a whole number of 1 or more.",
                )


DEFAULT_LIMITS = Limits()

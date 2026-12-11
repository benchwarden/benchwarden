"""Pure CAN-trace and DBC analysis (ADR-0020).

The same package runs inside the server (reports, captures, `can_trace_summary`) and in the
browser under Pyodide (the public Trace Triage tool, where anyone can drop any file into it), so:

- it imports only the Python standard library (its own ASC, BLF, CSV and DBC readers); nothing
  from the rest of BenchWarden but the version (import-linter contract `analysis-is-pure`);
- no clock, no file or network I/O, no logging; inputs are `str`/`bytes`/file-like objects,
  never paths;
- every input is untrusted: sizes, loops and outputs are bounded by `Limits`, every problem
  raises an `AnalysisError` (`TraceFormatError`, `DbcError`, `TestLogError`,
  `AnalysisCancelled`) with a
  one-sentence message and a hint, and the JSON never contains NaN or Infinity;
- a `progress` callback reports frames read and can cancel.

`ask` is the local engine of "Ask your trace": the fixed, bounded tools (`TOOL_SPECS`) that
answer an AI's questions about a trace without sending the trace anywhere (`AskSession`).

Results are deterministic: floats are rounded in `to_dict()` and lists are ordered, so the
golden files in `tests/fixtures/analysis/` must match byte for byte on any platform. The
outputs carry `schema_version`; their JSON Schemas are in `schemas/analysis/`, documented in
docs/reference/analysis.md.
"""

from benchwarden import __version__
from benchwarden.analysis.ask import TOOL_SPECS, AskSession, ToolResult, suggested_questions
from benchwarden.analysis.dbc import Dbc, decode_frames, load_dbc
from benchwarden.analysis.errors import (
    AnalysisCancelled,
    AnalysisError,
    DbcError,
    TestLogError,
    TraceFormatError,
)
from benchwarden.analysis.failure import FailureReport, analyze_failure
from benchwarden.analysis.limits import DEFAULT_LIMITS, Limits, OnStage, Progress
from benchwarden.analysis.load import (
    MAX_FRAMES,
    FrameStream,
    frame_from_dict,
    read_asc,
    read_blf,
    read_csv,
    read_trace,
    to_asc,
)
from benchwarden.analysis.model import (
    SCHEMA_VERSION,
    BusLoad,
    Finding,
    Frame,
    TraceSummary,
    TriageFindings,
)
from benchwarden.analysis.sample import SAMPLES, Sample, SampleInputs, sample_inputs
from benchwarden.analysis.summary import summarize_trace
from benchwarden.analysis.testlog import TestLog, TestStep, parse_test_log
from benchwarden.analysis.triage import analyze_trace, triage_trace

__all__ = [
    "DEFAULT_LIMITS",
    "MAX_FRAMES",
    "SAMPLES",
    "SCHEMA_VERSION",
    "TOOL_SPECS",
    "AnalysisCancelled",
    "AnalysisError",
    "AskSession",
    "BusLoad",
    "Dbc",
    "DbcError",
    "FailureReport",
    "Finding",
    "Frame",
    "FrameStream",
    "Limits",
    "OnStage",
    "Progress",
    "Sample",
    "SampleInputs",
    "TestLog",
    "TestLogError",
    "TestStep",
    "ToolResult",
    "TraceFormatError",
    "TraceSummary",
    "TriageFindings",
    "__version__",
    "analyze_failure",
    "analyze_trace",
    "decode_frames",
    "frame_from_dict",
    "load_dbc",
    "parse_test_log",
    "read_asc",
    "read_blf",
    "read_csv",
    "read_trace",
    "sample_inputs",
    "suggested_questions",
    "summarize_trace",
    "to_asc",
    "triage_trace",
]

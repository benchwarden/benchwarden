"""Hostile inputs for `benchwarden.analysis` (the public Trace Triage tool runs on anything).

Standard library only: the same cases run in pytest (tests/unit/analysis/test_hostile.py) and
under Pyodide (scripts/pyodide_check.mjs). Each case is built in memory (no large files in the
repo) and must finish within its time budget, either raising the documented error with a
message containing `match`, or returning bounded output that passes its `check`.

The cases reproduce the audit of 2026-10-08: python-can's BLF reader hung on a 256-byte file
with a zero-size object, yielded phantom frames forever on another, was quadratic on an object
claiming 4 GB and inflated a 500 KB file to 700 MB; cantools was quadratic on an 88-byte DBC;
random bytes read as ASC gave "0 frames, no problems"; NaN timestamps crashed triage.
"""

# The case table keeps one case per line, so it reads as a table.
# ruff: noqa: E501

from __future__ import annotations

import json
import random
import struct
import time
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from types import ModuleType
from typing import Any

ASC_HEADER = (
    b"date Fri Jan 2 00:00:00.000 am 1970\nbase hex  timestamps absolute\n"
    b"internal events logged\nBegin Triggerblock Fri Jan 02 00:00:00.0 1970\n"
    b" 0.000000 Start of measurement\n"
)
DBC = (
    b'VERSION ""\nNS_ :\nBS_:\nBU_: ECU\nBO_ 256 Heartbeat: 8 ECU\n'
    b' SG_ AliveCounter : 0|4@1+ (1,0) [0|15] "" ECU\n'
    b' SG_ Checksum : 56|8@1+ (1,0) [0|255] "" ECU\n'
    b'BA_DEF_ BO_ "GenMsgCycleTime" INT 0 65535;\nBA_DEF_DEF_ "GenMsgCycleTime" 0;\n'
    b'BA_ "GenMsgCycleTime" BO_ 256 10;\n'
)


@dataclass(frozen=True)
class Case:
    name: str
    fmt: str | None  # "asc", "blf", "csv"; None: only the DBC is loaded
    trace: bytes
    dbc: bytes | None
    error: str | None  # the expected exception class name, or None for a result
    match: str  # a substring of the error message (or "")
    budget_s: float  # CPython wall time; Pyodide gets a multiple
    check: Callable[[dict[str, Any], dict[str, Any]], str | None] | None = None


# ------------------------------------------------------------------ builders
def blf_header() -> bytes:
    """A 144-byte LOGG file header (only the signature and size matter to the reader)."""
    head = struct.pack("<4sL", b"LOGG", 144)
    return head + bytes(144 - len(head))


def container(payload: bytes, *, compress: bool) -> bytes:
    data = zlib.compress(payload, 9) if compress else payload
    size = 16 + 16 + len(data)
    head = struct.pack("<4sHHLL", b"LOBJ", 16, 1, size, 10)
    return (
        head + struct.pack("<H6xL4x", 2 if compress else 0, len(payload)) + data + bytes(size % 4)
    )


def bomb(megabytes: int) -> bytes:
    """A BLF whose one container inflates to `megabytes` MiB of zeros (~1 KB per MiB)."""
    deflate = zlib.compressobj(9)
    chunk = bytes(1 << 20)
    data = b"".join(deflate.compress(chunk) for _ in range(megabytes)) + deflate.flush()
    size = 16 + 16 + len(data)
    head = struct.pack("<4sHHLL", b"LOBJ", 16, 1, size, 10)
    body = struct.pack("<H6xL4x", 2, megabytes << 20) + data + bytes(size % 4)
    return blf_header() + head + body


def can_message(ts_ns: int, can_id: int, data: bytes) -> bytes:
    body = struct.pack("<LHHQ", 2, 0, 0, ts_ns) + struct.pack(
        "<HBBL8s", 1, 0, len(data), can_id, data.ljust(8, b"\x00")
    )
    return struct.pack("<4sHHLL", b"LOBJ", 32, 1, 16 + len(body), 1) + body


def random_bytes(n: int, seed: int) -> bytes:
    return random.Random(seed).randbytes(n)  # noqa: S311 - test data


def asc(lines: list[str]) -> bytes:
    return ASC_HEADER + "".join(lines).encode("ascii") + b"End TriggerBlock\n"


# ------------------------------------------------------------------ checks of results
def _bounded(max_bytes: int) -> Callable[[dict[str, Any], dict[str, Any]], str | None]:
    def check(summary: dict[str, Any], triage: dict[str, Any]) -> str | None:
        size = len(json.dumps(summary)) + len(json.dumps(triage))
        if size > max_bytes:
            return f"output is {size} bytes, more than {max_bytes}"
        if len(summary["per_id"]) > 4096:
            return "per_id is not bounded"
        if summary["omitted"]["ids"] == 0:
            return "omitted.ids is 0"
        return None

    return check


def _gateway(summary: dict[str, Any], triage: dict[str, Any]) -> str | None:
    kinds = sorted({f["kind"] for f in triage["findings"]})
    if kinds:
        return f"a healthy gateway trace has findings {kinds}"
    rates = [(p["channel"], p["rate_hz"]) for p in summary["per_id"]]
    if rates != [("1", 100.0), ("2", 100.0)]:
        return f"per-channel rates are {rates}"
    return None


def _one_dropped(summary: dict[str, Any], triage: dict[str, Any]) -> str | None:
    kinds = [(f["kind"], f["details"].get("missing_frames")) for f in triage["findings"]]
    if kinds != [("missing", 1)]:
        return f"one dropped frame gave {kinds}"
    if [g["missing_frames"] for g in summary["gaps"]] != [1]:
        return f"the summary gaps disagree: {summary['gaps']}"
    return None


def _truncated_blf(summary: dict[str, Any], triage: dict[str, Any]) -> str | None:
    return None if summary["frames"] == 2 else f"{summary['frames']} frames, not 2"


def cases() -> list[Case]:
    zero_unknown = struct.pack("<4sHHLL", b"LOBJ", 16, 7, 0, 86) + bytes(64)
    zero_can = (
        struct.pack("<4sHHLL", b"LOBJ", 32, 1, 0, 1)
        + struct.pack("<LHHQ", 2, 0, 0, 0)
        + struct.pack("<HBBL8s", 1, 0, 8, 0x100, bytes(8))
        + bytes(32)
    )
    huge = struct.pack("<4sHHLL", b"LOBJ", 32, 1, 0xFFFFFFF0, 1) + bytes(100)
    two = can_message(0, 0x100, b"\x01") + can_message(10_000_000, 0x100, b"\x02")
    gateway = []
    for i in range(200):
        for channel, offset in ((1, 0.0), (2, 0.001)):
            payload = [0x10 | (i & 0xF), i & 0xFF, 0, 0, 0, 0, 0]
            payload.append((sum(payload) * 167 + 13) & 0xFF)
            data = " ".join(f"{b:02X}" for b in payload)
            gateway.append(f" {i * 0.01 + offset:.6f} {channel}  100 Rx d 8 {data}\n")
    dropped = [
        f" {i * 0.01:.6f} 1  100 Rx d 8 00 00 00 00 00 00 00 00\n" for i in range(50) if i != 17
    ]
    return [
        Case("blf_zero_size_unknown_version", "blf", blf_header() + container(zero_unknown, compress=False), None, "TraceFormatError", "claims 0 bytes", 1.0),
        Case("blf_zero_size_can_message", "blf", blf_header() + container(zero_can, compress=False), None, "TraceFormatError", "claims 0 bytes", 1.0),
        Case("blf_object_claims_4_gb", "blf", blf_header() + container(huge, compress=False) + b"".join(container(random_bytes(1024, i), compress=False) for i in range(200)), None, "TraceFormatError", "above the 1048576 limit", 1.0),
        Case("blf_decompression_bomb", "blf", bomb(32), None, "TraceFormatError", "inflates to more than", 2.0),
        Case("blf_cut_off_at_the_end", "blf", blf_header() + container(two + can_message(0, 1, b"")[:20], compress=True), None, None, "", 1.0, _truncated_blf),
        Case("blf_random_bytes", "blf", random_bytes(65536, 1), None, "TraceFormatError", "no LOGG header", 1.0),
        Case("dbc_signal_of_4_billion_bits", None, b"", b'VERSION ""\nNS_ :\nBS_:\nBU_: A\nBO_ 256 M: 8 A\n SG_ Cnt : 0|4000000000@1+ (1,0) [0|1] "" A\n', "DbcError", "SG_ line is not", 1.0),
        Case("dbc_random_bytes", None, b"", random_bytes(65536, 2), "DbcError", "DBC line", 1.0),
        Case("dbc_long_comment", None, b"", b'VERSION ""\nBU_: A\nCM_ "' + b'a\\"' * 150_000 + b'";\n', "DbcError", "longer than", 2.0),
        Case("dbc_unterminated_string", None, b"", b'BO_ 1 M: 8 A\nCM_ "never closed\n' + b"x" * 10_000, "DbcError", "no closing", 1.0),
        Case("asc_random_bytes", "asc", random_bytes(65536, 3), None, "TraceFormatError", "No CAN frames found", 1.0),
        Case("asc_garbage_lines", "asc", ASC_HEADER + b"not a frame, just text 1 2 3 4\n" * 20_000, None, "TraceFormatError", "No CAN frames found", 2.0),
        Case("asc_one_long_line", "asc", ASC_HEADER + b" 1.0 1 100 Rx d 8 " + b"00 " * 400_000, None, "TraceFormatError", "longer than 65536 bytes", 1.0),
        Case("asc_standard_id_out_of_range", "asc", asc([" 0.1 1  800 Rx d 1 01\n"]), None, "TraceFormatError", "out of range", 1.0),
        Case("csv_nan_timestamp", "csv", b"timestamp,id,data_hex\nnan,0x100,01\n0.1,0x100,01\n", None, "TraceFormatError", "not a finite number", 1.0),
        Case("csv_infinite_timestamp", "csv", b"timestamp,id,data_hex\ninf,0x100,01\n", None, "TraceFormatError", "not a finite number", 1.0),
        Case("csv_negative_id", "csv", b"timestamp,id,data_hex\n0.1,-0x5,01\n", None, "TraceFormatError", "not 1 to 8 hex digits", 1.0),
        Case("csv_huge_id", "csv", b"timestamp,id,data_hex\n0.1,0x7FFFFFFFFFFF,01\n", None, "TraceFormatError", "not 1 to 8 hex digits", 1.0),
        Case("csv_huge_field", "csv", b"timestamp,id,data_hex\n0.0,0x100," + b"A" * 200_000 + b"\n", None, "TraceFormatError", "field larger than field limit", 1.0),
        Case("csv_nul_byte", "csv", b"timestamp,id,data_hex\n0.0,0x1\x0000,01\n", None, "TraceFormatError", "CSV line 2", 1.0),
        Case("csv_unterminated_quote", "csv", b'timestamp,id,data_hex\n"0.0' + b"x" * 1_000_000 + b"\n", None, "TraceFormatError", "CSV line", 1.0),
        Case("asc_20k_unique_ids", "asc", asc([f" {i * 0.0002:.6f} 1  {0x10000 + i:X}x Rx d 1 00\n" for i in range(20_000)]), DBC, None, "", 4.0, _bounded(4_000_000)),
        Case("asc_gateway_two_channels", "asc", asc(gateway), DBC, None, "", 1.0, _gateway),
        Case("asc_one_dropped_frame", "asc", asc(dropped), None, None, "", 1.0, _one_dropped),
    ]  # fmt: skip


def run_case(case: Case, analysis: ModuleType, *, budget_factor: float = 1.0) -> str | None:
    """Run one case with `analysis` (the `benchwarden.analysis` module); None when it passed,
    else what went wrong. Pure apart from reading the clock for the budget."""
    start = time.perf_counter()
    outcome: str | None = None
    try:
        dbc = analysis.load_dbc(case.dbc) if case.dbc is not None else None
        if case.fmt is not None:
            stream = analysis.read_trace(case.trace, case.fmt)
            summary, triage = analysis.analyze_trace(stream, dbc, bitrate=500_000)
            s, t = summary.to_dict(), triage.to_dict()
            json.dumps([s, t], allow_nan=False)  # what JSON.parse accepts
            if case.error is not None:
                outcome = f"expected {case.error}, got a result"
            elif case.check is not None:
                outcome = case.check(s, t)
        elif case.error is not None:
            outcome = f"expected {case.error}, the DBC loaded"
    except Exception as exc:  # the point: anything else than the documented error fails
        name = type(exc).__name__
        if name != case.error or case.match not in str(exc):
            outcome = f"raised {name}: {str(exc)[:200]}"
        elif not isinstance(exc, analysis.AnalysisError):
            outcome = f"{name} is not an AnalysisError"
    elapsed = time.perf_counter() - start
    budget = case.budget_s * budget_factor
    if outcome is None and elapsed > budget:
        outcome = f"took {elapsed:.2f} s, over the {budget:.1f} s budget"
    return outcome


# ------------------------------------------------------------------ failure triage (analyze_failure)
FAILURE_DBC = (
    b'VERSION ""\nNS_ :\nBS_:\nBU_: ECU X\nBO_ 256 Heartbeat: 8 ECU\n'
    b' SG_ AliveCounter : 0|4@1+ (1,0) [0|15] "" X\n'
    b' SG_ Level : 8|8@1+ (1,0) [0|100] "%" X\n'
    b' SG_ SupplyVoltage : 16|16@1+ (0.001,0) [0|30] "V" X\n'
    b'BA_DEF_ BO_ "GenMsgCycleTime" INT 0 65535;\nBA_DEF_DEF_ "GenMsgCycleTime" 0;\n'
    b'BA_ "GenMsgCycleTime" BO_ 256 10;\n'
)
BILLION_LAUGHS = (
    '<?xml version="1.0"?>\n<!DOCTYPE lolz [\n <!ENTITY lol "lol">\n'
    + "".join(
        f' <!ENTITY lol{i} "' + f"&lol{i - 1 if i > 1 else ''};" * 10 + '">\n' for i in range(1, 10)
    )
    + ']>\n<testsuite><testcase name="&lol9;"/></testsuite>\n'
)
XXE = (
    '<?xml version="1.0"?>\n<!DOCTYPE t [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>\n'
    '<testsuite><testcase name="&xxe;"><failure message="&xxe;"/></testcase></testsuite>\n'
)


@dataclass(frozen=True)
class FailureCase:
    name: str
    trace: bytes
    dbc: bytes | None
    test_log: bytes | None
    test_log_fmt: str | None
    error: str | None  # the expected exception class name, or None for a report
    match: str
    budget_s: float  # CPython wall time; Pyodide gets a multiple
    failure_time_s: float | None = None
    check: Callable[[dict[str, Any]], str | None] | None = None


def heartbeat(
    n: int,
    *,
    level: Callable[[int], int] = lambda i: 50,
    gap: Callable[[int], bool] = lambda i: False,
) -> bytes:
    """An ASC trace of `n` Heartbeat frames 10 ms apart (12.6 V, counter +1)."""
    lines = []
    for i in range(n):
        if gap(i):
            continue
        data = bytes((i % 16, level(i))) + (12_600).to_bytes(2, "little") + bytes(4)
        lines.append(f" {i * 0.01:.6f} 1  100 Rx d 8 {data.hex(' ').upper()}\n")
    return asc(lines)


def _report_bounded(max_bytes: int, **expect: int) -> Callable[[dict[str, Any]], str | None]:
    def check(report: dict[str, Any]) -> str | None:
        size = len(json.dumps(report))
        if size > max_bytes:
            return f"the report is {size} bytes, more than {max_bytes}"
        if len(report["causes"]) > 5 or len(report["timeline"]) > 300:
            return "causes or timeline are not bounded"
        if any(len(s["points"]) > 600 for s in report["signals"]):
            return "a plot has more than 600 points"
        for key, value in expect.items():
            got = report["omitted"].get(key, 0) if key != "causes_listed" else len(report["causes"])
            if got != value:
                return f"{key} is {got}, not {value}"
        return None

    return check


def _steps(count: int, failed: str) -> Callable[[dict[str, Any]], str | None]:
    def check(report: dict[str, Any]) -> str | None:
        if len(report["steps"]) != 10_000 or report["omitted"]["steps"] != count - 10_000:
            return f"{len(report['steps'])} steps listed, {report['omitted']['steps']} omitted"
        if report["failure"]["step"] != failed:
            return f"the failed step is {report['failure']['step']!r}, not {failed!r}"
        return None

    return check


def failure_cases() -> list[FailureCase]:
    small = heartbeat(300)
    many_cases = (
        "<testsuite>"
        + "<testcase name='ok' trace_time_s='1'/>" * 99_999
        + "<testcase name='last' trace_time_s='2'><failure message='m'/></testcase></testsuite>"
    ).encode()
    many_lines = (
        "".join(f"{i % 3}.0 PASS step\n" for i in range(199_999)) + "2.5 FAIL last\n"
    ).encode()
    storm = asc([f" {1 + i * 0.001:.6f} 1  ErrorFrame\n" for i in range(100_000)])
    bursts = asc(
        [f" {i * 0.2 + j * 0.01:.6f} 1  ErrorFrame\n" for i in range(10_000) for j in range(2)]
    )
    return [
        FailureCase("junit_billion_laughs", small, None, BILLION_LAUGHS.encode(), "junit", "TestLogError", "DTD", 1.0),
        FailureCase("junit_external_entity", small, None, XXE.encode(), None, "TestLogError", "DTD", 1.0),
        FailureCase("junit_billion_laughs_utf16", small, None, BILLION_LAUGHS.encode("utf-16"), "junit", "TestLogError", "DTD", 1.0),
        FailureCase("junit_too_large", small, None, b"<testsuite>" + b" " * (8 << 20), "junit", "TestLogError", "larger than", 1.0),
        FailureCase("junit_element_flood", small, None, b"<t>" + b"<x/>" * 600_000 + b"</t>", "junit", "TestLogError", "more than 500000 XML elements", 3.0),
        FailureCase("junit_deep_nesting", small, None, b"<a>" * 100_000 + b"</a>" * 100_000, "junit", "TestLogError", "nested deeper than", 1.0),
        FailureCase("junit_random_bytes", small, None, random_bytes(65536, 4), "junit", "TestLogError", "can't be read", 1.0),
        FailureCase("junit_100k_testcases", small, None, many_cases, "junit", None, "", 2.0, check=_steps(100_000, "last")),
        FailureCase("text_log_huge_line", small, None, b"1.0 PASS a\n" + b"x" * 100_000, "text", "TestLogError", "longer than", 1.0),
        FailureCase("text_log_random_bytes", small, None, random_bytes(65536, 5), "text", "TestLogError", "No test steps found", 1.0),
        FailureCase("text_log_200k_steps", small, None, many_lines, "text", None, "", 2.0, check=_steps(200_000, "last")),
        FailureCase("failure_time_nan", small, None, None, None, "AnalysisError", "failure time", 1.0, failure_time_s=float("nan")),
        FailureCase("failure_error_storm", storm, FAILURE_DBC, None, None, None, "", 4.0, check=_report_bounded(300_000)),
        FailureCase("failure_10k_error_bursts", bursts, FAILURE_DBC, None, None, None, "", 4.0, failure_time_s=5.0, check=_report_bounded(300_000, causes=45)),
        FailureCase("failure_flapping_out_of_range", heartbeat(100_000, level=lambda i: 200 * (i % 2)), FAILURE_DBC, None, None, None, "", 6.0, failure_time_s=500.0, check=_report_bounded(400_000)),
        FailureCase("failure_jittery_silences", heartbeat(100_000, gap=lambda i: i % 8 in (1, 2, 3, 4)), FAILURE_DBC, None, None, None, "", 6.0, check=_report_bounded(400_000)),
        FailureCase("failure_one_frame", heartbeat(1), FAILURE_DBC, None, None, None, "", 1.0, check=_report_bounded(100_000)),
        FailureCase("failure_20k_unique_ids", asc([f" {i * 0.0002:.6f} 1  {0x10000 + i:X}x Rx d 1 00\n" for i in range(20_000)]), FAILURE_DBC, None, None, None, "", 4.0, check=_report_bounded(4_000_000)),
    ]  # fmt: skip


def run_failure_case(
    case: FailureCase, analysis: ModuleType, *, budget_factor: float = 1.0
) -> str | None:
    """Run one failure-triage case with `analysis`; None when it passed, else what went wrong.
    Pure apart from reading the clock for the budget."""
    start = time.perf_counter()
    outcome: str | None = None
    try:
        report = analysis.analyze_failure(
            case.trace,
            "asc",
            dbc=case.dbc,
            test_log=case.test_log,
            test_log_fmt=case.test_log_fmt,
            failure_time_s=case.failure_time_s,
            bitrate=500_000,
        ).to_dict()
        json.dumps(report, allow_nan=False)  # what JSON.parse accepts
        if case.error is not None:
            outcome = f"expected {case.error}, got a report"
        elif case.check is not None:
            outcome = case.check(report)
    except Exception as exc:  # the point: anything else than the documented error fails
        name = type(exc).__name__
        if name != case.error or case.match not in str(exc):
            outcome = f"raised {name}: {str(exc)[:200]}"
        elif not isinstance(exc, analysis.AnalysisError):
            outcome = f"{name} is not an AnalysisError"
    elapsed = time.perf_counter() - start
    budget = case.budget_s * budget_factor
    if outcome is None and elapsed > budget:
        outcome = f"took {elapsed:.2f} s, over the {budget:.1f} s budget"
    return outcome


# ------------------------------------------------------------------ Ask your trace (AskSession)
NAN = float("nan")
ASK_CALLS: list[tuple[str, Any]] = [
    ("overview", {}),
    ("find_signals", {"query": "level supply heartbeat ecu", "limit": 20}),
    ("signal_stats", {"message": "Heartbeat", "signal": "Level"}),
    ("signal_stats", {"message": "0x100", "signal": "supplyvoltage", "from_s": -1e9, "to_s": 1e9}),
    ("signal_series", {"message": 256, "signal": "Level", "from_s": 0, "to_s": 1e9, "max_points": 60}),
    ("when", {"message": "Heartbeat", "signal": "Level", "op": ">", "value": 50, "limit": 20}),
    ("when", {"message": "Heartbeat", "signal": "AliveCounter", "op": "changes", "limit": 20}),
    ("message_timing", {"message": "Heartbeat"}),
    ("message_timing", {"message": "0x10000"}),
    ("node_activity", {"node": "ECU"}),
    ("events", {}),
    ("compare_signal", {"message": "Heartbeat", "signal": "Level"}),
    ("show_plot", {"series": [{"message": "Heartbeat", "signal": s} for s in ("Level", "SupplyVoltage", "AliveCounter")], "from_s": -1e9, "to_s": 1e9, "title": "All"}),
    # hostile arguments: each must come back as {"error", "hint"}
    ("signal_stats", {"message": "H" * 1_000_000, "signal": "Level"}),
    ("signal_stats", {"message": "Heartbeat", "signal": "Level", "from_s": NAN}),
    ("signal_stats", {"message": "Heartbeat", "signal": "Level", "from_s": 5, "to_s": -5}),
    ("show_plot", {"series": [{"message": "Heartbeat", "signal": "Level"}] * 10_000, "from_s": 0, "to_s": 1, "title": "x"}),
    ("events", {f"k{i}": i for i in range(100_000)}),
    ("when", '{"message": "Heartbeat", "signal": "Level", "op": "<", "value": NaN}'),
    ("find_signals", "[" * 100_000),
    ("no_such_tool", {}),
]  # fmt: skip
ASK_MAX_BYTES = 8192


def ask_cases() -> list[FailureCase]:
    """The failure cases whose trace gives a report: an AskSession must answer on them."""
    return [c for c in failure_cases() if c.error is None and c.test_log is None]


def run_ask_case(
    case: FailureCase, analysis: ModuleType, *, budget_factor: float = 1.0
) -> str | None:
    """Open an AskSession on a hostile trace and run every tool (`ASK_CALLS`): each answer is
    a result or {"error", "hint"}, never an exception, at most 8 KiB as compact JSON, within
    twice the case's budget. None when it passed, else what went wrong. Pure apart from the
    clock."""
    start = time.perf_counter()
    try:
        session = analysis.AskSession.open(case.trace, "asc", dbc=case.dbc, bitrate=500_000)
        for name, args in ASK_CALLS:
            result = session.call(name, args)
            text = json.dumps(result.for_model, ensure_ascii=False, allow_nan=False,
                              separators=(",", ":"))  # fmt: skip
            if len(text.encode("utf-8")) > ASK_MAX_BYTES:
                return f"{name} returned {len(text.encode('utf-8'))} bytes"
            json.dumps(result.for_ui, allow_nan=False)
            if "error" in result.for_model and not result.for_model.get("hint"):
                return f"{name} returned an error without a hint"
    except Exception as exc:  # the point: no exception may escape a call
        return f"raised {type(exc).__name__}: {str(exc)[:200]}"
    elapsed = time.perf_counter() - start
    budget = 2 * case.budget_s * budget_factor
    if elapsed > budget:
        return f"took {elapsed:.2f} s, over the {budget:.1f} s budget"
    return None

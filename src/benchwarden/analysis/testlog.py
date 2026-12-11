"""Test logs for failure triage: which step failed, and when (docs/tools/TRACE_TRIAGE.md §2).

Two formats, detected by the first character (`<`: JUnit XML) unless `fmt` names one:

**JUnit XML.** Every `testcase` element (at any depth) is a step: `name`; the status is
`failed` with a `failure` child, `error` with an `error` child, `skipped` with a `skipped`
child, else `passed`; the message is the `message` attribute of that child, else the first line
of its text. A step's time comes from, in this order:

- `trace_time_s` (an attribute of the testcase or a `property`): the time of the step's verdict
  in seconds on the trace's time axis;
- `timestamp` (an attribute or a `property`, ISO 8601): the step's start; the verdict is at the
  start plus `time` (the duration, seconds; JUnit's own attribute);
- when no testcase of a suite has either: the suite's `timestamp` plus the durations of the
  steps before (an estimate, and the report notes it).

**Plain text.** One step per line; other lines are ignored:

    [<time>] <STATUS> <name>[: <message>]
    12.600 FAIL check_engine_running: EngineState != RUN

`<time>` is seconds on the trace's time axis (`12.6`, brackets optional) or an ISO 8601 date
and time (`2026-10-10T09:00:12.600`); `<STATUS>` is PASS, PASSED, OK, FAIL, FAILED, ERROR,
SKIP or SKIPPED in any case (brackets optional); the line's time is the step's verdict.

ISO times are placed on the trace's time axis by subtracting the trace's start date (the ASC
`date` line, the BLF header's start time, or a CSV whose timestamps are Unix times). Neither
side is reliably zoned (Vector writes local time without a zone), so a zone in the log is
ignored and wall-clock times are compared. Without a trace start date, dated steps have no time.

Hostile input: the log is at most `max_test_log_bytes`, a text line at most `max_line_bytes`,
an XML document at most `max_test_log_elements` elements nested at most 32 deep, and any DTD
(`<!DOCTYPE`, `<!ENTITY`) is refused before parsing, so entity expansion ("billion laughs") and
external entities can't happen. Steps beyond `max_test_steps` are counted, not listed; the
first failed step is found even beyond. Every problem raises `TestLogError`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal, NoReturn

from benchwarden.analysis.errors import TestLogError
from benchwarden.analysis.limits import DEFAULT_LIMITS, Limits

__all__ = [
    "RawTestLog",
    "StepStatus",
    "TestLog",
    "TestLogFormat",
    "TestStep",
    "asc_start_us",
    "civil_us",
    "iso_us",
    "parse_test_log",
    "place",
    "read_test_log",
]

TestLogFormat = Literal["junit", "text"]
StepStatus = Literal["passed", "failed", "error", "skipped"]
US = 1_000_000
MAX_DEPTH = 32
MAX_MESSAGE_CHARS = 300
MAX_NAME_CHARS = 200
EPOCH_DAYS_TO_1990 = 7305  # Unix times before 1990 are not dates (e.g. a monotonic clock)

_ISO = re.compile(
    r"(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})(?:[.,](\d{1,9}))?"
    r"(?:Z|[+-]\d{2}(?::?\d{2})?)?"
)
_MONTHS = {
    m: i + 1
    for i, m in enumerate(
        ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
    )
}
_ASC_DATE = re.compile(
    rb"[ \t]*date[ \t]+\w+[ \t]+(\w{3})\w*[ \t]+(\d{1,2})[ \t]+(\d{1,2}):(\d{2}):(\d{2})"
    rb"(?:\.(\d{1,6}))?(?:[ \t]+([ap]m))?[ \t]+(\d{4})[ \t]*\r?$",
    re.IGNORECASE | re.ASCII,
)
_DTD = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)", re.IGNORECASE)
_XML_DECL = re.compile(r"\A\s*<\?xml[^>]{0,200}\?>")
_TEXT_TIME = r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d{1,9})?(?:Z|[+-]\d{2}(?::?\d{2})?)?"
_TEXT_LINE = re.compile(
    r"\s*\[?\s*(?P<time>" + _TEXT_TIME + r"|[+-]?\d{1,10}(?:\.\d{1,9})?)\s*\]?\s+"
    r"(?:[-|:]\s*)?\[?(?P<status>PASS(?:ED)?|OK|FAIL(?:ED)?|ERROR|SKIP(?:PED)?)\]?(?=[\s:]|$)"
    r"[\s:-]*(?P<name>[^:]*?)\s*(?::\s*(?P<message>.*?))?\s*",
    re.IGNORECASE,
)
_STATUS = {
    "pass": "passed",
    "passed": "passed",
    "ok": "passed",
    "fail": "failed",
    "failed": "failed",
    "error": "error",
    "skip": "skipped",
    "skipped": "skipped",
}
_HINT_JUNIT = "Export the test report as JUnit XML (testsuite/testcase elements) without a DTD."
_HINT_TEXT = "Write one step per line: '<seconds> PASS|FAIL <name>[: <message>]'."


def civil_us(year: int, month: int, day: int, hour: int, minute: int, second: int, us: int) -> int:
    """Microseconds since 1970-01-01 00:00 of a wall-clock date and time (proleptic Gregorian;
    H. Hinnant's days_from_civil). Pure arithmetic: the package has no clock and no datetime."""
    y = year - (month <= 2)
    era = (y if y >= 0 else y - 399) // 400
    yoe = y - era * 400
    mp = month + (-3 if month > 2 else 9)
    doy = (153 * mp + 2) // 5 + day - 1
    doe = yoe * 365 + yoe // 4 - yoe // 100 + doy
    days = era * 146097 + doe - 719468
    return ((days * 24 + hour) * 60 + minute) * 60 * US + second * US + us


def _valid_date(year: int, month: int, day: int) -> bool:
    if not 1 <= month <= 12 or day < 1:
        return False
    leap = year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)
    days = (31, 29 if leap else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)[month - 1]
    return day <= days


def iso_us(text: str) -> int | None:
    """Microseconds since 1970 of an ISO 8601 date and time (`T` or a space, `.` or `,`
    fractions cut to 1 µs, a zone accepted and ignored), or None. Pure."""
    m = _ISO.fullmatch(text.strip())
    if m is None:
        return None
    year, month, day, hour, minute, second = (int(m.group(i)) for i in range(1, 7))
    if not _valid_date(year, month, day) or hour > 23 or minute > 59 or second > 60:
        return None
    fraction = int((m.group(7) or "0")[:6].ljust(6, "0"))
    return civil_us(year, month, day, hour, minute, min(second, 59), fraction)


def asc_start_us(data: bytes) -> int | None:
    """The start date of an ASC trace (its `date` line, in the first 50 lines), or None. Both
    Vector's 24-hour layout and python-can's `... 09:00:00.000 am 2026` are read. Pure."""
    for number, line in enumerate(data[:65536].splitlines()):
        if number >= 50:
            break
        m = _ASC_DATE.match(line)
        if m is None:
            continue
        month = _MONTHS.get(m.group(1).decode("ascii").lower())
        day, hour, minute, second = (int(m.group(i)) for i in range(2, 6))
        year = int(m.group(8))
        if month is None or not _valid_date(year, month, day) or minute > 59 or second > 59:
            return None
        if m.group(7) is not None:  # 12 am is midnight; python-can writes "00:00:00.000 am"
            if hour > 12:
                return None
            hour = hour % 12 + (12 if m.group(7).lower() == b"pm" else 0)
        elif hour > 23:
            return None
        fraction = int((m.group(6) or b"0").decode("ascii").ljust(6, "0"))
        return civil_us(year, month, day, hour, minute, second, fraction)
    return None


@dataclass(frozen=True, slots=True)
class TestStep:
    """One step of a test log. `t_s` is the time of its verdict and `start_s` its start, in
    seconds on the trace's time axis; None when the log does not say (or can't be aligned)."""

    __test__ = False  # not a pytest class, whatever its name

    name: str
    status: StepStatus
    t_s: float | None = None
    start_s: float | None = None
    message: str | None = None

    @property
    def failed(self) -> bool:
        return self.status in ("failed", "error")


@dataclass(frozen=True, slots=True)
class TestLog:
    """A parsed test log: the first `max_test_steps` steps in log order, the total count, the
    failed (failed or error) count, the first failed step, and notes for people."""

    __test__ = False

    format: TestLogFormat
    steps: tuple[TestStep, ...]
    total_steps: int
    failed_steps: int
    first_failed: TestStep | None
    notes: tuple[str, ...] = ()


# A raw time: ("rel", seconds on the trace axis) or ("abs", wall-clock µs since 1970).
_Time = tuple[Literal["rel", "abs"], float]


@dataclass(frozen=True, slots=True)
class _RawStep:
    name: str
    status: StepStatus
    end: _Time | None
    start: _Time | None
    message: str | None


def _text_of(source: str | bytes | bytearray | memoryview, limits: Limits) -> str:
    cap = limits.max_test_log_bytes
    too_large = TestLogError(
        f"The test log is larger than the {cap} byte limit.",
        hint="Pass the part of the log for the failing test, or raise Limits.max_test_log_bytes.",
    )
    if isinstance(source, str):
        if len(source) > cap or len(source.encode("utf-8", errors="replace")) > cap:
            raise too_large
        text = source
    else:
        raw = bytes(source)
        if len(raw) > cap:
            raise too_large
        if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
            text = raw.decode("utf-16", errors="replace")
        else:
            text = raw.decode("utf-8", errors="replace")
    text = text.lstrip("﻿")
    if not text.strip():
        raise TestLogError("The test log is empty.", hint=_HINT_TEXT)
    return text


def _clean(text: str | None, cap: int) -> str | None:
    if text is None:
        return None
    first = text.strip().split("\n", 1)[0].strip()
    return first[:cap] or None


def _time(text: str | None) -> _Time | None:
    """A time attribute or text: seconds (relative) or an ISO date and time (absolute)."""
    if text is None:
        return None
    text = text.strip()
    us = iso_us(text)
    if us is not None:
        return ("abs", float(us))
    try:
        value = float(text)
    except ValueError:
        return None
    return ("rel", value) if value == value and abs(value) <= 1e10 else None  # finite, bounded


def _seconds(text: str | None) -> float | None:
    if text is None:
        return None
    try:
        value = float(text.strip())
    except ValueError:
        return None
    return value if 0 <= value <= 1e10 else None  # also rejects NaN


class _JUnitTarget:
    """expat handlers that keep only what the steps need (no element tree, bounded)."""

    def __init__(self, limits: Limits) -> None:
        self.max_elements = limits.max_test_log_elements
        self.elements = 0
        self.depth = 0
        self.suites: list[list[_JUnitCase]] = []
        self.suite_start: list[_Time | None] = []
        self.case: _JUnitCase | None = None
        self.result: _JUnitCase | None = None  # the case whose failure/error text is read
        self.text: list[str] = []
        self.text_len = 0

    def start(self, tag: str, attrib: dict[str, str]) -> None:
        self.elements += 1
        self.depth += 1
        if self.elements > self.max_elements:
            raise TestLogError(
                f"The JUnit log has more than {self.max_elements} XML elements.",
                hint="Pass the part of the report for the failing test, or raise "
                "Limits.max_test_log_elements.",
            )
        if self.depth > MAX_DEPTH:
            raise TestLogError(
                f"The JUnit log is nested deeper than {MAX_DEPTH} elements.", hint=_HINT_JUNIT
            )
        name = tag.rsplit(":", 1)[-1]
        if name == "testsuite" or (name == "testcase" and not self.suites):
            self.suites.append([])
            self.suite_start.append(_time(attrib.get("timestamp")) if name == "testsuite" else None)
        if name == "testcase":
            self.case = _JUnitCase(
                name=(attrib.get("name") or "").strip()[:MAX_NAME_CHARS],
                duration=_seconds(attrib.get("time")),
                start=_time(attrib.get("timestamp")),
                trace_time=_time(attrib.get("trace_time_s")),
            )
            self.suites[-1].append(self.case)
        elif self.case is not None:
            if name in ("failure", "error", "skipped") and self.case.status == "passed":
                status: StepStatus = (
                    "skipped" if name == "skipped" else ("failed" if name == "failure" else "error")
                )
                self.case.status = status
                self.case.message = _clean(attrib.get("message"), MAX_MESSAGE_CHARS)
                if self.case.message is None and name != "skipped":
                    self.result, self.text, self.text_len = self.case, [], 0
            elif name == "property":
                key, value = attrib.get("name", ""), attrib.get("value")
                if key == "timestamp":
                    self.case.start = _time(value)
                elif key == "trace_time_s":
                    self.case.trace_time = _time(value)

    def end(self, tag: str) -> None:
        self.depth -= 1
        name = tag.rsplit(":", 1)[-1]
        if name in ("failure", "error") and self.result is not None:
            self.result.message = _clean("".join(self.text), MAX_MESSAGE_CHARS)
            self.result = None
        elif name == "testcase":
            self.case = None

    def data(self, text: str) -> None:
        if self.result is not None and self.text_len < 4 * MAX_MESSAGE_CHARS:
            self.text.append(text)
            self.text_len += len(text)


@dataclass
class _JUnitCase:
    name: str
    duration: float | None
    start: _Time | None
    trace_time: _Time | None
    status: StepStatus = "passed"
    message: str | None = None


def _reject_dtd(*_: object) -> NoReturn:
    raise TestLogError("The JUnit log has a DTD, which is not accepted.", hint=_HINT_JUNIT)


def _junit(text: str, limits: Limits) -> tuple[list[_RawStep], list[str]]:
    # expat directly (what xml.etree uses underneath): the handlers keep only what the steps
    # need, and a DTD handler stops any DTD that slipped past the text check.
    from xml.parsers import expat

    if _DTD.search(text):
        _reject_dtd()
    body = _XML_DECL.sub("", text, count=1)  # its encoding names the bytes, not this text
    target = _JUnitTarget(limits)
    parser = expat.ParserCreate()
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    parser.StartDoctypeDeclHandler = _reject_dtd
    parser.EntityDeclHandler = _reject_dtd
    parser.StartElementHandler = target.start
    parser.EndElementHandler = target.end
    parser.CharacterDataHandler = target.data
    try:
        parser.Parse(body, True)
    except expat.ExpatError as exc:
        raise TestLogError(
            f"The JUnit log can't be read ({str(exc)[:120]}).", hint=_HINT_JUNIT
        ) from None
    notes: list[str] = []
    steps: list[_RawStep] = []
    for cases, suite_start in zip(target.suites, target.suite_start, strict=True):
        own = any(c.start is not None or c.trace_time is not None for c in cases)
        estimate = (
            not own
            and suite_start is not None
            and bool(cases)
            and all(c.duration is not None for c in cases)
        )
        clock = suite_start
        for i, case in enumerate(cases):
            start, end = case.start, case.trace_time
            if estimate and clock is not None:
                start = clock
                clock = (clock[0], clock[1] + (case.duration or 0.0) * _unit(clock))
            if end is None and start is not None and (case.duration is not None or not estimate):
                end = (start[0], start[1] + (case.duration or 0.0) * _unit(start))
            steps.append(
                _RawStep(case.name or f"testcase {i + 1}", case.status, end, start, case.message)
            )
        if estimate:
            notes.append(
                "Step times are estimated from the test suite's start time and the step durations."
            )
    if not steps:
        raise TestLogError("The JUnit log has no test cases.", hint=_HINT_JUNIT)
    return steps, sorted(set(notes))


def _unit(t: _Time) -> float:
    """Seconds in the unit of `t` (absolute times are microseconds)."""
    return float(US) if t[0] == "abs" else 1.0


class _Collector:
    """Keeps the first `cap` steps and the first failed one; counts the rest (a 8 MiB text log
    can hold half a million steps, and only these are reported)."""

    def __init__(self, cap: int) -> None:
        self.cap = cap
        self.steps: list[_RawStep] = []
        self.total = 0
        self.failed = 0
        self.first_failed: _RawStep | None = None

    def wants(self, status: StepStatus) -> bool:
        """Whether a step with `status` would be kept (callers skip building the others)."""
        failed = status in ("failed", "error")
        return len(self.steps) < self.cap or (failed and self.first_failed is None)

    def add(self, step: _RawStep | None, status: StepStatus) -> None:
        self.total += 1
        if status in ("failed", "error"):
            self.failed += 1
            if self.first_failed is None:
                self.first_failed = step
        if step is not None and len(self.steps) < self.cap:
            self.steps.append(step)


def _text(text: str, limits: Limits) -> _Collector:
    out = _Collector(limits.max_test_steps)
    cap = limits.max_line_bytes
    for number, line in enumerate(text.splitlines(), start=1):
        if len(line) > cap:
            raise TestLogError(
                f"Test log line {number} is longer than {cap} characters.", hint=_HINT_TEXT
            )
        m = _TEXT_LINE.fullmatch(line)
        if m is None:
            continue
        status: StepStatus = _STATUS[m.group("status").lower()]  # type: ignore[assignment]  # a key of _STATUS
        step = None
        if out.wants(status):
            name = (m.group("name") or "").strip()[:MAX_NAME_CHARS] or f"line {number}"
            message = _clean(m.group("message"), MAX_MESSAGE_CHARS)
            step = _RawStep(name, status, _time(m.group("time")), None, message)
        out.add(step, status)
    if not out.total:
        raise TestLogError("No test steps found in the test log.", hint=_HINT_TEXT)
    return out


def _align(t: _Time | None, start_us: int | None) -> float | None:
    if t is None:
        return None
    kind, value = t
    if kind == "rel":
        return value
    if start_us is None:
        return None
    return (value - start_us) / US


@dataclass(frozen=True, slots=True)
class RawTestLog:
    """A test log read but not yet placed on a trace's time axis (`place`)."""

    __test__ = False

    format: TestLogFormat
    steps: tuple[_RawStep, ...]
    total: int
    failed: int
    first_failed: _RawStep | None
    notes: tuple[str, ...]


def read_test_log(
    source: str | bytes | bytearray | memoryview,
    fmt: TestLogFormat | None = None,
    *,
    limits: Limits | None = None,
) -> RawTestLog:
    """Read a JUnit XML or plain-text test log (see the module docstring) without placing its
    times; `place` does that once the trace's start date is known. Raises TestLogError. Pure."""
    lim = limits or DEFAULT_LIMITS
    if fmt not in (None, "junit", "text"):
        raise TestLogError(f"Unknown test log format {fmt!r}.", hint="Use junit or text.")
    text = _text_of(source, lim)
    kind: TestLogFormat = fmt or ("junit" if text.lstrip().startswith("<") else "text")
    if kind == "junit":
        steps, notes = _junit(text, lim)
        out = _Collector(lim.max_test_steps)
        for step in steps:
            out.add(step, step.status)
    else:
        out, notes = _text(text, lim), []
    return RawTestLog(kind, tuple(out.steps), out.total, out.failed, out.first_failed,
                      tuple(notes))  # fmt: skip


def place(raw: RawTestLog, trace_start_us: int | None) -> TestLog:
    """The test log with its times on the trace's axis: relative seconds as they are, ISO times
    minus `trace_start_us` (wall-clock µs since 1970 of the trace's time 0). Pure."""
    notes = list(raw.notes)
    every = (*raw.steps, *(() if raw.first_failed is None else (raw.first_failed,)))
    dated = any(t is not None and t[0] == "abs" for s in every for t in (s.end, s.start))
    if dated and trace_start_us is None:
        notes.append(
            "The test log has dates, but the trace has no start date, so its steps are not "
            "placed on the trace's time axis."
        )

    def step(s: _RawStep) -> TestStep:
        return TestStep(s.name, s.status, _align(s.end, trace_start_us),
                        _align(s.start, trace_start_us), s.message)  # fmt: skip

    return TestLog(
        format=raw.format,
        steps=tuple(step(s) for s in raw.steps),
        total_steps=raw.total,
        failed_steps=raw.failed,
        first_failed=None if raw.first_failed is None else step(raw.first_failed),
        notes=tuple(notes),
    )


def parse_test_log(
    source: str | bytes | bytearray | memoryview,
    fmt: TestLogFormat | None = None,
    *,
    trace_start_us: int | None = None,
    limits: Limits | None = None,
) -> TestLog:
    """Parse a JUnit XML or plain-text test log (see the module docstring); `trace_start_us`
    (wall-clock µs since 1970 of the trace's time 0) places ISO times on the trace's axis.
    Raises TestLogError. Pure."""
    return place(read_test_log(source, fmt, limits=limits), trace_start_us)

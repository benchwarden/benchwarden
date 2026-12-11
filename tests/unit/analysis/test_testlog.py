"""Test-log parsing for failure triage (docs/tools/TRACE_TRIAGE.md §2): JUnit XML and a plain
text log, bounded, hostile-input safe, every problem a `TestLogError` with a hint. Times are
aligned to the trace: relative seconds as they are, ISO times against the trace's start date."""

from __future__ import annotations

import pytest

from benchwarden.analysis import Limits, TestLogError, parse_test_log
from benchwarden.analysis.testlog import asc_start_us, civil_us, iso_us

START = civil_us(2026, 10, 10, 9, 0, 0, 0)  # the sample's trace start


def test_civil_and_iso_times_are_whole_microseconds() -> None:
    assert civil_us(1970, 1, 1, 0, 0, 0, 0) == 0
    assert civil_us(2000, 3, 1, 0, 0, 0, 0) == 951_868_800 * 1_000_000
    assert iso_us("2026-10-10T09:00:12.6") == START + 12_600_000
    assert iso_us("2026-10-10 09:00:12,600123Z") == START + 12_600_123
    assert iso_us("2026-10-10T09:00:12.600+02:00") == START + 12_600_000  # zone ignored
    assert iso_us("2026-10-10T09:00:12.1234567") == START + 12_123_456  # cut to 1 µs
    for bad in ("2026-13-10T09:00:00", "2026-02-30T00:00:00", "2026-10-10T25:00:00", "12.6"):
        assert iso_us(bad) is None


def test_asc_start_dates_in_both_layouts() -> None:
    assert asc_start_us(b"date Sat Oct 10 09:00:00.000 2026\nbase hex\n") == START
    assert asc_start_us(b"date Sat Oct 10 09:00:00.000 am 2026\n") == START
    assert asc_start_us(b"date Sat Oct 10 12:00:00.250 am 2026\n") == civil_us(
        2026, 10, 10, 0, 0, 0, 250_000
    )
    assert asc_start_us(b"date Sat Oct 10 01:30:00 pm 2026\n") == civil_us(
        2026, 10, 10, 13, 30, 0, 0
    )
    assert asc_start_us(b"date Fri Jan 2 00:00:00.000 am 1970\n") == 86_400_000_000
    assert asc_start_us(b"base hex\n 0.0 1 100 Rx d 0\n") is None
    assert asc_start_us(b"date not a date\n") is None


JUNIT = """<?xml version="1.0" encoding="UTF-8"?>
<testsuites>
  <testsuite name="S" timestamp="2026-10-10T09:00:00">
    <testcase name="power_on" timestamp="2026-10-10T09:00:00.000" time="1.000"/>
    <testcase name="crank" timestamp="2026-10-10T09:00:12.000" time="0.500"/>
    <testcase name="check_running" timestamp="2026-10-10T09:00:12.500" time="0.100">
      <failure message="EngineState != RUN" type="AssertionError">details</failure>
    </testcase>
    <testcase name="later_error" time="0.5"><error>boom
second line</error></testcase>
    <testcase name="not_run"><skipped/></testcase>
  </testsuite>
</testsuites>
"""


def test_junit_steps_statuses_and_aligned_times() -> None:
    log = parse_test_log(JUNIT, "junit", trace_start_us=START)
    assert log.format == "junit"
    got = [(s.name, s.status, s.t_s, s.start_s, s.message) for s in log.steps]
    assert got == [
        ("power_on", "passed", 1.0, 0.0, None),
        ("crank", "passed", 12.5, 12.0, None),
        ("check_running", "failed", 12.6, 12.5, "EngineState != RUN"),
        ("later_error", "error", None, None, "boom"),
        ("not_run", "skipped", None, None, None),
    ]
    assert log.failed_steps == 2 and log.total_steps == 5
    assert log.first_failed is not None and log.first_failed.name == "check_running"
    assert log.notes == ()


def test_junit_iso_times_need_a_trace_start() -> None:
    log = parse_test_log(JUNIT, "junit")
    assert [s.t_s for s in log.steps] == [None] * 5
    assert log.notes == (
        "The test log has dates, but the trace has no start date, so its steps are not placed "
        "on the trace's time axis.",
    )


def test_junit_trace_time_property_and_suite_timestamp_estimates() -> None:
    xml = (
        '<testsuite timestamp="2026-10-10T09:00:10"><testcase name="a" time="1.5"/>'
        '<testcase name="b" time="0.25"><failure message="m"/></testcase></testsuite>'
    )
    log = parse_test_log(xml, None, trace_start_us=START)
    assert [(s.name, s.start_s, s.t_s) for s in log.steps] == [
        ("a", 10.0, 11.5),
        ("b", 11.5, 11.75),
    ]
    assert log.notes == (
        "Step times are estimated from the test suite's start time and the step durations.",
    )
    prop = (
        "<testsuite><testcase name='x'><properties>"
        "<property name='trace_time_s' value='3.25'/></properties>"
        "<failure>no message attribute\nmore</failure></testcase>"
        "<testcase name='y' trace_time_s='4'/></testsuite>"
    )
    log = parse_test_log(prop.encode(), "junit")
    assert [(s.name, s.t_s, s.message) for s in log.steps] == [
        ("x", 3.25, "no message attribute"),
        ("y", 4.0, None),
    ]


TEXT = """Bench log v2
[12.000] PASS crank_engine
12.600 FAIL check_engine_running: EngineState != RUN
2026-10-10T09:00:13.000 ERROR read_dtc: timeout
13.5  skipped  cleanup
garbage line 99 FAIL? no
"""


def test_text_log_grammar() -> None:
    log = parse_test_log(TEXT, "text", trace_start_us=START)
    got = [(s.name, s.status, s.t_s, s.message) for s in log.steps]
    assert got == [
        ("crank_engine", "passed", 12.0, None),
        ("check_engine_running", "failed", 12.6, "EngineState != RUN"),
        ("read_dtc", "error", 13.0, "timeout"),
        ("cleanup", "skipped", 13.5, None),
    ]
    assert log.format == "text" and log.failed_steps == 2
    assert parse_test_log(TEXT.encode("utf-8"), None).format == "text"  # detected


def test_step_count_is_bounded_but_the_first_failure_is_kept() -> None:
    lines = "".join(f"{i}.0 PASS step_{i}\n" for i in range(50)) + "60.0 FAIL last\n"
    log = parse_test_log(lines, "text", limits=Limits(max_test_steps=10))
    assert len(log.steps) == 10 and log.total_steps == 51
    assert log.first_failed is not None and log.first_failed.name == "last"


@pytest.mark.parametrize(
    ("source", "fmt", "message"),
    [
        ('<!DOCTYPE x [<!ENTITY a "b">]><testsuite/>', "junit", "DTD"),
        ('<?xml version="1.0"?>\n<!doctype x><testsuite/>', None, "DTD"),
        ("<testsuite><testcase name='a'>", "junit", "can't be read"),
        ("<testsuite></testsuite>", "junit", "no test cases"),
        ("just words\nno steps here\n", "text", "No test steps"),
        ("", None, "empty"),
        ("<a>" * 100 + "</a>" * 100, "junit", "nested deeper than"),
        ("x", "yaml", "Unknown test log format"),
    ],
)
def test_test_log_errors(source: str, fmt: str | None, message: str) -> None:
    with pytest.raises(TestLogError, match=message) as info:
        parse_test_log(source, fmt)  # type: ignore[arg-type]  # a wrong format on purpose
    assert info.value.hint


def test_test_log_size_and_line_limits() -> None:
    with pytest.raises(TestLogError, match="larger than the 100 byte limit"):
        parse_test_log("1.0 PASS a\n" * 20, "text", limits=Limits(max_test_log_bytes=100))
    with pytest.raises(TestLogError, match="line 2 is longer than"):
        parse_test_log("1.0 PASS a\n" + "x" * 70_000, "text")
    many = "<testsuite>" + "<testcase name='a'/>" * 200 + "</testsuite>"
    with pytest.raises(TestLogError, match="more than 100 XML elements"):
        parse_test_log(many, "junit", limits=Limits(max_test_log_elements=100))


def test_utf16_and_bom_junit() -> None:
    xml = '<?xml version="1.0" encoding="UTF-16"?><testsuite><testcase name="é"/></testsuite>'
    for data in (xml.encode("utf-16"), b"\xef\xbb\xbf" + xml.replace("UTF-16", "UTF-8").encode()):
        assert [s.name for s in parse_test_log(data, "junit").steps] == ["é"]

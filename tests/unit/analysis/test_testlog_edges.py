"""Test-log parsing at the edges (docs/tools/TRACE_TRIAGE.md §2): an ASC `date` line is only
read in the first 50 lines and only when its fields make a date; JUnit time attributes that are
neither numbers nor dates are ignored; a `trace_time_s` property overrides the attribute and
other properties are left alone."""

from __future__ import annotations

from benchwarden.analysis import parse_test_log
from benchwarden.analysis.testlog import asc_start_us, civil_us

START = civil_us(2026, 10, 10, 9, 0, 0, 0)
DATE = b"date Sat Oct 10 09:00:00.000 2026\n"


def test_asc_date_line_is_only_read_in_the_first_fifty_lines() -> None:
    assert asc_start_us(b"base hex\n" * 49 + DATE) == START
    assert asc_start_us(b"base hex\n" * 50 + DATE) is None


def test_asc_date_lines_with_impossible_fields_are_not_dates() -> None:
    assert asc_start_us(b"date Sat Foo 10 09:00:00.000 2026\n") is None  # no such month
    assert asc_start_us(b"date Sat Feb 30 09:00:00.000 2026\n") is None  # no such day
    assert asc_start_us(b"date Sat Oct 10 09:60:00.000 2026\n") is None  # minute 60
    assert asc_start_us(b"date Sat Oct 10 13:00:00.000 pm 2026\n") is None  # 13 pm
    assert asc_start_us(b"date Sat Oct 10 24:00:00.000 2026\n") is None  # hour 24
    assert asc_start_us(b"date Sat Oct 10 12:00:00.000 pm 2026\n") == START + 3 * 3_600_000_000


JUNIT = """<testsuite name="S" timestamp="soon">
  <testcase name="a" time="fast" timestamp="yesterday" trace_time_s="later"/>
  <testcase name="b" time="0.5" trace_time_s="2.5">
    <properties>
      <property name="trace_time_s" value="4.75"/>
      <property name="owner" value="bench"/>
    </properties>
  </testcase>
  <testcase name="c" time="0.5">
    <properties>
      <property name="timestamp" value="2026-10-10T09:00:10"/>
    </properties>
  </testcase>
</testsuite>
"""


def test_junit_times_that_are_neither_numbers_nor_dates_are_ignored() -> None:
    log = parse_test_log(JUNIT, "junit", trace_start_us=START)
    assert log.format == "junit" and log.notes == ()
    assert log.total_steps == 3 and log.failed_steps == 0 and log.first_failed is None
    a, b, c = log.steps
    assert (a.name, a.status, a.t_s, a.start_s) == ("a", "passed", None, None)
    assert (b.name, b.status, b.t_s, b.start_s) == ("b", "passed", 4.75, None)
    assert (c.name, c.status, c.t_s, c.start_s) == ("c", "passed", 10.5, 10.0)

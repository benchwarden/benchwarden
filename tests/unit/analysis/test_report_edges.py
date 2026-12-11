"""Report formatting at the edges (docs/tools/TRACE_TRIAGE.md §4): a signal scale that is not a
decimal fraction formats with 6 decimals, and a cycle-time change rounds its milliseconds to 3
decimals in `to_dict()`."""

from __future__ import annotations

from benchwarden.analysis.report import CycleChange, MessageRef, number


def test_a_scale_that_is_not_a_decimal_fraction_keeps_six_decimals() -> None:
    third = 1 / 3
    assert number(2 * third, third) == "0.666667"
    assert number(1.0, third) == "1"
    assert number(-third, third) == "-0.333333"
    assert number(0.25, 0.25) == "0.25"
    assert number(-1e-9, 0.25) == "0"


def test_cycle_change_rounds_its_milliseconds() -> None:
    change = CycleChange(MessageRef(0x100, False, "1", "Engine"), 10.1234, 20.9876)
    assert change.to_dict() == {
        "message": {"id": 256, "extended": False, "channel": "1", "name": "Engine"},
        "failing_ms": 10.123,
        "reference_ms": 20.988,
    }

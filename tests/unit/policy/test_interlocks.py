"""Interlock truth tables with three-valued logic (POL-6, INV-10, POLICY_SPEC §6.3)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from benchwarden.config.policy import Condition, Interlock
from benchwarden.core.policy.interlocks import (
    all_of,
    check_interlocks,
    condition_value,
)
from benchwarden.core.state import BenchLayout, BenchState, safe_projection
from tests.sim_project import sim_bench

T0 = datetime(2026, 10, 1, tzinfo=UTC)
LAYOUT = BenchLayout.from_bench(sim_bench())

FORBID = Interlock.model_validate(
    {
        "id": "no-short",
        "description": "K4 never closed while powered",
        "forbid": {
            "all": [
                {"state": "relays.K4", "eq": "closed"},
                {"state": "psu1.ch1.output", "eq": True},
            ]
        },
    }
)
REQUIRE = Interlock.model_validate(
    {
        "id": "ign-needs-bat",
        "require": {
            "when": [{"state": "relays.K2", "eq": "closed"}],
            "then": [{"state": "relays.K1", "eq": "closed"}],
        },
    }
)

U = None  # unknown


def state_with(values: dict[str, Any]) -> BenchState:
    """Safe projection with some keys set (value) or unknown (U)."""
    state = safe_projection(LAYOUT)
    known = {k: v for k, v in values.items() if v is not U}
    unknown = [k for k, v in values.items() if v is U]
    return state.with_commanded(known, T0).mark_unknown(unknown, T0)


def test_all_of_three_valued() -> None:
    assert all_of([True, True]) is True
    assert all_of([True, False, None]) is False
    assert all_of([True, None]) is None
    assert all_of([]) is True


# K4 closed?, output on?  -> violation code (None = no violation)
FORBID_TABLE = [
    ("closed", True, "INTERLOCK"),
    ("closed", False, None),
    ("closed", U, "UNKNOWN_STATE"),
    ("open", True, None),
    ("open", False, None),
    ("open", U, None),  # definitely false: one condition is false
    (U, True, "UNKNOWN_STATE"),
    (U, False, None),
    (U, U, "UNKNOWN_STATE"),
]


@pytest.mark.parametrize(("k4", "output", "expected"), FORBID_TABLE)
def test_forbid_truth_table(k4: str | None, output: bool | None, expected: str | None) -> None:
    state = state_with({"relays.K4": k4, "psu1.ch1.output": output})
    found = check_interlocks([FORBID], state)
    if expected is None:
        assert found == []
    else:
        (v,) = found
        assert v.code == expected
        assert v.interlock is FORBID
        unknown = [k for k, val in (("relays.K4", k4), ("psu1.ch1.output", output)) if val is U]
        assert list(v.unknown_keys) == unknown


# K2 (when), K1 (then) -> violation code
REQUIRE_TABLE = [
    ("closed", "closed", None),
    ("closed", "open", "INTERLOCK"),
    ("closed", U, "UNKNOWN_STATE"),
    ("open", "closed", None),
    ("open", "open", None),
    ("open", U, None),  # `when` definitely false
    (U, "closed", None),  # `then` definitely true
    (U, "open", "UNKNOWN_STATE"),
    (U, U, "UNKNOWN_STATE"),
]


@pytest.mark.parametrize(("k2", "k1", "expected"), REQUIRE_TABLE)
def test_require_truth_table(k2: str | None, k1: str | None, expected: str | None) -> None:
    found = check_interlocks([REQUIRE], state_with({"relays.K2": k2, "relays.K1": k1}))
    assert [v.code for v in found] == ([] if expected is None else [expected])


def test_all_violations_are_reported_in_policy_order() -> None:
    state = state_with(
        {"relays.K4": "closed", "psu1.ch1.output": True, "relays.K2": "closed", "relays.K1": "open"}
    )
    found = check_interlocks([FORBID, REQUIRE], state)
    assert [(v.interlock.id, v.code) for v in found] == [
        ("no-short", "INTERLOCK"),
        ("ign-needs-bat", "INTERLOCK"),
    ]


def _cond(**kw: Any) -> Condition:
    return Condition.model_validate(kw)


@pytest.mark.parametrize(
    ("cond", "expected"),
    [
        (_cond(state="psu1.ch1.voltage", eq=12.0), True),
        (_cond(state="psu1.ch1.voltage", eq=12), True),
        (_cond(state="psu1.ch1.voltage", ne=12.0), False),
        (_cond(state="psu1.ch1.voltage", lt=12.5), True),
        (_cond(state="psu1.ch1.voltage", le=12.0), True),
        (_cond(state="psu1.ch1.voltage", gt=12.0), False),
        (_cond(state="psu1.ch1.voltage", ge=12.0), True),
        (_cond(state="psu1.ch1.voltage", **{"in": [5.0, 12.0]}), True),
        (_cond(state="psu1.ch1.voltage", **{"in": [5.0]}), False),
        (_cond(state="relays.K1", ne="closed"), True),
        (_cond(state="psu1.ch1.output", eq=False), True),
        # A bool never equals a number, even though True == 1 in Python.
        (_cond(state="can0.periodic_tasks", eq=False), False),
        (_cond(state="psu1.ch1.output", eq=0), False),
        # Ordering a non-number is a type mismatch: unknown, never a silent pass.
        (_cond(state="relays.K1", gt=1.0), None),
        (_cond(state="psu1.ch1.voltage_meas", eq=1.0), None),  # unknown key
        (_cond(state="psu9.ch1.output", eq=True), None),  # key not on this bench
    ],
)
def test_condition_comparisons(cond: Condition, expected: bool | None) -> None:
    state = state_with({"psu1.ch1.voltage": 12.0, "relays.K1": "open"})
    assert condition_value(cond, state) is expected


def test_bench_energized_condition_is_three_valued() -> None:
    cond = _cond(state="bench.energized", eq=True)
    assert condition_value(cond, safe_projection(LAYOUT)) is False
    assert condition_value(cond, state_with({"relays.K1": "closed"})) is True
    assert condition_value(cond, state_with({"relays.K1": U})) is None


def test_key_missing_from_bench_counts_as_unknown() -> None:
    lock = Interlock.model_validate(
        {"id": "ghost", "forbid": {"all": [{"state": "psu9.ch1.output", "eq": True}]}}
    )
    (v,) = check_interlocks([lock], safe_projection(LAYOUT))
    assert (v.code, v.unknown_keys) == ("UNKNOWN_STATE", ("psu9.ch1.output",))


def test_type_mismatch_is_not_reported_as_unknown_key() -> None:
    lock = Interlock.model_validate(
        {"id": "hv", "forbid": {"all": [{"state": "relays.K1", "gt": 1.0}]}}
    )
    (v,) = check_interlocks([lock], safe_projection(LAYOUT))
    assert (v.code, v.unknown_keys) == ("UNKNOWN_STATE", ())

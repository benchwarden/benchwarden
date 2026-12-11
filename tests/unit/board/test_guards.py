"""The deterministic plan guards: limits, absolute maxima, unknown devices and points,
traceability. A violation is reported, never repaired."""

from __future__ import annotations

from benchwarden.board import guards
from benchwarden.board.bench import BenchInfo, OpLimits
from benchwarden.board.models import PlanSpec, TestBasis


def codes(spec: PlanSpec, basis: TestBasis, bench: BenchInfo) -> list[str]:
    return [v.code for v in guards.check_plan(spec, basis, bench)]


def first_set(spec: PlanSpec, case_id: str = "REQ-PWR-02"):  # type: ignore[no-untyped-def]
    case = next(c for c in spec.cases if c.id == case_id)
    return next(s for s in case.steps if s.op == "psu.set")


def test_canned_plan_passes_every_guard(spec: PlanSpec, basis: TestBasis, bench: BenchInfo) -> None:
    assert guards.check_plan(spec, basis, bench) == []


def test_clk_is_not_testable_without_a_counter(basis: TestBasis) -> None:
    clk = basis.requirement("REQ-CLK-01")
    assert clk is not None and not clk.testable


def test_voltage_above_policy_maximum_is_rejected(
    spec: PlanSpec, basis: TestBasis, bench: BenchInfo
) -> None:
    first_set(spec).voltage = 18.0  # below the 20 V abs max, above the 16.5 V policy max
    violations = guards.check_plan(spec, basis, bench)
    assert [v.code for v in violations] == ["LIMIT"]
    assert "16.5 V" in violations[0].message


def test_voltage_above_absolute_maximum_is_rejected(
    spec: PlanSpec, basis: TestBasis, bench: BenchInfo
) -> None:
    first_set(spec).voltage = 24.0
    assert set(codes(spec, basis, bench)) == {"ABS_MAX", "LIMIT"}


def test_absolute_maximum_wins_when_lower_than_policy(
    spec: PlanSpec, basis: TestBasis, bench: BenchInfo
) -> None:
    bk5 = next(a for a in basis.absolute_maximums if a.part == "BK5-1A")
    bk5.max = 15.0  # a lower-rated converter: 16.0 V cases must now be refused
    lim = guards.supply_limit(basis, bench, "psu1")
    assert lim.voltage_max == 15.0 and "BK5-1A" in lim.voltage_source
    assert "ABS_MAX" in codes(spec, basis, bench)


def test_ratings_behind_a_regulator_do_not_limit_the_supply(
    basis: TestBasis, bench: BenchInfo
) -> None:
    lim = guards.supply_limit(basis, bench, "psu1")
    assert lim.abs_max is not None and lim.abs_max.part == "BK5-1A"  # not LD33 (7 V)
    assert lim.voltage_max == 16.5


def test_missing_absolute_maximum_fails_closed(
    spec: PlanSpec, basis: TestBasis, bench: BenchInfo
) -> None:
    basis.absolute_maximums = [a for a in basis.absolute_maximums if not a.exposed_to_supply]
    assert "ABS_MAX" in codes(spec, basis, bench)


def test_current_limit_above_documented_constraint_is_rejected(
    spec: PlanSpec, basis: TestBasis, bench: BenchInfo
) -> None:
    first_set(spec).current_limit = 0.5
    violations = guards.check_plan(spec, basis, bench)
    assert [v.code for v in violations] == ["LIMIT"]
    assert "0.25 A" in violations[0].message


def test_negative_voltage_is_rejected(spec: PlanSpec, basis: TestBasis, bench: BenchInfo) -> None:
    first_set(spec).voltage = -1.0
    assert "LIMIT" in codes(spec, basis, bench)


def test_unknown_test_point_is_rejected(spec: PlanSpec, basis: TestBasis, bench: BenchInfo) -> None:
    case = next(c for c in spec.cases if c.id == "REQ-PWR-03")
    next(s for s in case.steps if s.op == "dmm.measure").point = "TP_CLK"
    violations = guards.check_plan(spec, basis, bench)
    assert [v.code for v in violations] == ["UNKNOWN_POINT"]
    assert "TP_CLK" in violations[0].message


def test_unknown_device_and_channel_are_rejected(
    spec: PlanSpec, basis: TestBasis, bench: BenchInfo
) -> None:
    case = next(c for c in spec.cases if c.id == "REQ-PWR-02")
    meas = next(s for s in case.steps if s.op == "dmm.measure")
    meas.device = "scope1"
    first_set(spec).channel = "ch2"
    got = codes(spec, basis, bench)
    assert "UNKNOWN_DEVICE" in got and "UNKNOWN_POINT" in got


def test_wrong_device_type_is_rejected(spec: PlanSpec, basis: TestBasis, bench: BenchInfo) -> None:
    case = next(c for c in spec.cases if c.id == "REQ-PWR-02")
    next(s for s in case.steps if s.op == "dmm.measure").device = "psu1"
    assert "UNKNOWN_DEVICE" in codes(spec, basis, bench)


def test_untestable_requirement_must_not_be_planned(
    spec: PlanSpec, basis: TestBasis, bench: BenchInfo
) -> None:
    extra = spec.cases[1].model_copy(deep=True)
    extra.id = extra.requirement_id = "REQ-CLK-01"
    spec.cases.append(extra)
    assert "TRACE" in codes(spec, basis, bench)


def test_missing_coverage_is_rejected(spec: PlanSpec, basis: TestBasis, bench: BenchInfo) -> None:
    spec.cases = [c for c in spec.cases if c.id != "REQ-PWR-03"]
    violations = guards.check_plan(spec, basis, bench)
    assert [(v.code, v.where) for v in violations] == [("COVERAGE", "REQ-PWR-03")]


def test_assert_must_name_its_criterion(spec: PlanSpec, basis: TestBasis, bench: BenchInfo) -> None:
    case = next(c for c in spec.cases if c.id == "REQ-PWR-02")
    for s in case.steps:
        if s.op == "assert":
            s.criterion_id = None
    got = codes(spec, basis, bench)
    assert "TRACE" in got and "COVERAGE" in got


def test_case_must_start_cold(spec: PlanSpec, basis: TestBasis, bench: BenchInfo) -> None:
    case = next(c for c in spec.cases if c.id == "REQ-PWR-02")
    case.steps = case.steps[2:]  # drop the leading psu.output off + wait
    assert "SEQUENCE" in codes(spec, basis, bench)


def test_assert_on_unsaved_variable_is_rejected(
    spec: PlanSpec, basis: TestBasis, bench: BenchInfo
) -> None:
    case = next(c for c in spec.cases if c.id == "REQ-PWR-02")
    next(s for s in case.steps if s.op == "assert").var = "nothing.value"
    assert "TRACE" in codes(spec, basis, bench)


def test_policy_op_not_allowed_is_rejected(
    spec: PlanSpec, basis: TestBasis, bench: BenchInfo
) -> None:
    bench.rules["dmm1"]["dmm.measure"] = OpLimits(allow=False)
    assert "NOT_ALLOWED" in codes(spec, basis, bench)


def test_bench_without_meter_makes_rail_requirements_untestable() -> None:
    from benchwarden.board.bench import parse_describe
    from benchwarden.board.fake import snb_test_basis

    from .conftest import snb_describe

    d = snb_describe()
    d["devices"] = [x for x in d["devices"] if x["id"] != "dmm1"]
    basis = snb_test_basis()
    overrides = dict(guards.check_testability(basis, parse_describe(d)))
    assert set(overrides) == {"REQ-PWR-02", "REQ-PWR-03", "REQ-PWR-06", "REQ-PWR-07"}
    assert "no instrument for dc voltage" in overrides["REQ-PWR-03"]


def test_uart_must_be_drained_before_power_up(
    spec: PlanSpec, basis: TestBasis, bench: BenchInfo
) -> None:
    case = next(c for c in spec.cases if c.id == "REQ-BOOT-01")
    case.steps = [s for s in case.steps if s.op != "serial.read"]
    violations = guards.check_plan(spec, basis, bench)
    assert [v.code for v in violations] == ["SEQUENCE"]
    assert "old output" in violations[0].message


def test_second_power_up_in_a_case_needs_its_own_drain(
    spec: PlanSpec, basis: TestBasis, bench: BenchInfo
) -> None:
    case = next(c for c in spec.cases if c.id == "REQ-PWR-01")
    reads = [i for i, s in enumerate(case.steps) if s.op == "serial.read"]
    del case.steps[reads[1]]  # the drain before the 16.0 V power-up
    assert codes(spec, basis, bench) == ["SEQUENCE"]

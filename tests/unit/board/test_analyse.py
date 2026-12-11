"""Requirement mapping and verdicts: every plan step result back to its criterion."""

from __future__ import annotations

from benchwarden.board.analyse import analyse, failure_brief, fmt_value
from benchwarden.board.models import PlanSpec, TestBasis, Verdict

from .runsim import nominal, simulate


def verdicts(results):  # type: ignore[no-untyped-def]
    return {r.requirement.id: r.verdict for r in results}


def test_all_nominal_passes_except_untestable(spec: PlanSpec, basis: TestBasis) -> None:
    report, ev = simulate(spec, nominal())
    v = verdicts(analyse(basis, spec, report, ev))
    assert v.pop("REQ-CLK-01") is Verdict.NOT_TESTED
    assert set(v.values()) == {Verdict.PASS}


def test_low_rail_fails_with_measured_value_and_evidence(spec: PlanSpec, basis: TestBasis) -> None:
    values = nominal() | {"v3v3": 3.17}
    report, ev = simulate(spec, values)
    results = {r.requirement.id: r for r in analyse(basis, spec, report, ev)}
    r = results["REQ-PWR-03"]
    assert r.verdict is Verdict.FAIL
    assert r.criteria[0].measured == "3.170 V"
    assert r.criteria[0].limits == "3.20 V to 3.40 V"
    assert r.evidence_steps == ["v3v3_min"]  # the max check never ran
    assert len(r.audit_seqs) == 1  # the dmm.measure's audit seq, not the assert's
    assert results["REQ-PWR-02"].verdict is Verdict.PASS
    assert results["REQ-PWR-02"].criteria[0].measured == "5.012 V"


def test_passing_current_is_shown_in_milliamps(spec: PlanSpec, basis: TestBasis) -> None:
    report, ev = simulate(spec, nominal())
    r = next(x for x in analyse(basis, spec, report, ev) if x.requirement.id == "REQ-PWR-04")
    assert (r.verdict, r.criteria[0].measured, r.criteria[0].limits) == (
        Verdict.PASS,
        "31.2 mA",
        "≤ 40.0 mA",
    )


def test_failed_criterion_fails_requirement_and_later_criteria_are_not_tested(
    spec: PlanSpec, basis: TestBasis
) -> None:
    report, ev = simulate(spec, nominal() | {"v5v0_9v": 0.02})
    r = next(x for x in analyse(basis, spec, report, ev) if x.requirement.id == "REQ-PWR-06")
    assert r.verdict is Verdict.FAIL
    assert [c.verdict for c in r.criteria] == [
        Verdict.FAIL,
        Verdict.NOT_TESTED,
        Verdict.NOT_TESTED,
    ]
    assert "earlier step" in (r.criteria[1].reason or "")


def test_silent_uart_fails_a_text_criterion(spec: PlanSpec, basis: TestBasis) -> None:
    report, ev = simulate(spec, nominal(), silent={"alive_9v"})
    r = next(x for x in analyse(basis, spec, report, ev) if x.requirement.id == "REQ-PWR-06")
    assert r.verdict is Verdict.FAIL
    assert r.criteria[2].measured == "no “SELFTEST PASS” within the window"


def test_failed_precondition_is_not_tested_not_fail(spec: PlanSpec, basis: TestBasis) -> None:
    report, ev = simulate(spec, nominal(), silent={"idle_ack"})
    r = next(x for x in analyse(basis, spec, report, ev) if x.requirement.id == "REQ-PWR-04")
    assert r.verdict is Verdict.NOT_TESTED
    assert (r.reason or "").startswith("Precondition idle_ack failed")


def test_bench_error_is_not_tested_not_fail(spec: PlanSpec, basis: TestBasis) -> None:
    report, ev = simulate(spec, nominal(), errors={"v5v0": "DRIVER_TIMEOUT"})
    r = next(x for x in analyse(basis, spec, report, ev) if x.requirement.id == "REQ-PWR-02")
    assert r.verdict is Verdict.NOT_TESTED
    assert "Bench error" in (r.reason or "")


def test_report_fallback_without_step_rows(spec: PlanSpec, basis: TestBasis) -> None:
    report, _ = simulate(spec, nominal() | {"v3v3": 3.17})
    results = {r.requirement.id: r for r in analyse(basis, spec, report, None)}
    assert results["REQ-PWR-03"].verdict is Verdict.FAIL
    assert results["REQ-PWR-03"].criteria[0].measured == "3.170 V"
    assert results["REQ-PWR-02"].verdict is Verdict.PASS
    assert results["REQ-PWR-02"].criteria[0].measured == "within limits"


def test_failure_brief_carries_values_for_the_model(spec: PlanSpec, basis: TestBasis) -> None:
    report, ev = simulate(spec, nominal() | {"v3v3": 3.17})
    brief = failure_brief(analyse(basis, spec, report, ev))
    assert brief.startswith("REQ-PWR-03:")
    assert "measured value: 3.1700" in brief and "REQ-PWR-02" not in brief


def test_value_formatting() -> None:
    assert fmt_value(3.2, "V") == "3.200 V"
    assert fmt_value(0.09, "A") == "90.0 mA"
    assert fmt_value(None, "V") == "—"

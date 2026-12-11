"""Findings derived from job results (spec §7) and the requirements x revisions grid.

The job results come from the canned SN-B plan run on paper (runsim) and the real analysis, so
the criterion results carry the same checks, step ids and audit seqs as a bench run's."""

from __future__ import annotations

from benchwarden.board.analyse import analyse
from benchwarden.board.findings import (
    Finding,
    JobResults,
    derive,
    limit_kind,
    near_limit,
    revision_grid,
    verdict_counts,
)
from benchwarden.board.models import Hypothesis, PlanSpec, RequirementResult, TestBasis, Verdict

from .runsim import nominal, simulate

T = "2026-11-27T10:00:00+00:00"


def results(
    spec: PlanSpec,
    basis: TestBasis,
    *,
    errors: dict[str, str] | None = None,
    **values: float,
) -> list[RequirementResult]:
    report, ev = simulate(spec, nominal() | values, errors=errors)
    return analyse(basis, spec, report, ev)


def job(job_id: str, rows: list[RequirementResult], at: str = T) -> JobResults:
    return JobResults(job_id=job_id, started_at=at, results=rows)


def by_id(findings: list[Finding]) -> dict[str, Finding]:
    return {f.id: f for f in findings}


# ------------------------------------------------------------------ near_limit
def test_near_limit_rule() -> None:
    assert near_limit(None, 90.0, 88.9) is True  # max only: >= 90 % of the maximum
    assert near_limit(None, 90.0, 80.0) is False
    assert near_limit(3.0, None, 3.2) is True  # min only: <= 110 % of the minimum
    assert near_limit(3.0, None, 3.5) is False
    assert near_limit(3.20, 3.40, 3.215) is True  # band: within 10 % of the width of an edge
    assert near_limit(3.20, 3.40, 3.385) is True
    assert near_limit(3.20, 3.40, 3.30) is False
    assert near_limit(None, None, 1.0) is False


def test_near_limit_measures_the_distance_to_a_limit_at_or_below_zero() -> None:
    """The margin is 10 % of |limit|. A max of 0 has none: only 0 is near. A negative max is
    near from max - 10 % of |max| up, and a min at or below 0 mirrors it."""
    assert near_limit(None, 0.0, 0.0) is True
    assert near_limit(None, 0.0, -0.001) is False
    assert near_limit(None, -10.0, -10.5) is True  # 0.5 below a max of -10: within 1.0
    assert near_limit(None, -10.0, -11.0) is True
    assert near_limit(None, -10.0, -11.5) is False
    assert near_limit(0.0, None, 0.0) is True
    assert near_limit(0.0, None, 0.001) is False
    assert near_limit(-10.0, None, -9.5) is True
    assert near_limit(-10.0, None, -8.5) is False


def test_near_limit_is_unchanged_for_positive_limits() -> None:
    """The same numbers as 90 % of a maximum and 110 % of a minimum, bit for bit."""
    for limit in (0.04, 0.09, 1.0, 3.3, 90.0, 500.0, 16_000_800.0):
        edge = 0.9 * limit
        assert near_limit(None, limit, edge) is True
        assert near_limit(None, limit, edge - 1e-12 * limit) is False
        top = 1.1 * limit
        assert near_limit(limit, None, top) is True
        assert near_limit(limit, None, top + 1e-12 * limit) is False


def test_limit_kind_comes_from_the_criterion(basis: TestBasis) -> None:
    kinds = {c.id: limit_kind(c) for r in basis.requirements for c in r.criteria}
    assert kinds["REQ-PWR-04a"] == "max"
    assert kinds["REQ-BOOT-01a"] == "max"  # a text criterion's within_ms
    assert "band" in kinds.values()
    crit = basis.requirements[0].criteria[0]
    at_least = crit.model_copy(update={"min": 1.0, "max": None, "quantity": "dc_voltage"})
    assert limit_kind(at_least) == "min"
    free = crit.model_copy(update={"min": None, "max": None, "quantity": "other"})
    assert limit_kind(free) is None
    text = crit.model_copy(update={"quantity": "uart_text", "within_ms": None})
    assert limit_kind(text) is None


def test_findings_carry_their_limit_kind(spec: PlanSpec, basis: TestBasis) -> None:
    rev_c = job("job_00000000000c", results(spec, basis, i_idle=0.0428, i_active=0.0889))
    found = by_id(derive([rev_c]))
    assert found["REQ-PWR-05a:near_limit"].limit_kind == "max"
    assert found["REQ-PWR-04a:fail"].limit_kind == "max"


def test_a_basis_names_its_repeated_criterion_ids(basis: TestBasis) -> None:
    """Finding ids are `<criterion id>:<kind>`. The model still reads such a basis (stored
    jobs keep their per-job report, Ruling 37); the pipeline and the findings refuse it."""
    assert basis.repeated_criterion_ids() == []
    data = basis.model_dump(mode="json")
    first = data["requirements"][0]["criteria"][0]["id"]
    data["requirements"][1]["criteria"][0]["id"] = first
    data["requirements"][2]["criteria"][0]["id"] = first
    assert TestBasis.model_validate(data).repeated_criterion_ids() == [first]


# ------------------------------------------------------------------ fail and new
def test_new_fail_against_previous_revision(spec: PlanSpec, basis: TestBasis) -> None:
    rev_b = job("job_00000000000b", results(spec, basis, i_idle=0.0363))
    rev_c = job("job_00000000000c", results(spec, basis, i_idle=0.0428, i_active=0.0889))
    found = by_id(derive([rev_c], [rev_b]))
    fail = found["REQ-PWR-04a:fail"]
    assert fail.kind == "fail" and fail.new is True
    assert (fail.requirement_id, fail.criterion_id) == ("REQ-PWR-04", "REQ-PWR-04a")
    assert fail.verdict == "FAIL"
    assert (fail.measured, fail.limits) == ("42.8 mA", "≤ 40.0 mA")
    assert fail.title == "Idle input current"
    assert fail.quote.startswith("At nominal input, in idle mode")
    assert fail.job_id == "job_00000000000c"
    assert fail.evidence_steps == ["i_idle_max"]
    assert len(fail.audit_seqs) == 1 and isinstance(fail.audit_seqs[0], int)
    assert fail.hypothesis is None and fail.next_check is None  # none in these results
    # no previous job anywhere, or a fail before as well: not new
    assert by_id(derive([rev_c]))["REQ-PWR-04a:fail"].new is False
    assert by_id(derive([rev_c], [rev_c]))["REQ-PWR-04a:fail"].new is False


def test_new_fail_against_previous_job_of_the_revision(spec: PlanSpec, basis: TestBasis) -> None:
    passing = job("job_000000000001", results(spec, basis))
    failing = job("job_000000000002", results(spec, basis, i_idle=0.0428))
    # the previous job of the revision decides, not the previous revision
    assert by_id(derive([passing, failing], [failing]))["REQ-PWR-04a:fail"].new is True
    assert by_id(derive([failing, failing], [passing]))["REQ-PWR-04a:fail"].new is False


def test_hypothesis_and_next_check_come_from_the_results(spec: PlanSpec, basis: TestBasis) -> None:
    rows = results(spec, basis, i_idle=0.0428, i_active=0.0889)
    pwr04 = next(r for r in rows if r.requirement.id == "REQ-PWR-04")
    pwr04.hypothesis = Hypothesis(
        requirement_id="REQ-PWR-04", text="The LED draws current.", next_check="Remove D5."
    )
    found = by_id(derive([job("job_00000000000c", rows)]))
    assert found["REQ-PWR-04a:fail"].hypothesis == "The LED draws current."
    assert found["REQ-PWR-04a:fail"].next_check == "Remove D5."
    assert found["REQ-PWR-05a:near_limit"].hypothesis is None


# ------------------------------------------------------------------ near limit
def test_near_limit_passes(spec: PlanSpec, basis: TestBasis) -> None:
    found = by_id(derive([job("job_00000000000c", results(spec, basis, i_active=0.0889))]))
    near = found["REQ-PWR-05a:near_limit"]
    assert (near.verdict, near.measured, near.new) == ("PASS", "88.9 mA", False)
    assert near.evidence_steps == ["i_active_max"]
    assert not any(
        f.kind == "near_limit" and f.criterion_id == "REQ-PWR-04a" for f in found.values()
    )
    # both limits: 3.297 V is in the middle of 3.20 V to 3.40 V, 3.215 V is near the minimum
    low = by_id(derive([job("job_000000000001", results(spec, basis, v3v3=3.215))]))
    assert "REQ-PWR-03a:near_limit" in low
    rail = low["REQ-PWR-03a:near_limit"]
    assert rail.evidence_steps == ["v3v3_min", "v3v3_max"]
    assert len(rail.audit_seqs) == 1  # both checks read the one dmm.measure
    assert "REQ-PWR-03a:near_limit" not in found


def test_near_limit_reads_the_check_value_not_the_display_string(
    spec: PlanSpec, basis: TestBasis
) -> None:
    rows = results(spec, basis)
    crit = next(r for r in rows if r.requirement.id == "REQ-PWR-05").criteria[0]
    crit.measured = "88.9 mA"  # the display string says near, the measured value does not
    assert "REQ-PWR-05a:near_limit" not in by_id(derive([job("job_000000000001", rows)]))


def test_text_criteria_near_limit_only_by_their_time_limit(
    spec: PlanSpec, basis: TestBasis
) -> None:
    """Ruling 17: `within_ms` is a maximum on the serial.expect latency; the text match itself
    never counts, and a text criterion without `within_ms` never does."""
    canned = derive([job("job_000000000001", results(spec, basis))])
    assert [f for f in canned if f.kind == "near_limit"] == []  # 212 ms of 500 ms

    rows = results(spec, basis)
    boot = next(r for r in rows if r.requirement.id == "REQ-BOOT-01").criteria[0]
    assert boot.criterion.quantity == "uart_text" and boot.criterion.within_ms == 500
    for check in boot.checks:
        check.measured = 495.0  # 99 % of the 500 ms window
    near = by_id(derive([job("job_000000000001", rows)]))
    assert [f.id for f in near.values() if f.kind == "near_limit"] == ["REQ-BOOT-01a:near_limit"]
    assert near["REQ-BOOT-01a:near_limit"].verdict == "PASS"
    [cell] = next(r for r in revision_grid([rows]) if r["requirement_id"] == "REQ-BOOT-01")[
        "criteria"
    ]
    assert cell["cells"][0]["value"] is None  # ms never mixes with the criterion's unit

    boot.criterion = boot.criterion.model_copy(update={"within_ms": None})
    found = derive([job("job_000000000001", rows)])
    assert [f for f in found if f.kind == "near_limit"] == []


# ------------------------------------------------------------------ flaky
def test_flaky_within_revision(spec: PlanSpec, basis: TestBasis) -> None:
    ok = results(spec, basis)
    bad = results(spec, basis, i_idle=0.0428)
    jobs = [job("job_000000000001", ok), job("job_000000000002", bad), job("job_000000000003", ok)]
    found = by_id(derive(jobs))
    flaky = found["REQ-PWR-04a:flaky"]
    assert (flaky.verdict, flaky.job_id, flaky.measured) == ("PASS", "job_000000000003", "31.2 mA")
    assert "REQ-PWR-04a:fail" not in found  # the latest job passed
    assert sum(f.kind == "flaky" for f in found.values()) == 1
    # a pass in the previous revision and a fail in this one is a change, not flakiness
    across = by_id(derive([job("job_000000000002", bad)], [job("job_000000000001", ok)]))
    assert "REQ-PWR-04a:flaky" not in across and across["REQ-PWR-04a:fail"].new is True


def test_flaky_when_passed_only_on_a_retry(spec: PlanSpec, basis: TestBasis) -> None:
    """Ruling 18: a PASS in a case that passed only on a retry (`case_status` "flaky")."""
    rows = results(spec, basis)
    pwr06 = next(r for r in rows if r.requirement.id == "REQ-PWR-06")
    pwr06.case_status = "flaky"
    found = by_id(derive([job("job_000000000001", rows)]))
    flaky = sorted(f.id for f in found.values() if f.kind == "flaky")
    assert flaky == ["REQ-PWR-06a:flaky", "REQ-PWR-06b:flaky", "REQ-PWR-06c:flaky"]
    assert found["REQ-PWR-06a:flaky"].verdict == "PASS"
    # a criterion that did not pass in that case is not flaky by the retry
    pwr06.criteria[2].verdict = Verdict.NOT_TESTED
    found = by_id(derive([job("job_000000000001", rows)]))
    assert "REQ-PWR-06c:flaky" not in found and "REQ-PWR-06a:flaky" in found


# ------------------------------------------------------------------ new: nearest PASS or FAIL
def test_new_skips_a_not_tested_previous_job(spec: PlanSpec, basis: TestBasis) -> None:
    passing = job("job_000000000001", results(spec, basis))
    untested = job("job_000000000002", results(spec, basis, errors={"i_idle": "DRIVER_TIMEOUT"}))
    failing = job("job_000000000003", results(spec, basis, i_idle=0.0428))
    assert by_id(derive([passing, untested, failing]))["REQ-PWR-04a:fail"].new is True


def test_new_skips_a_revision_without_a_counting_job(spec: PlanSpec, basis: TestBasis) -> None:
    """rev-c fails; rev-b has no counting job (nothing passed in), rev-a passed."""
    rev_a = job("job_00000000000a", results(spec, basis))
    rev_c = job("job_00000000000c", results(spec, basis, i_idle=0.0428))
    assert by_id(derive([rev_c], [rev_a]))["REQ-PWR-04a:fail"].new is True
    # a missing criterion in a nearer revision is skipped as well
    missing = [r for r in results(spec, basis) if r.requirement.id != "REQ-PWR-04"]
    rev_b = job("job_00000000000b", missing)
    assert by_id(derive([rev_c], [rev_b, rev_a]))["REQ-PWR-04a:fail"].new is True


def test_new_is_false_when_the_nearest_is_a_fail(spec: PlanSpec, basis: TestBasis) -> None:
    passing = job("job_000000000001", results(spec, basis))
    failing = job("job_000000000002", results(spec, basis, i_idle=0.0428))
    later = job("job_000000000003", results(spec, basis, i_idle=0.0428))
    assert by_id(derive([failing, later], [passing]))["REQ-PWR-04a:fail"].new is False
    assert by_id(derive([later], [failing, passing]))["REQ-PWR-04a:fail"].new is False


# ------------------------------------------------------------------ not tested
def test_not_tested_with_reason(spec: PlanSpec, basis: TestBasis) -> None:
    rows = results(spec, basis, errors={"v5v0": "DRIVER_TIMEOUT"})
    found = by_id(derive([job("job_000000000001", rows)]))
    clk = found["REQ-CLK-01a:not_tested"]
    assert clk.verdict == "NOT TESTED"
    assert clk.reason == "The bench has no frequency counter or oscilloscope to measure TP_CLK."
    assert clk.evidence_steps == [] and clk.audit_seqs == []
    rail = found["REQ-PWR-02a:not_tested"]
    assert "Bench error" in (rail.reason or "")
    assert [f.kind for f in found.values()].count("not_tested") == 2


def test_order_and_empty(spec: PlanSpec, basis: TestBasis) -> None:
    rows = results(spec, basis, i_idle=0.0428, i_active=0.0889)
    kinds = [f.kind for f in derive([job("job_000000000001", rows)])]
    assert kinds == ["fail", "near_limit", "not_tested"]
    assert derive([]) == []


# ------------------------------------------------------------------ the grid (Review Focus 4)
def test_missing_criterion_is_none_cell(spec: PlanSpec, basis: TestBasis) -> None:
    rev_b = results(spec, basis, i_idle=0.0363)
    pwr06 = next(r for r in rev_b if r.requirement.id == "REQ-PWR-06")
    pwr06.criteria = [c for c in pwr06.criteria if c.criterion.id != "REQ-PWR-06c"]
    rev_b = [r for r in rev_b if r.requirement.id != "REQ-FW-01"]
    rev_c = results(spec, basis, i_idle=0.0428)
    rows = {r["requirement_id"]: r for r in revision_grid([rev_b, rev_c, None])}
    cells = {c["criterion_id"]: c["cells"] for c in rows["REQ-PWR-06"]["criteria"]}
    assert cells["REQ-PWR-06c"][0] is None  # not in this revision, never a pass or a fail
    assert cells["REQ-PWR-06c"][1] is not None and cells["REQ-PWR-06c"][1]["verdict"] == "PASS"
    assert cells["REQ-PWR-06c"][2] is None  # a revision without a finished job
    assert rows["REQ-FW-01"]["criteria"][0]["cells"][0] is None
    idle = rows["REQ-PWR-04"]["criteria"][0]["cells"]
    assert idle[0] == {
        "verdict": "PASS",
        "measured": "36.3 mA",
        "limits": "≤ 40.0 mA",
        "value": 0.0363,
        "unit": "A",
        "near_limit": True,  # 36.3 mA is at least 90 % of 40.0 mA
    }
    assert idle[1] is not None and idle[1]["verdict"] == "FAIL" and idle[1]["value"] == 0.0428
    assert rows["REQ-PWR-04"]["title"] == "Idle input current"
    assert list(rows)[:2] == ["REQ-PWR-01", "REQ-PWR-02"]  # document order
    assert len(rows) == 12


def test_grid_cells_carry_near_limit(spec: PlanSpec, basis: TestBasis) -> None:
    """Ruling 23: a cell says whether its PASS is near a limit, by the findings rule, so the
    console never derives it from the display strings."""
    rev_b = results(spec, basis, i_idle=0.0300, i_active=0.0800)
    rev_c = results(spec, basis, i_idle=0.0428, i_active=0.0889)
    rows = {r["requirement_id"]: r for r in revision_grid([rev_b, rev_c])}

    def cells(req: str) -> list[dict[str, object] | None]:
        return list(rows[req]["criteria"][0]["cells"])

    active_b, active_c = cells("REQ-PWR-05")
    assert active_c is not None and active_c["verdict"] == "PASS"
    assert active_c["near_limit"] is True  # 88.9 mA of 90.0 mA
    assert active_b is not None and active_b["near_limit"] is False  # 80.0 mA, under 90 %
    idle_c = cells("REQ-PWR-04")[1]
    assert idle_c is not None and idle_c["verdict"] == "FAIL" and idle_c["near_limit"] is False
    clk = cells("REQ-CLK-01")[1]
    assert clk is not None and clk["verdict"] == "NOT TESTED" and clk["near_limit"] is False
    # a text criterion counts through its within_ms latency (Ruling 17)
    boot = next(r for r in rev_c if r.requirement.id == "REQ-BOOT-01").criteria[0]
    for check in boot.checks:
        check.measured = 495.0
    [late] = next(r for r in revision_grid([rev_c]) if r["requirement_id"] == "REQ-BOOT-01")[
        "criteria"
    ][0]["cells"]
    assert late is not None and late["near_limit"] is True and late["value"] is None


def test_not_tested_never_counts_as_pass(spec: PlanSpec, basis: TestBasis) -> None:
    rows = results(spec, basis, i_idle=0.0428)
    assert verdict_counts(rows) == {"PASS": 10, "FAIL": 1, "NOT TESTED": 1}
    erred = results(spec, basis, errors={"v5v0": "DRIVER_TIMEOUT"})
    assert verdict_counts(erred) == {"PASS": 10, "FAIL": 0, "NOT TESTED": 2}
    [clk] = [r for r in revision_grid([rows]) if r["requirement_id"] == "REQ-CLK-01"]
    cell = clk["criteria"][0]["cells"][0]
    assert cell is not None and cell["verdict"] == "NOT TESTED" and cell["value"] is None
    # NOT TESTED in the previous job is not a pass: the fail that follows is not new
    failing = results(spec, basis, i_idle=0.0428)
    untested = results(spec, basis, errors={"i_idle": "DRIVER_TIMEOUT"})
    found = by_id(derive([job("job_000000000001", untested), job("job_000000000002", failing)]))
    assert found["REQ-PWR-04a:fail"].new is False
    assert "REQ-PWR-04a:flaky" not in found

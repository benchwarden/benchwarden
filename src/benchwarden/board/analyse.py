"""Step 5: map every plan step result back to its requirement and decide the verdicts.

Deterministic: the verdict of a criterion comes from BenchWarden's own step results (an assert or
a serial.expect passed or failed on the bench). The model never decides a verdict; it only writes
the hypothesis paragraph for a FAIL afterwards.

Rules:
- a requirement the bench can't test is NOT TESTED, with the reason;
- a criterion is FAIL when one of its checks failed, PASS when all its checks passed, and NOT
  TESTED when a check did not run (an earlier step failed, a bench error, a denied command);
- a requirement is FAIL if any criterion failed, PASS if all passed, else NOT TESTED. A case that
  stopped on a precondition (for example the mode answer before a current measurement) or on a
  bench error is NOT TESTED, never FAIL: bench problems are kept apart from board failures.
"""

from __future__ import annotations

from typing import Any

from benchwarden.board.evidence import RunEvidence
from benchwarden.board.models import (
    CheckResult,
    Criterion,
    CriterionResult,
    PlanCase,
    PlanSpec,
    PlanStep,
    Requirement,
    RequirementResult,
    TestBasis,
    Verdict,
)

COMPARE_WORDS = {"lt": "<", "le": "≤", "gt": ">", "ge": "≥", "eq": "=", "ne": "≠"}


# ------------------------------------------------------------------ formatting
def fmt_value(value: Any, unit: str | None) -> str:
    """A measured value with its unit (DESIGN.md §6: space before the unit, leading zero)."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return "—" if value is None else str(value)
    v = float(value)
    match (unit or "").strip():
        case "A":
            return f"{v * 1000:.1f} mA" if abs(v) < 1 else f"{v:.3f} A"
        case "V":
            return f"{v:.3f} V"
        case "Hz":
            return f"{v:,.0f} Hz".replace(",", " ")
        case "ms":
            return f"{v:.0f} ms"
        case "":
            return f"{v:g}"
        case other:
            return f"{v:g} {other}"


def fmt_limit(value: float, unit: str | None) -> str:
    match (unit or "").strip():
        case "A":
            return f"{value * 1000:.1f} mA" if abs(value) < 1 else f"{value:.3f} A"
        case "V":
            return f"{value:.2f} V"
        case "Hz":
            return f"{value:,.0f} Hz".replace(",", " ")
        case _:
            return f"{value:g} {unit or ''}".strip()


def criterion_limits(c: Criterion) -> str:
    if c.quantity == "uart_text":
        text = f"“{c.expected_text}”" if c.expected_text else "text"
        return f"{text} within {c.within_ms} ms" if c.within_ms else text
    if c.min is not None and c.max is not None:
        return f"{fmt_limit(c.min, c.unit)} to {fmt_limit(c.max, c.unit)}"
    if c.max is not None:
        return f"≤ {fmt_limit(c.max, c.unit)}"
    if c.min is not None:
        return f"≥ {fmt_limit(c.min, c.unit)}"
    return "—"


def condition_text(c: Criterion) -> str:
    parts = []
    if c.condition.input_voltage_v is not None:
        parts.append(f"VIN {c.condition.input_voltage_v:.1f} V")
    if c.condition.mode:
        parts.append(f"{c.condition.mode} mode")
    if c.condition.note:
        parts.append(c.condition.note)
    return ", ".join(parts)


# ------------------------------------------------------------------ mapping
def _case_for(report: dict[str, Any], case_id: str) -> dict[str, Any] | None:
    cases = [c for c in report.get("cases") or [] if isinstance(c, dict)]
    exact = [c for c in cases if c.get("name") == case_id]
    if exact:
        return exact[-1]
    prefixed = [c for c in cases if str(c.get("name", "")).startswith(case_id)]
    return prefixed[-1] if prefixed else None


def _measure_step(case: PlanCase, assert_step: PlanStep) -> PlanStep | None:
    prefix = (assert_step.var or "").split(".", 1)[0]
    return next((s for s in case.steps if s.id == prefix and s.op.endswith(".measure")), None)


def _unit_of(var: str | None, crit: Criterion) -> str | None:
    if var and var.endswith(".current"):
        return "A"
    if var and (var.endswith(".voltage") or var.endswith(".value")):
        return crit.unit or "V"
    return crit.unit


def _check(
    step: PlanStep,
    case: PlanCase,
    crit: Criterion,
    case_idx: int | None,
    evidence: RunEvidence | None,
    case_report: dict[str, Any] | None,
) -> CheckResult:
    measure = _measure_step(case, step) if step.op == "assert" else None
    row = evidence.step(case_idx, step.id or "") if evidence and case_idx is not None else None
    mrow = (
        evidence.step(case_idx, measure.id or "")
        if evidence and measure and case_idx is not None
        else None
    )
    result = CheckResult(
        step_id=step.id or "",
        criterion_id=crit.id,
        op=step.op,
        status="not_run",
        measure_step_id=measure.id if measure else None,
    )
    if step.op == "assert":
        result.unit = _unit_of(step.var, crit)
        result.limit = f"{COMPARE_WORDS.get(str(step.compare), step.compare)} " + (
            fmt_limit(float(step.value), result.unit)
            if isinstance(step.value, int | float)
            else str(step.value)
        )
    else:
        result.limit = f"“{crit.expected_text}” within {step.within_ms} ms"
    failure = (case_report or {}).get("failure") or {}
    if row is not None:
        result.status = row.status
        result.audit_seq = mrow.audit_seq if mrow else row.audit_seq
        result.message = row.data.get("message") or None
        if step.op == "assert":
            result.measured = row.data.get("value", row.data.get("observed"))
        elif row.status == "ok":
            result.measured = row.data.get("latency_ms")
            result.unit = "ms"
    elif failure.get("step_id") == step.id:  # report fallback: only the failing step is known
        result.status = (
            "failed"
            if str(failure.get("code", "")).startswith(("assert", "serial.expect"))
            else "error"
        )
        result.measured = failure.get("observed")
        result.message = failure.get("message")
    elif case_report and case_report.get("status") == "passed":
        result.status = "ok"
    return result


def _criterion(
    crit: Criterion,
    case: PlanCase | None,
    case_idx: int | None,
    evidence: RunEvidence | None,
    case_report: dict[str, Any] | None,
) -> CriterionResult:
    out = CriterionResult(criterion=crit, verdict=Verdict.NOT_TESTED, limits=criterion_limits(crit))
    if case is None:
        out.reason = "Not planned."
        return out
    checks = [
        _check(s, case, crit, case_idx, evidence, case_report)
        for s in case.steps
        if s.criterion_id == crit.id
    ]
    out.checks = checks
    if not checks:
        out.reason = "No check step in the plan."
        return out
    failed = [c for c in checks if c.status == "failed"]
    if failed:
        out.verdict = Verdict.FAIL
        first = failed[0]
        out.measured = _measured_text(first, crit)
    elif all(c.status == "ok" for c in checks):
        out.verdict = Verdict.PASS
        out.measured = _measured_text(checks[0], crit)
    else:
        bad = next((c for c in checks if c.status != "ok"), checks[0])
        out.reason = (
            "Did not run: an earlier step of the case stopped it."
            if bad.status in ("not_run", "skipped")
            else f"Bench error on {bad.step_id}: {bad.message or bad.status}."
        )
    return out


def _measured_text(check: CheckResult, crit: Criterion) -> str:
    if check.op == "serial.expect":
        if check.status == "ok":
            ms = check.measured
            return f"matched after {ms:.0f} ms" if isinstance(ms, int | float) else "matched"
        return f"no “{crit.expected_text}” within the window"
    if check.measured is None:
        return "within limits" if check.status == "ok" else "—"
    return fmt_value(check.measured, check.unit)


def analyse(
    basis: TestBasis,
    spec: PlanSpec,
    report: dict[str, Any],
    evidence: RunEvidence | None,
) -> list[RequirementResult]:
    """A verdict per requirement of the test basis, in document order."""
    cases = {c.requirement_id: c for c in spec.cases}
    results: list[RequirementResult] = []
    for req in basis.requirements:
        results.append(_requirement(req, cases.get(req.id), report, evidence))
    return results


def _requirement(
    req: Requirement,
    case: PlanCase | None,
    report: dict[str, Any],
    evidence: RunEvidence | None,
) -> RequirementResult:
    if not req.testable:
        return RequirementResult(
            requirement=req,
            verdict=Verdict.NOT_TESTED,
            reason=req.untestable_reason or "Not testable on this bench.",
            criteria=[
                CriterionResult(
                    criterion=c,
                    verdict=Verdict.NOT_TESTED,
                    limits=criterion_limits(c),
                    reason=req.untestable_reason,
                )
                for c in req.criteria
            ],
        )
    case_report = _case_for(report, case.id) if case else None
    case_idx = int(case_report["idx"]) if case_report and "idx" in case_report else None
    crits = [_criterion(c, case, case_idx, evidence, case_report) for c in req.criteria]
    res = RequirementResult(
        requirement=req,
        verdict=Verdict.NOT_TESTED,
        criteria=crits,
        case_status=(case_report or {}).get("status"),
    )
    for c in crits:
        for ch in c.checks:
            if ch.step_id and ch.status != "not_run":
                res.evidence_steps.append(ch.step_id)
            if ch.audit_seq is not None and ch.audit_seq not in res.audit_seqs:
                res.audit_seqs.append(ch.audit_seq)
    if any(c.verdict is Verdict.FAIL for c in crits):
        res.verdict = Verdict.FAIL
    elif crits and all(c.verdict is Verdict.PASS for c in crits):
        res.verdict = Verdict.PASS
    else:
        res.reason = _not_tested_reason(case, case_report, crits)
    return res


def _not_tested_reason(
    case: PlanCase | None, case_report: dict[str, Any] | None, crits: list[CriterionResult]
) -> str:
    if case is None:
        return "Not planned."
    if case_report is None:
        return "The case did not run."
    failure = case_report.get("failure") or {}
    status = case_report.get("status")
    if failure:
        step = failure.get("step_id")
        planned = next((s for s in case.steps if s.id == step), None)
        if planned is not None and planned.criterion_id is None and status == "failed":
            return f"Precondition {step} failed: {failure.get('message') or failure.get('code')}."
        if status == "error":
            return (
                f"Bench error ({case_report.get('classification') or 'error'}) at {step}: "
                f"{failure.get('message') or failure.get('code')}."
            )
    if status in ("skipped", "aborted"):
        return f"The case was {status}."
    reasons = [c.reason for c in crits if c.reason]
    return reasons[0] if reasons else f"Case status {status}."


# ------------------------------------------------------------------ hypothesis input
def failure_brief(results: list[RequirementResult]) -> str:
    """The evidence of every FAIL as plain text, one block per requirement (for the model)."""
    blocks = []
    for r in results:
        if r.verdict is not Verdict.FAIL:
            continue
        lines = [f"{r.requirement.id}: {r.requirement.source_quote}"]
        for c in r.criteria:
            lines.append(
                f"  criterion {c.criterion.id} ({condition_text(c.criterion)}): "
                f"{c.criterion.description}; limit {c.limits}; result {c.verdict.value}; "
                f"measured {c.measured}"
            )
        bad = next((c for c in r.criteria if c.verdict is Verdict.FAIL), None)
        if bad:
            lines.append(f"  failed check: {bad.criterion.id} at {bad.criterion.point}")
            lines.append(f"  condition: {condition_text(bad.criterion)}")
            lines.append(f"  measured: {bad.measured}")
            value = next(
                (ch.measured for ch in bad.checks if isinstance(ch.measured, int | float)),
                None,
            )
            if value is not None and bad.criterion.quantity != "uart_text":
                lines.append(f"  measured value: {float(value):.4f}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)

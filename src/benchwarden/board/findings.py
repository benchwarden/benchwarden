"""Findings derived from the job results of a board revision, and the requirements x revisions
grid (spec §7). Computed on request from `results.json` of finished jobs, never stored.

A criterion is matched across jobs and revisions on its requirement id and criterion id. The
kinds, all read from the latest job of the revision unless stated:

- fail: the criterion is FAIL. It is new when its nearest earlier verdict that is PASS or FAIL
  is a PASS: the earlier jobs of the revision newest first, then the earlier revisions nearest
  first (each one's jobs newest first). NOT TESTED and missing cells are skipped;
- near_limit: a criterion that passed with its measured value near a limit (`near_limit`). A
  numeric criterion uses its min and max; a text criterion counts only through its time limit
  `within_ms`, as a maximum on the serial.expect latency (`text_latency_ms`), never through the
  text match. The values are the numbers the checks recorded, never parsed from the display
  string. `limit_kind` names the rule that applies ("max", "min" or "band"), from the
  criterion, so no reader parses it from the limits text;
- flaky: within the revision's jobs the criterion both passed and failed, or it passed in a case
  that passed only on a retry (`case_status` "flaky"). Board plans do not retry today, so the
  retry part can't fire yet;
- not_tested: the criterion is NOT TESTED, with its reason (the requirement's when the whole
  requirement is NOT TESTED, as it names the cause, else the criterion's).

Hypothesis and next check come from the validator's hypothesis for a failed requirement, and only
on fail findings; evidence steps and audit seqs are those of the criterion's checks.

`decision` is the stored decision that applies to the finding (board/signoff.py), or None.
`derive` leaves it None; `signoff.with_decisions` fills it in.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from benchwarden.board.models import Criterion, CriterionResult, RequirementResult, Verdict
from benchwarden.board.signoff import Decision

Kind = Literal["fail", "near_limit", "flaky", "not_tested"]
LimitKind = Literal["max", "min", "band"]
KINDS: tuple[Kind, ...] = ("fail", "near_limit", "flaky", "not_tested")
NEAR = 0.1  # 10 % of the limit, or of the band width


@dataclass(frozen=True)
class JobResults:
    """The results of one finished validation job."""

    job_id: str
    started_at: str
    results: list[RequirementResult]


@dataclass(frozen=True)
class Finding:
    id: str
    kind: Kind
    requirement_id: str
    criterion_id: str
    title: str
    quote: str
    limits: str
    measured: str
    verdict: str
    new: bool
    reason: str | None
    hypothesis: str | None
    next_check: str | None
    job_id: str
    evidence_steps: list[str]
    audit_seqs: list[int]
    decision: Decision | None = None
    # the near-limit rule of the criterion (`limit_kind`); None for a criterion without limits
    limit_kind: LimitKind | None = None


def near_limit(minimum: float | None, maximum: float | None, measured: float) -> bool:
    """True when `measured` is near a limit, by its distance to the limit: with a maximum only,
    at least `max - 10 % of |max|`; with a minimum only, at most `min + 10 % of |min|`; with
    both, within 10 % of the band width of either edge. For a positive limit that is 90 % of
    the maximum or 110 % of the minimum. A limit of 0 has no margin: only 0 itself is near."""
    if minimum is not None and maximum is not None:
        margin = NEAR * (maximum - minimum)
        return measured - minimum <= margin or maximum - measured <= margin
    if maximum is not None:
        # (1 - NEAR) * max for a positive one: the same number as before, bit for bit
        floor = (1 - NEAR) * maximum if maximum > 0 else maximum - NEAR * abs(maximum)
        return measured >= floor
    if minimum is not None:
        ceiling = (1 + NEAR) * minimum if minimum > 0 else minimum + NEAR * abs(minimum)
        return measured <= ceiling
    return False


def limit_kind(crit: Criterion) -> LimitKind | None:
    """The near-limit rule that applies to a criterion: "band" with a min and a max, "max" or
    "min" with one of them, and "max" for a text criterion with a time limit (`within_ms`, a
    maximum on the latency). None when it has no limit a value can be near."""
    if crit.quantity == "uart_text":
        return "max" if crit.within_ms is not None else None
    if crit.min is not None and crit.max is not None:
        return "band"
    if crit.max is not None:
        return "max"
    return "min" if crit.min is not None else None


def measured_value(c: CriterionResult) -> float | None:
    """The number the criterion's first assert check measured, in the criterion's unit; None for
    a text criterion, a check without a number or a check in another unit."""
    if c.criterion.quantity == "uart_text":
        return None
    for check in c.checks:
        value = check.measured
        if check.op != "assert" or isinstance(value, bool) or not isinstance(value, int | float):
            continue
        if check.unit != c.criterion.unit:
            return None
        return float(value)
    return None


def text_latency_ms(c: CriterionResult) -> float | None:
    """The largest latency, in ms, of the text criterion's serial.expect checks that matched;
    None for a criterion that is not text, has no `within_ms`, or has no such number."""
    if c.criterion.quantity != "uart_text" or c.criterion.within_ms is None:
        return None
    latencies = [
        float(ch.measured)
        for ch in c.checks
        if ch.op == "serial.expect"
        and ch.status == "ok"
        and ch.unit == "ms"
        and isinstance(ch.measured, int | float)
        and not isinstance(ch.measured, bool)
    ]
    return max(latencies) if latencies else None


def _is_near_limit(c: CriterionResult) -> bool:
    """The near-limit rule of `limit_kind` applied to the number the checks recorded."""
    crit = c.criterion
    if limit_kind(crit) is None:
        return False
    if crit.quantity == "uart_text":
        latency = text_latency_ms(c)
        return latency is not None and near_limit(None, float(crit.within_ms or 0), latency)
    value = measured_value(c)
    return value is not None and near_limit(crit.min, crit.max, value)


Key = tuple[str, str]


def _cells(
    results: list[RequirementResult],
) -> dict[Key, tuple[RequirementResult, CriterionResult]]:
    return {(r.requirement.id, c.criterion.id): (r, c) for r in results for c in r.criteria}


def _verdict(job: JobResults | None, key: Key) -> Verdict | None:
    if job is None:
        return None
    found = _cells(job.results).get(key)
    return found[1].verdict if found else None


def _finding(
    kind: Kind,
    req: RequirementResult,
    crit: CriterionResult,
    job_id: str,
    *,
    new: bool = False,
) -> Finding:
    hyp = req.hypothesis if kind == "fail" else None
    reason = None
    if crit.verdict is Verdict.NOT_TESTED:  # the requirement's reason names the cause
        reason = (req.reason if req.verdict is Verdict.NOT_TESTED else None) or crit.reason
    return Finding(
        id=f"{crit.criterion.id}:{kind}",
        kind=kind,
        requirement_id=req.requirement.id,
        criterion_id=crit.criterion.id,
        title=req.requirement.title,
        quote=req.requirement.source_quote,
        limits=crit.limits,
        measured=crit.measured,
        verdict=crit.verdict.value,
        new=new,
        reason=reason,
        hypothesis=hyp.text if hyp else None,
        next_check=hyp.next_check if hyp else None,
        job_id=job_id,
        evidence_steps=[ch.step_id for ch in crit.checks if ch.step_id and ch.status != "not_run"],
        # a min and a max check of one measurement share its audit seq: listed once
        audit_seqs=list(
            dict.fromkeys(ch.audit_seq for ch in crit.checks if ch.audit_seq is not None)
        ),
        limit_kind=limit_kind(crit.criterion),
    )


def _was_pass(key: Key, history: Iterable[JobResults]) -> bool:
    """True when the nearest verdict of `key` in `history` (nearest first) that is PASS or FAIL
    is a PASS. NOT TESTED and missing cells are skipped."""
    for job in history:
        verdict = _verdict(job, key)
        if verdict in (Verdict.PASS, Verdict.FAIL):
            return verdict is Verdict.PASS
    return False


def derive(jobs: list[JobResults], earlier: Sequence[JobResults] = ()) -> list[Finding]:
    """The findings of a revision from its finished jobs (oldest first) and the finished jobs of
    the earlier revisions, nearest revision first and each revision's jobs newest first. Ordered
    by kind (fail, near_limit, flaky, not_tested), then in document order."""
    if not jobs:
        return []
    latest = jobs[-1]
    history = [*reversed(jobs[:-1]), *earlier]  # nearest first
    out: dict[Kind, list[Finding]] = {k: [] for k in KINDS}
    for req in latest.results:
        for crit in req.criteria:
            key = (req.requirement.id, crit.criterion.id)
            if crit.verdict is Verdict.FAIL:
                new = _was_pass(key, history)
                out["fail"].append(_finding("fail", req, crit, latest.job_id, new=new))
            elif crit.verdict is Verdict.NOT_TESTED:
                out["not_tested"].append(_finding("not_tested", req, crit, latest.job_id))
            elif _is_near_limit(crit):
                out["near_limit"].append(_finding("near_limit", req, crit, latest.job_id))
    # flaky: PASS and FAIL across the revision's jobs, or a PASS in a case that passed only on
    # a retry; shown as the latest job that has the criterion
    seen: dict[Key, set[Verdict]] = {}
    retried: set[Key] = set()
    last: dict[Key, tuple[RequirementResult, CriterionResult, str]] = {}
    for job in jobs:
        for key, (req, crit) in _cells(job.results).items():
            seen.setdefault(key, set()).add(crit.verdict)
            last[key] = (req, crit, job.job_id)
            if req.case_status == "flaky" and crit.verdict is Verdict.PASS:
                retried.add(key)
    in_latest = _cells(latest.results)
    order = [*in_latest, *(k for k in seen if k not in in_latest)]
    for key in order:
        if {Verdict.PASS, Verdict.FAIL} <= seen[key] or key in retried:
            req, crit, job_id = last[key]
            out["flaky"].append(_finding("flaky", req, crit, job_id))
    return [f for k in KINDS for f in out[k]]


def verdict_counts(results: list[RequirementResult]) -> dict[str, int]:
    """Requirements per verdict; NOT TESTED is its own count, never a pass."""
    counts = {v.value: 0 for v in (Verdict.PASS, Verdict.FAIL, Verdict.NOT_TESTED)}
    for r in results:
        counts[r.verdict.value] += 1
    return counts


def revision_grid(columns: list[list[RequirementResult] | None]) -> list[dict[str, Any]]:
    """The requirements x revisions grid: one column per revision (its latest finished job's
    results, None without one), one row per requirement and criterion seen in any column, in
    the order of the latest column that has it. A criterion missing from a column is a None
    cell ("not in this revision"); a cell holds the verdict, the measured and limit text, the
    measured number (`measured_value`), the criterion's unit and `near_limit`: True for a PASS
    near a limit by the findings rule (`_is_near_limit`, which also covers a text criterion's
    `within_ms` latency), so no client derives it from the display strings."""
    titles: dict[str, str] = {}
    criteria: dict[str, list[str]] = {}
    for results in reversed(columns):  # the latest revision's order first, then older ones
        for r in results or []:
            titles.setdefault(r.requirement.id, r.requirement.title)
            ids = criteria.setdefault(r.requirement.id, [])
            ids.extend(c.criterion.id for c in r.criteria if c.criterion.id not in ids)
    cells = [_cells(results) if results is not None else {} for results in columns]

    def cell(found: tuple[RequirementResult, CriterionResult] | None) -> dict[str, Any] | None:
        if found is None:
            return None
        c = found[1]
        return {
            "verdict": c.verdict.value,
            "measured": c.measured,
            "limits": c.limits,
            "value": measured_value(c),
            "unit": c.criterion.unit,
            "near_limit": c.verdict is Verdict.PASS and _is_near_limit(c),
        }

    return [
        {
            "requirement_id": rid,
            "title": titles[rid],
            "criteria": [
                {"criterion_id": cid, "cells": [cell(col.get((rid, cid))) for col in cells]}
                for cid in crit_ids
            ],
        }
        for rid, crit_ids in criteria.items()
    ]


__all__ = [
    "Finding",
    "JobResults",
    "LimitKind",
    "derive",
    "limit_kind",
    "measured_value",
    "near_limit",
    "revision_grid",
    "text_latency_ms",
    "verdict_counts",
]

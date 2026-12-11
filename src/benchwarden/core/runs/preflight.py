"""Plan preflight (ARCHITECTURE §10.3, POLICY_SPEC §7.3/§7.5, RUN-3, RUN-14, INV-12).

Walks setup -> every case instance (steps, then its `recover` steps) -> teardown on a projected
state that starts from the bench's **safe-state projection**, and evaluates every device step
with the policy engine in `preflight` mode (run context, the `unattended` flag, time windows at
the planned start, no rate-limit tokens):
- observation steps are evaluated as the reads they are made of: `can.expect` /
  `can.expect_absent` as `can.read` on their bus, `serial.expect` as `serial.read`;
- the plan's captures are evaluated as `can.read` / `psu.measure` on their devices;
- an allowed or approval-needing actuation moves the projected state on; a denied one doesn't.

Then `run.start` itself is evaluated (runs allowed, mode, unattended, deadline, time windows,
and whether a human plan approval is needed, including for every step that needs approval).

Valid = no step denied and `run.start` not denied. A plan whose steps need approval is valid but
needs plan approval: the approval covers them, so an unattended run never waits for a human
mid-run (RUN-14). Steps are still re-checked when they execute (INV-12).

Estimates: `estimated_duration_s` (waits + observation windows + a small per-command overhead),
`max_duration_s` (an upper bound with every step's timeout and every retry), the energized time,
and a warning when the plan's command rate would exceed a rule's rate limit.

Pure: no I/O. The engine reads the clock once per evaluation.
"""

from __future__ import annotations

import contextlib
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any

from benchwarden.clock import Clock
from benchwarden.config.types import parse_duration
from benchwarden.core.commands import Command, Origin
from benchwarden.core.policy import (
    CompiledPolicy,
    EvalContext,
    EvalMode,
    Outcome,
    Principal,
    RunContext,
    evaluate,
)
from benchwarden.core.policy.decision import Reason
from benchwarden.core.runs.model import ExpandedPlan, ExpandedStep
from benchwarden.core.state import BenchState, safe_projection

COMMAND_OVERHEAD_S = 0.05  # typical executor + driver time of one command (for the estimate)
CAPTURE_PROBE_MS = 100
SERIAL_EXPECT_BYTES = 65536


@dataclass
class PreflightResult:
    plan_hash: str
    cases: int
    steps: int
    valid: bool = True
    errors: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    denied_steps: list[dict[str, Any]] = field(default_factory=list)
    approvals_needed: list[dict[str, Any]] = field(default_factory=list)
    estimated_duration_s: float = 0.0
    max_duration_s: float = 0.0
    energized_estimate_s: float = 0.0
    run_decision: str = "allow"
    run_reasons: list[dict[str, Any]] = field(default_factory=list)

    @property
    def needs_approval(self) -> bool:
        return self.run_decision == Outcome.APPROVAL_REQUIRED.value

    @property
    def approval_rules(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(a["rule_id"] for a in self.approvals_needed))

    def to_dict(self) -> dict[str, Any]:
        """The `plan_validate` data (MCP_INTERFACE §2.5)."""
        return {
            "valid": self.valid,
            "plan_hash": self.plan_hash,
            "errors": list(self.errors),
            "warnings": list(self.warnings),
            "expanded": {"cases": self.cases, "steps": self.steps},
            "estimated_duration_s": round(self.estimated_duration_s, 3),
            "max_duration_s": round(self.max_duration_s, 3),
            "energized_estimate_s": round(self.energized_estimate_s, 3),
            "approvals_needed": [
                {"step_ref": a["step_ref"], "op": a["op"], "reason": a["reason"]}
                for a in self.approvals_needed
            ],
            "denied_steps": list(self.denied_steps),
            "needs_approval": self.needs_approval,
            "run_decision": self.run_decision,
            "run_reasons": list(self.run_reasons),
        }


def window_s(step: ExpandedStep) -> float:
    """The time an observation step waits (its window); 0 for others."""
    p = step.params
    key = {
        "wait": "duration",
        "can.expect": "within",
        "can.expect_absent": "during",
        "serial.expect": "within",
    }.get(step.op)
    return parse_duration(str(p[key])).seconds if key else 0.0


def probe_command(step: ExpandedStep) -> Command | None:
    """The command the policy sees for a step (observation steps: the read they make)."""
    if step.op in ("can.expect", "can.expect_absent"):
        ms = max(1, int(window_s(step) * 1000))
        return Command("can.read", step.device, {"duration_ms": ms, "max_frames": 500})
    if step.op == "serial.expect":
        ms = max(1, int(window_s(step) * 1000))
        params = {"duration_ms": ms, "max_bytes": SERIAL_EXPECT_BYTES}
        params["pattern"] = step.params["pattern"]
        return Command("serial.read", step.device, params)
    if step.is_command:
        return Command(step.op, step.device, dict(step.params), origin=Origin.RUN)
    return None


def capture_commands(expanded: ExpandedPlan) -> list[tuple[str, Command]]:
    """The reads the plan's captures need, with a reference for messages."""
    out: list[tuple[str, Command]] = []
    for bus in expanded.plan.capture.can:
        cmd = Command("can.read", bus, {"duration_ms": CAPTURE_PROBE_MS, "max_frames": 1})
        out.append((f"capture/can/{bus}", cmd))
    for psu in expanded.plan.capture.psu:
        cmd = Command("psu.measure", psu.device, {"channel": psu.channel})
        out.append((f"capture/psu/{psu.device}.{psu.channel}", cmd))
    return out


class _Walk:
    def __init__(
        self,
        compiled: CompiledPolicy,
        principal: Principal,
        ctx: EvalContext,
        clock: Clock,
        start: BenchState,
        result: PreflightResult,
    ) -> None:
        self.compiled = compiled
        self.principal = principal
        self.ctx = ctx
        self.clock = clock
        self.state = start
        self.result = result
        self.t = 0.0  # estimated time since start
        self.events: list[tuple[float, str, str]] = []  # (t, device, op) for rate checks
        self.energized_since: float | None = None
        self.energized = 0.0

    def evaluate(self, ref: str, cmd: Command, *, project: bool) -> None:
        ev = evaluate(cmd, self.state, self.compiled, self.principal, self.ctx, self.clock, {})
        outcome = ev.decision.outcome
        if outcome is Outcome.DENY:
            self.result.denied_steps.append(
                {"step_ref": ref, "op": cmd.op, "reasons": _reasons(ev.decision.reasons)}
            )
            return
        if outcome is Outcome.APPROVAL_REQUIRED:
            for r in ev.decision.reasons:
                self.result.approvals_needed.append(
                    {"step_ref": ref, "op": cmd.op, "reason": r.message, "rule_id": r.rule_id}
                )
        if project:
            with contextlib.suppress(ValueError):  # an allowed command always projects
                self.state = self.state.project(cmd)

    def step(self, step: ExpandedStep) -> None:
        cmd = probe_command(step)
        if cmd is not None:
            self.evaluate(step.ref, cmd, project=step.is_command and step.is_actuation)
            self.events.append((self.t, step.device or "", cmd.op))
        self._track_energy(step)
        self.t += window_s(step) + (COMMAND_OVERHEAD_S if step.is_command else 0.0)

    def _track_energy(self, step: ExpandedStep) -> None:
        if step.op != "psu.output":
            return
        if step.params.get("enabled") and self.energized_since is None:
            self.energized_since = self.t
        elif not step.params.get("enabled") and self.energized_since is not None:
            self.energized += self.t - self.energized_since
            self.energized_since = None

    def finish(self) -> None:
        if self.energized_since is not None:
            self.energized += self.t - self.energized_since


def _reasons(reasons: tuple[Reason, ...]) -> list[dict[str, Any]]:
    return [r.to_dict() for r in reasons]


def _upper_bound(expanded: ExpandedPlan) -> float:
    def scope(steps: tuple[ExpandedStep, ...]) -> float:
        return sum(max(window_s(s), s.timeout_s if s.is_command else 0.0) for s in steps)

    total = scope(expanded.setup) + scope(expanded.teardown)
    for case in expanded.cases:
        total += (scope(case.steps) + scope(case.recover)) * (case.retry + 1)
    return total


def _rate_warnings(compiled: CompiledPolicy, events: list[tuple[float, str, str]]) -> list[str]:
    out: list[str] = []
    by_key: dict[tuple[str, str], list[float]] = {}
    for t, device, op in events:
        by_key.setdefault((device, op), []).append(t)
    for (device, op), times in sorted(by_key.items()):
        rule = compiled.rules.get((device, op))
        limit = getattr(rule, "rate_limit", None)
        if limit is None:
            continue
        per = limit.per.seconds
        lo = 0
        for hi, t in enumerate(times):
            while t - times[lo] >= per:
                lo += 1
            if hi - lo + 1 > limit.max:
                out.append(
                    f"{op} on {device} would run {hi - lo + 1} times within {limit.per} around "
                    f"{t:.1f} s into the run; the rate limit is {limit.max} per {limit.per}, so "
                    "the step would be denied RATE_LIMITED. Add waits or raise the limit."
                )
                break
    return out


def preflight(
    expanded: ExpandedPlan,
    compiled: CompiledPolicy,
    principal: Principal,
    clock: Clock,
    *,
    unattended: bool,
    deadline: str | None = None,
    mode: Any = None,
    at: datetime | None = None,
    run_ctx: EvalContext | None = None,
) -> PreflightResult:
    """Evaluate the expanded plan (pure). `at`: the planned start (default: now)."""
    result = PreflightResult(expanded.plan_hash, len(expanded.cases), expanded.step_count)
    ctx = EvalContext(
        eval_mode=EvalMode.PREFLIGHT,
        mode=mode,
        run=RunContext("preflight", unattended, plan_approved=False),
        at=at,
    )
    walk = _Walk(compiled, principal, ctx, clock, safe_projection(compiled.layout, at), result)
    for ref, cmd in capture_commands(expanded):
        walk.evaluate(ref, cmd, project=False)
    for step in expanded.setup:
        walk.step(step)
    for case in expanded.cases:
        for step in case.steps:
            walk.step(step)
        after_case = walk.state
        for step in case.recover:
            walk.step(step)
        walk.state = after_case  # the normal path continues from the end of the case
    for step in expanded.teardown:
        walk.step(step)
    walk.finish()
    result.estimated_duration_s = walk.t
    result.max_duration_s = _upper_bound(expanded)
    result.energized_estimate_s = walk.energized
    result.warnings += _rate_warnings(compiled, walk.events)
    if deadline is not None and result.max_duration_s > parse_duration(deadline).seconds:
        result.warnings.append(
            f"The plan may take up to {result.max_duration_s:.0f} s (every timeout and retry), "
            f"longer than its deadline of {deadline}; it would then end deadline_exceeded."
        )
    params: dict[str, Any] = {"plan_hash": expanded.plan_hash, "unattended": unattended}
    if deadline is not None:
        params["deadline"] = deadline
    start_ctx = run_ctx or EvalContext(eval_mode=EvalMode.PREFLIGHT, mode=mode, at=at)
    start_ctx = _with_rules(start_ctx, result.approval_rules)
    ev = evaluate(
        Command("run.start", "bench", params, origin=Origin.RUN),
        safe_projection(compiled.layout, at),
        compiled,
        principal,
        start_ctx,
        clock,
        {},
    )
    result.run_decision = ev.decision.outcome.value
    result.run_reasons = _reasons(ev.decision.reasons)
    result.valid = (
        not result.errors and not result.denied_steps and ev.decision.outcome is not Outcome.DENY
    )
    return result


def _with_rules(ctx: EvalContext, rules: tuple[str, ...]) -> EvalContext:
    return replace(ctx, plan_approval_rules=rules)


def summary(result: PreflightResult) -> Mapping[str, Any]:
    """A short dict for audit records and run rows."""
    return {
        "valid": result.valid,
        "cases": result.cases,
        "steps": result.steps,
        "needs_approval": result.needs_approval,
        "denied": len(result.denied_steps),
    }

"""evaluate(): the policy evaluation pipeline (ARCHITECTURE §7).

A pure function: no I/O, no global state, deterministic for equal inputs (POL-1). The steps run
in the order of ARCHITECTURE §7 and the first step that finds a problem decides (its reasons
accumulate where useful, e.g. two limits exceeded):

 1 bench gates   2 control lock   3 role   4 mode   5 rule lookup   6 params (+ channel, relay,
 action, frame checks)   7 limits / max_step   8 op-specific (CAN)   9 rate limit
 10 time windows   11 unattended   12 interlocks (projected state)   13 approval   14 allow

`run.start` follows the same order with the `runs:` section of the policy as its rule.
Eval modes (POL-15): `check` takes no rate-limit token; `preflight` also skips the runtime gates,
the control lock and rate limits, and evaluates windows at `context.at` (the planned start).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from types import MappingProxyType

from pydantic import BaseModel

from benchwarden.clock import Clock
from benchwarden.config.ops import OpClass
from benchwarden.core.commands import COMMANDS, Command, Energy, RunStartParams, classify
from benchwarden.core.policy.compiled import CompiledPolicy, Rule
from benchwarden.core.policy.context import EvalContext, EvalMode, Principal, SafetyState
from benchwarden.core.policy.decision import (
    Decision,
    Evaluation,
    Outcome,
    Reason,
    format_utc,
    reason,
)
from benchwarden.core.policy.interlocks import check_interlocks
from benchwarden.core.policy.limits import limit_reasons, read_duration_reasons, step_reasons
from benchwarden.core.policy.modes import effective_mode, mode_reasons, role_reasons
from benchwarden.core.policy.ratelimit import Bucket, RateKey, RateState, take
from benchwarden.core.policy.rules import (
    PayloadMatch,
    SubTarget,
    can_id,
    can_rule_reasons,
    catalogue_reasons,
    device_reasons,
    entity_reasons,
    frame_param_reasons,
    param_reasons,
    rule_reasons,
)
from benchwarden.core.policy.windows import window_active
from benchwarden.core.state import BenchState
from benchwarden.errors import ReasonCode

_R = ReasonCode
Step = Callable[[], list[Reason]]

_GATES: MappingProxyType[SafetyState, tuple[ReasonCode, str, str, str]] = MappingProxyType(
    {
        SafetyState.LATCHED: (
            _R.LATCHED,
            "runtime.latched",
            "The bench is latched after a safety event, so actuation is blocked until an admin "
            "resets it",
            "Ask an admin to check the bench and run: benchwarden reset",
        ),
        SafetyState.SAFE_STATE_FAILED: (
            _R.LATCHED,
            "runtime.safe_state_failed",
            "The last safe-state sequence did not complete, so actuation is blocked until an admin "
            "checks the bench and resets it",
            "After a physical check an admin can run: benchwarden reset --force",
        ),
        SafetyState.SAFING: (
            _R.SAFING_IN_PROGRESS,
            "runtime.safing",
            "The bench is going to its safe state, so actuation is blocked until that finishes",
            "bench_status shows when the bench is NORMAL again",
        ),
        SafetyState.BOOTING: (
            _R.SAFING_IN_PROGRESS,
            "runtime.booting",
            "The bench is still running its safe-on-boot sequence, so actuation is blocked",
            "bench_status shows when the bench is NORMAL",
        ),
    }
)


def evaluate(
    command: Command,
    state: BenchState,
    policy: CompiledPolicy,
    principal: Principal,
    context: EvalContext,
    clock: Clock,
    rate_state: RateState,
) -> Evaluation:
    """Decide whether `command` may run. Pure: reads the clock once, changes nothing.

    `state` is the current bench state (interlocks are checked on its projection). `rate_state`
    is a snapshot of the token buckets; an allowed command in execute mode returns the bucket
    to commit in `Evaluation.rate_update`.
    """
    return _Evaluation(command, state, policy, principal, context, clock, rate_state).run()


class _Evaluation:
    """One evaluation. Holds what earlier steps found (rule, params, energy) for later ones."""

    def __init__(
        self,
        command: Command,
        state: BenchState,
        policy: CompiledPolicy,
        principal: Principal,
        context: EvalContext,
        clock: Clock,
        rate_state: RateState,
    ) -> None:
        self.cmd = command
        self.op = command.op
        self.device = command.device
        self.state = state
        self.policy = policy
        self.principal = principal
        self.ctx = context
        self.rate_state = rate_state
        self.evaluated_at = clock.now_utc()
        self.now_mono = clock.monotonic()
        self.at = context.at or self.evaluated_at
        self.spec = COMMANDS.get(self.op)
        # Unknown and safe-state-only ops count as actuation, so they meet every gate.
        self.actuation = self.spec is None or self.spec.op_class is not OpClass.READ
        self.rule: Rule | None = None
        self.params: BaseModel | None = None
        self.energy: Energy | None = None
        self.sub: SubTarget | None = None
        self.payload: PayloadMatch | None = None
        self.rate_update: tuple[RateKey, Bucket] | None = None
        self.would_need_approval = False

    @property
    def base(self) -> str:
        return f"devices.{self.device}.{self.op}"

    # ------------------------------------------------------------------ driver
    def run(self) -> Evaluation:
        common: list[Step] = [self._gates, self._lock, self._role, self._mode]
        steps: Sequence[Step]
        if self.op == "run.start":
            steps = [
                *common,
                self._run_lookup,
                self._params,
                self._run_limits,
                self._run_window,
                self._run_unattended,
            ]
        else:
            steps = [
                *common,
                self._lookup,
                self._params,
                self._entities,
                self._limits,
                self._op_specific,
                self._rate,
                self._windows,
                self._unattended,
                self._interlocks,
            ]
        for step in steps:
            reasons = step()
            if reasons:
                return self._finish(Outcome.DENY, reasons)
        return self._approval()

    def _finish(self, outcome: Outcome, reasons: Sequence[Reason] = ()) -> Evaluation:
        decision = Decision(outcome, tuple(reasons), self.policy.policy_hash, self.evaluated_at)
        applied = outcome is Outcome.ALLOW and self.ctx.eval_mode is EvalMode.EXECUTE
        return Evaluation(
            decision,
            rate_update=self.rate_update if applied else None,
            would_need_approval=self.would_need_approval,
            energy=self.energy,
        )

    # ------------------------------------------------------------------ 1-4
    def _gates(self) -> list[Reason]:
        if self.ctx.eval_mode is EvalMode.PREFLIGHT:
            return []
        gate = _GATES.get(self.ctx.safety_state)
        if self.actuation and gate is not None:
            code, rule_id, message, hint = gate
            return [
                reason(code, message, rule_id, safety_state=self.ctx.safety_state.value, hint=hint)
            ]
        dev = self.device
        if dev is not None and dev in self.ctx.disabled_devices:
            if not self.actuation and self.policy.layout.reads_when_disabled(dev):
                return []
            if self._de_energizing():  # turning a disabled device off stays possible
                return []
            return [
                reason(
                    _R.DEVICE_DISABLED,
                    f"Device {dev} is disabled, so it cannot be used",
                    f"runtime.device_disabled.{dev}",
                    device=dev,
                    hint="bench_status shows why the device was disabled",
                )
            ]
        return []

    def _de_energizing(self) -> bool:
        """Is this a valid de-energizing command? (looked at early, for the disabled gate)"""
        if self.spec is None or self.device is None:
            return False
        params, found = param_reasons(self.op, self.spec, self.cmd.params)
        if params is None or found:
            return False
        return classify(self.op, self.device, params, self.policy.layout) is Energy.DE_ENERGIZING

    def _lock(self) -> list[Reason]:
        if self.ctx.eval_mode is EvalMode.PREFLIGHT or not self.actuation:
            return []
        holder = self.ctx.lock_holder
        if holder is None or holder == self.ctx.requester:
            return []
        return [
            reason(
                _R.LOCKED_BY_OTHER,
                f"The bench control lock is held by {holder}, so only that holder may actuate",
                "runtime.control_lock",
                holder=holder,
                hint="Wait until it is released, or ask an admin: benchwarden lock release",
            )
        ]

    def _role(self) -> list[Reason]:
        return role_reasons(self.policy, self.principal, self.op, self.actuation)

    def _mode(self) -> list[Reason]:
        return mode_reasons(effective_mode(self.policy, self.ctx), self.op, self.actuation)

    # ------------------------------------------------------------------ 5-6
    def _lookup(self) -> list[Reason]:
        found = catalogue_reasons(self.op, self.spec)
        if found or self.spec is None:
            return found
        found = device_reasons(self.policy, self.op, self.spec, self.device)
        if found or self.device is None:
            return found
        self.rule, found = rule_reasons(self.policy, self.op, self.device)
        return found

    def _params(self) -> list[Reason]:
        assert self.spec is not None  # noqa: S101 - set by the lookup step
        self.params, found = param_reasons(self.op, self.spec, self.cmd.params)
        if self.params is not None:
            self.energy = classify(self.op, self.device, self.params, self.policy.layout)
        return found

    def _entities(self) -> list[Reason]:
        assert self.device is not None and self.rule is not None and self.params is not None  # noqa: S101
        self.sub, found = entity_reasons(self.policy, self.op, self.device, self.rule, self.params)
        return found or frame_param_reasons(self.op, self.params)

    # ------------------------------------------------------------------ 7-8
    def _limits(self) -> list[Reason]:
        assert self.device is not None and self.rule is not None and self.params is not None  # noqa: S101
        found = limit_reasons(self.device, self.op, self.rule, self.params)
        found += read_duration_reasons(self.policy.policy, self.op, self.params)
        if self.energy is not Energy.DE_ENERGIZING:
            found += step_reasons(self.device, self.rule, self.params, self.state)
        return found

    def _op_specific(self) -> list[Reason]:
        assert self.device is not None and self.rule is not None and self.params is not None  # noqa: S101
        self.payload, found = can_rule_reasons(
            self.device, self.op, self.rule, self.params, self.state
        )
        return found

    # ------------------------------------------------------------------ 9-12
    def _rate(self) -> list[Reason]:
        assert self.device is not None and self.rule is not None  # noqa: S101
        limit = self.rule.rate_limit
        if limit is None or self.ctx.eval_mode is EvalMode.PREFLIGHT:
            return []
        who = f"run:{self.ctx.run.run_id}" if self.ctx.run else self.principal.name
        key: RateKey = (who, self.device, self.op)
        check = take(limit, self.rate_state.get(key), self.now_mono)
        if not check.allowed:
            wait = round(check.retry_after_s, 3)
            return [
                reason(
                    _R.RATE_LIMITED,
                    f"{self.op} on {self.device} is limited to {limit.max} per {limit.per}; "
                    f"try again in {wait:.1f} s",
                    f"{self.base}.rate_limit",
                    max=limit.max,
                    per=str(limit.per),
                    retry_after_s=wait,
                )
            ]
        self.rate_update = (key, check.bucket)
        return []

    def _in_windows(self, names: Sequence[str]) -> bool:
        tz = self.policy.tz
        if tz is None:
            return False
        return any(window_active(self.policy.windows.get(n, ()), tz, self.at) for n in names)

    def _windows(self) -> list[Reason]:
        assert self.rule is not None  # noqa: S101
        names = self.rule.windows
        if not names or self._in_windows(names):
            return []
        return [
            reason(
                _R.OUTSIDE_TIME_WINDOW,
                f"{self.op} on {self.device} is only allowed inside the time windows "
                f"{', '.join(names)}",
                f"{self.base}.windows",
                windows=list(names),
                at=format_utc(self.at),
            )
        ]

    def _unattended(self) -> list[Reason]:
        assert self.rule is not None  # noqa: S101
        if self.ctx.run is None or not self.ctx.run.unattended:
            return []
        found = []
        if self.rule.unattended == "deny":
            found.append(
                reason(
                    _R.UNATTENDED_FORBIDDEN,
                    f"The policy does not allow {self.op} on {self.device} inside an "
                    "unattended run",
                    f"{self.base}.unattended",
                    run_id=self.ctx.run.run_id,
                )
            )
        if self.sub is not None and self.sub.rule.unattended == "deny":
            found.append(
                reason(
                    _R.UNATTENDED_FORBIDDEN,
                    f"The policy does not allow {self.sub.what} inside an unattended run",
                    f"{self.sub.rule_id}.unattended",
                    run_id=self.ctx.run.run_id,
                )
            )
        return found

    def _interlocks(self) -> list[Reason]:
        # De-energizing commands are exempt so the bench can always be made safer (§2).
        if self.energy not in (Energy.ENERGIZING, Energy.NEUTRAL):
            return []
        try:
            projected = self.state.project(self.cmd)
        except (ValueError, KeyError):
            # Fail closed: without a projected state the interlocks cannot be checked.
            return [
                reason(
                    _R.UNKNOWN_STATE,
                    f"The bench state after {self.op} on {self.device} cannot be worked "
                    "out, so the interlocks cannot be checked",
                    "runtime.state",
                )
            ]
        found = []
        for v in check_interlocks(self.policy.interlocks, projected):
            lock = v.interlock
            if v.code is _R.INTERLOCK:
                message = (
                    f"Interlock {lock.id} forbids this: {lock.description}"
                    if lock.description
                    else f"Interlock {lock.id} would be violated by this {self.op}"
                )
            elif v.unknown_keys:
                verb = "is" if len(v.unknown_keys) == 1 else "are"
                message = (
                    f"Interlock {lock.id} cannot be checked because "
                    f"{', '.join(v.unknown_keys)} {verb} unknown"
                )
            else:
                message = (
                    f"Interlock {lock.id} cannot be checked because a state value has the "
                    "wrong type"
                )
            found.append(
                reason(
                    v.code,
                    message,
                    f"interlocks.{lock.id}",
                    interlock=lock.id,
                    kind="forbid" if lock.forbid is not None else "require",
                    unknown_keys=list(v.unknown_keys),
                    conditions=list(v.conditions),
                )
            )
        return found

    # ------------------------------------------------------------------ 13
    def _approval_sources(self) -> list[tuple[str, str]]:
        """(rule_id, message) for every rule that asks for a human approval."""
        out: list[tuple[str, str]] = []
        if self.op == "run.start":
            if effective_mode(self.policy, self.ctx) == "assisted":
                out.append(("mode", "Starting a run in assisted mode needs a human plan approval"))
            if self.policy.policy.runs.approval == "always":
                out.append(("runs.approval", "The policy requires a human approval for every run"))
            for rule_id in self.ctx.plan_approval_rules:
                out.append((rule_id, "The plan has a step that needs a human approval"))
            return out
        assert self.rule is not None and self.device is not None  # noqa: S101
        payload = self.payload
        if payload is not None and payload.rule.approval is not None:
            # A matching payload rule overrides the base rule's approval (POLICY_SPEC §6.1).
            if payload.rule.approval == "always":
                note = f": {payload.rule.note}" if payload.rule.note else ""
                params = self.params
                assert params is not None  # noqa: S101
                frame = f"{can_id(getattr(params, 'id', 0))} [{getattr(params, 'data', '')}]"
                out.append(
                    (
                        f"{self.base}.payload_rules.{payload.index}.approval",
                        f"CAN frame {frame} needs a human approval{note}",
                    )
                )
        elif self.rule.approval == "always":
            out.append(
                (f"{self.base}.approval", f"{self.op} on {self.device} needs a human approval")
            )
        if self.sub is not None and self.sub.rule.approval == "always":
            what = self.sub.what
            out.append(
                (
                    f"{self.sub.rule_id}.approval",
                    f"{what[0].upper()}{what[1:]} needs a human approval",
                )
            )
        return out

    def _approval(self) -> Evaluation:
        sources = self._approval_sources()
        self.would_need_approval = bool(sources)
        approval = self.ctx.approval
        if approval is not None and not approval.valid:
            problem = approval.problem or "it is not valid for this request"
            return self._finish(
                Outcome.DENY,
                [
                    reason(
                        _R.APPROVAL_INVALID,
                        f"Approval {approval.approval_id} cannot be used: {problem}",
                        "runtime.approval",
                        approval_id=approval.approval_id,
                        problem=problem,
                        hint="Call again without approval_id to request a new approval",
                    )
                ],
            )
        satisfied = approval is not None or (
            self.op != "run.start" and self.ctx.run is not None and self.ctx.run.plan_approved
        )
        if sources and not satisfied:
            return self._finish(
                Outcome.APPROVAL_REQUIRED,
                [
                    reason(
                        _R.APPROVAL_REQUIRED,
                        message,
                        rule_id,
                        hint="A human admin must approve it; then repeat the identical call with "
                        "the approval_id",
                    )
                    for rule_id, message in sources
                ],
            )
        return self._finish(Outcome.ALLOW)

    # ------------------------------------------------------------------ run.start
    def _run_lookup(self) -> list[Reason]:
        assert self.spec is not None  # noqa: S101 - run.start is in the catalogue
        found = device_reasons(self.policy, self.op, self.spec, self.device)
        if found:
            return found
        if not self.policy.policy.runs.allow:
            return [
                reason(
                    _R.NOT_ALLOWED,
                    "The policy does not allow runs (runs.allow is false)",
                    "runs.allow",
                )
            ]
        return []

    def _run_params(self) -> RunStartParams:
        assert isinstance(self.params, RunStartParams)  # noqa: S101 - parsed by _params
        return self.params

    def _run_limits(self) -> list[Reason]:
        params, runs = self._run_params(), self.policy.policy.runs
        if params.deadline is None or params.deadline <= runs.max_duration:
            return []
        return [
            reason(
                _R.LIMIT_EXCEEDED,
                f"Run deadline {params.deadline} is above the policy maximum run duration "
                f"of {runs.max_duration}",
                "runs.max_duration",
                requested=str(params.deadline),
                max=str(runs.max_duration),
            )
        ]

    def _run_window(self) -> list[Reason]:
        params, names = self._run_params(), self.policy.policy.runs.windows
        if not params.unattended or not names or self._in_windows(names):
            return []
        return [
            reason(
                _R.OUTSIDE_TIME_WINDOW,
                f"Unattended runs may only start inside the time windows {', '.join(names)}",
                "runs.windows",
                windows=list(names),
                at=format_utc(self.at),
            )
        ]

    def _run_unattended(self) -> list[Reason]:
        if not self._run_params().unattended or self.policy.policy.runs.unattended != "deny":
            return []
        return [
            reason(
                _R.UNATTENDED_FORBIDDEN,
                "The policy does not allow unattended runs",
                "runs.unattended",
            )
        ]

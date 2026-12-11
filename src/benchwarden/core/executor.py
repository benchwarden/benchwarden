"""Executor: the single choke point for every device-touching command (ARCHITECTURE §6, INV-1).

`submit(command, ctx)` runs the pipeline (EXE-1):
1. Normalize params (exact values; nothing is rounded or clipped, INV-4).
2. Before an actuation, make sure the device is enabled (ARCHITECTURE §8.5, §8.6): identity
   pinning and native-protection programming + read-back; re-verified after driver errors, after
   a worker reported `needs_reverify`, after a policy change (the protection follows the policy
   maximum), and once `reverify_interval` has passed while energized.
   A failed check disables the device (DEVICE_DISABLED) and is audited.
3. Resolve a supplied approval (ApprovalService).
4. Under the *gate lock*: snapshot (safety state, ticket epoch) atomically, evaluate the policy
   on the current state, then for an allow: if the device's checks are due (and the command
   does not de-energize), leave the lock, run them and evaluate again; take the control lock
   for a *live* session (auto-acquire on the first actuation, compare-and-set; a session that
   has ended can't take it), mark the approval used, write the fsynced write-ahead `allow`
   record (INV-2), mark the keys the command changes `unknown` and *pending* (other commands
   are evaluated as if their value were unknown until it is confirmed, INV-10), commit the
   rate-limit bucket and enqueue the job with a ticket stamped with the epoch.
   Deny / approval required: create the approval (or reuse a pending one) and write a buffered
   decision record.
5. Outside the lock: wait for the worker (`action.run` starts the action, then polls it with
   short jobs so safe-state is never queued behind a waiting action; long reads, `can.read` and
   `serial.read`, end CANCELLED within 50 ms once a safe-state pass fences their epoch or while
   one is running, so the pass never waits for them either). On an error, or a cancellation by
   safe-state, the affected keys stay unknown (STA-4) and the device must be re-verified;
   DEVICE_FAULT, or 3
   consecutive timeouts, I/O errors or unexpected driver errors (ADR-0022), trigger safe-state
   (`driver_fault`, latching, EXE-6). On success the projected and read-back values become
   known, except keys a *later* dispatched command has changed since: results commit in
   device order, not in the order the threads happen to return (ADR-0028).
6. Write the result record (fsynced for actuation).

A check that disables a device while the bench is (or may be) energized triggers safe-state
(`driver_fault`, latching); de-energizing commands stay possible on a disabled device.

Any audit failure before dispatch denies the command with AUDIT_UNAVAILABLE and triggers
safe-state + latch (`audit_unavailable`). If only the result record fails, the true outcome is
returned and safe-state + latch follow (ADR-0017). A store failure around approvals denies the
command. The executor never raises for these.
"""

from __future__ import annotations

import contextlib
import functools
import itertools
import logging
import math
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from benchwarden.clock import Clock
from benchwarden.config.bench import Bench, PsuDevice
from benchwarden.config.loader import ProfileSet
from benchwarden.config.ops import OpClass
from benchwarden.config.policy import Mode
from benchwarden.config.types import parse_duration
from benchwarden.core.approvals import ApprovalError, ApprovalService
from benchwarden.core.audit import AuditKind, AuditRecord, AuditWriter
from benchwarden.core.commands import COMMANDS, Command, Energy, normalize_params
from benchwarden.core.policy import (
    CompiledPolicy,
    EvalContext,
    EvalMode,
    Evaluation,
    Outcome,
    Principal,
    RunContext,
    evaluate,
)
from benchwarden.core.policy.context import ResolvedApproval, SafetyState
from benchwarden.core.policy.decision import Reason
from benchwarden.core.policy.ratelimit import Bucket, RateKey
from benchwarden.core.safety import SafeStateController, StateCell, Trigger
from benchwarden.core.sessions import ControlLock
from benchwarden.core.state import BenchState
from benchwarden.drivers.base import CanFrame, IdRange, OutputSink
from benchwarden.drivers.checks import check_identity, program_protection, protection_targets
from benchwarden.drivers.worker import DeviceWorker, TicketIssuer, TicketKind
from benchwarden.errors import AuditUnavailable, ExecCode, ExecutionError, ReasonCode, StoreError

log = logging.getLogger(__name__)

DEVICE_TIMEOUT_S = 2.0  # driver calls that don't carry their own duration
READ_MARGIN_S = 2.0  # extra time on top of a read's own duration
ACTION_MARGIN_S = 5.0
FAULT_TIMEOUTS = 3  # consecutive timeouts that make a fault (EXE-6)
# Failures that count toward FAULT_TIMEOUTS: timeouts, unexpected errors and lost connections.
# Protocol errors are not counted: an instrument also answers a refused command with one.
FAULT_COUNTED = frozenset(
    {ExecCode.DRIVER_TIMEOUT, ExecCode.INTERNAL_ERROR, ExecCode.DRIVER_IO_ERROR}
)
VERIFY_ATTEMPTS = 3  # decide -> run due device checks -> decide again, at most this often
ACTION_POLL_S = 0.1  # action.run waits in jobs this long, so safe-state never queues behind one
ACTION_KILL_WAIT_S = 2.0  # a cancelled action: how long to wait for its process to end
DMM_UNITS = {"dc_voltage": "V"}  # the unit a meter must report per quantity (ADR-0025)

# Ops that go through other services (they still reach devices only via this executor).
_NOT_HERE = {
    "run.start": "runs are started with run_start (plan service)",
    "wait": "waits exist only inside plans",
}

JobResult = tuple[dict[str, Any], dict[str, Any], dict[str, Any]]  # (data, measured, commanded)
Job = Callable[[Any], JobResult]


@dataclass(frozen=True, slots=True)
class SubmitContext:
    """Who submits a command and on whose behalf."""

    principal: Principal
    session_id: str | None = None
    run: RunContext | None = None
    wait_s: float = 30.0  # action.run: how long to wait for the action before returning
    output: OutputSink | None = None  # action.run: where its output goes
    # action.run: polled while waiting; True kills the action and ends the wait (a run abort or
    # a shutdown must not wait for a long flash, ADR-0024)
    cancelled: Callable[[], bool] | None = None


@dataclass(frozen=True, slots=True)
class ExecutionResult:
    """What happened to a command. `ok` = it was allowed and executed without error."""

    ok: bool
    outcome: Outcome
    reasons: tuple[Reason, ...] = ()
    approval_id: str | None = None
    audit_seq: int | None = None
    data: Mapping[str, Any] = field(default_factory=dict)
    error_code: str | None = None
    error_message: str | None = None
    would_need_approval: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "decision": self.outcome.value,
            "reasons": [r.to_dict() for r in self.reasons],
            "approval_id": self.approval_id,
            "audit_seq": self.audit_seq,
            "data": dict(self.data),
            "error_code": self.error_code,
            "error_message": self.error_message,
            "would_need_approval": self.would_need_approval,
        }


@dataclass(frozen=True, slots=True)
class _Dispatched:
    """An allowed command on its way: its decision record, job future, epoch and pending keys."""

    record: AuditRecord
    future: Any  # concurrent.futures.Future[JobResult]
    epoch: int
    keys: tuple[str, ...]
    seq: int  # dispatch order (= execution order on the device's worker, ADR-0028)


@dataclass(frozen=True, slots=True)
class _ChecksDue:
    """The gate decided that the device's checks must run first, in safety `epoch`."""

    epoch: int


@dataclass
class DeviceHealth:
    verified: bool = False
    verified_mono: float | None = None
    needs_reverify: bool = False
    disabled: str | None = None
    timeouts: int = 0
    details: dict[str, Any] = field(default_factory=dict)  # identity, programmed OVP/OCP
    policy_hash: str | None = None  # the policy the protection was programmed for


def _reason(code: ReasonCode, message: str, rule_id: str, **details: Any) -> Reason:
    return Reason(code, message, rule_id, details)


class Executor:
    """The choke point. Thread-safe; `submit` may be called from any thread."""

    def __init__(
        self,
        *,
        bench: Bench,
        compiled: Callable[[], CompiledPolicy],
        profiles: ProfileSet,
        workers: Mapping[str, DeviceWorker[Any]],
        issuer: TicketIssuer,
        safety: SafeStateController,
        state: StateCell,
        audit: AuditWriter,
        approvals: ApprovalService,
        lock: ControlLock,
        session_lock: Callable[[str], bool | None],
        clock: Clock,
        mode: Callable[[], Mode | None] = lambda: None,
        disabled: Mapping[str, str] | None = None,
        bench_hash: str | None = None,
    ) -> None:
        self._bench = bench
        self._compiled = compiled
        self._profiles = profiles
        self._workers = workers
        self._issuer = issuer
        self._safety = safety
        self._state = state
        self._audit = audit
        self._approvals = approvals
        self._lock = lock
        self._session_lock = session_lock
        self._clock = clock
        self._mode = mode
        self._bench_hash = bench_hash
        self._gate = threading.Lock()
        self._rates: dict[RateKey, Bucket] = {}
        self._pending: dict[str, int] = {}  # state key -> in-flight commands changing it
        # state key -> dispatch seq of the latest command changing it. Commands are enqueued in
        # dispatch order under the gate lock and a worker runs them in that order, so the latest
        # command's result is the device's value whatever order the threads commit in (ADR-0028).
        self._latest: dict[str, int] = {}
        self._dispatch_seq = itertools.count()
        self._health: dict[str, DeviceHealth] = {d: DeviceHealth() for d in bench.devices}
        self._health["actions"] = DeviceHealth()
        self._build_failures = dict(disabled or {})
        for device, reason in self._build_failures.items():
            self._health.setdefault(device, DeviceHealth()).disabled = reason
        self._verify_locks: dict[str, threading.Lock] = {d: threading.Lock() for d in self._health}
        self._closing = False

    # ------------------------------------------------------------------ status
    def health(self, device: str) -> DeviceHealth:
        return self._health[device]

    def disabled_devices(self) -> dict[str, str]:
        return {d: h.disabled for d, h in self._health.items() if h.disabled}

    def reenable(self) -> None:
        """After an admin reset: devices disabled by a failed check are verified again before
        their next actuation. Devices whose driver could not be built stay disabled."""
        for device, health in self._health.items():
            if device not in self._build_failures:
                health.disabled = None
                health.verified = False
                health.timeouts = 0

    def close(self) -> None:
        """Stop accepting commands (shutdown, ARCHITECTURE §8.8)."""
        self._closing = True

    # ------------------------------------------------------------------ helpers
    def _normalize(self, command: Command, ctx: SubmitContext) -> Command:
        params: Mapping[str, Any] = command.params
        if command.op in COMMANDS:
            # Invalid params stay as given: the engine reports INVALID_PARAMS with them.
            with contextlib.suppress(ValueError):
                params = normalize_params(command.op, command.params)
        return Command(
            command.op,
            command.device,
            params,
            origin=command.origin,
            principal=ctx.principal.name,
            session_id=ctx.session_id,
            run_id=ctx.run.run_id if ctx.run else None,
            approval_id=command.approval_id,
        )

    @staticmethod
    def _requester(ctx: SubmitContext) -> str | None:
        if ctx.run is not None:
            return f"run:{ctx.run.run_id}"
        return f"session:{ctx.session_id}" if ctx.session_id else None

    @staticmethod
    def _is_actuation(op: str) -> bool:
        spec = COMMANDS.get(op)
        return spec is None or spec.op_class is not OpClass.READ

    def _append(
        self, kind: AuditKind, cmd: Command, ctx: SubmitContext, **fields: Any
    ) -> AuditRecord:
        return self._audit.append(
            kind,
            principal=ctx.principal.name,
            session_id=ctx.session_id,
            run_id=ctx.run.run_id if ctx.run else None,
            command=cmd,
            approval_id=cmd.approval_id,
            bench_hash=self._bench_hash,
            policy_hash=self._compiled().policy_hash,
            **fields,
        )

    def _audit_failed(self, exc: AuditUnavailable) -> ExecutionResult:
        """Fail closed: deny, then safe-state + latch (INV-2)."""
        log.error("audit unavailable: %s", exc.message)
        self._safety.trigger(Trigger.AUDIT_UNAVAILABLE, f"audit write failed: {exc.message}")
        reason = _reason(
            ReasonCode.AUDIT_UNAVAILABLE,
            "The audit log can't be written, so nothing is executed and the bench is going to "
            "its safe state",
            "runtime.audit",
            hint="Fix the disk problem, restart the server, then ask an admin to reset",
        )
        return ExecutionResult(
            False,
            Outcome.DENY,
            (reason,),
            error_code=ReasonCode.AUDIT_UNAVAILABLE.value,
            error_message=reason.message,
        )

    def _deny(self, cmd: Command, ctx: SubmitContext, reason: Reason) -> ExecutionResult:
        """A refusal the executor itself decides (lock race, used approval, shutdown)."""
        decision = {
            "outcome": Outcome.DENY.value,
            "reasons": [reason.to_dict()],
            "policy_hash": self._compiled().policy_hash,
        }
        try:
            record = self._append(AuditKind.DECISION, cmd, ctx, decision=decision)
        except AuditUnavailable as exc:
            return self._audit_failed(exc)
        return ExecutionResult(
            False,
            Outcome.DENY,
            (reason,),
            audit_seq=record.seq,
            error_code=reason.code.value,
            error_message=reason.message,
        )

    # ------------------------------------------------------------------ the pipeline
    def submit(self, command: Command, ctx: SubmitContext) -> ExecutionResult:
        """Run one command through the full pipeline. Side effects: audit, state, device."""
        cmd = self._normalize(command, ctx)
        actuation = self._is_actuation(cmd.op)
        if self._closing:
            return self._deny(
                cmd,
                ctx,
                _reason(
                    ReasonCode.SAFING_IN_PROGRESS,
                    "The server is shutting down, so no new commands are accepted",
                    "runtime.shutdown",
                ),
            )
        if cmd.op in _NOT_HERE:
            return self._deny(
                cmd,
                ctx,
                _reason(
                    ReasonCode.NOT_ALLOWED,
                    f"{cmd.op} is not a device command; {_NOT_HERE[cmd.op]}",
                    f"catalogue.{cmd.op}",
                ),
            )
        try:
            resolved = (
                self._approvals.resolve(cmd.approval_id, cmd.request_hash(), ctx.principal.name)
                if cmd.approval_id
                else None
            )
        except AuditUnavailable as exc:
            return self._audit_failed(exc)
        except StoreError as exc:
            return self._store_failed(cmd, ctx, exc)
        outcome: ExecutionResult | _Dispatched | _ChecksDue | None = None
        for _ in range(VERIFY_ATTEMPTS):
            with self._gate:
                outcome = self._decide_and_dispatch(cmd, ctx, actuation, resolved)
            if not isinstance(outcome, _ChecksDue):
                break
            try:  # the device's checks are due: run them outside the gate, then decide again
                self._ensure_enabled(cmd.device or "", outcome.epoch)
            except AuditUnavailable as exc:
                return self._audit_failed(exc)
        if outcome is None or isinstance(outcome, _ChecksDue):
            return self._deny(
                cmd,
                ctx,
                _reason(
                    ReasonCode.DEVICE_DISABLED,
                    f"The checks of {cmd.device} did not complete, so it can't be used yet",
                    f"runtime.device_disabled.{cmd.device}",
                    hint="Try again; bench_status shows the device state",
                ),
            )
        if isinstance(outcome, ExecutionResult):
            return outcome
        try:
            data, measured, commanded = outcome.future.result()
            if cmd.op == "action.run":
                data, measured = self._wait_action(
                    data, measured, ctx.wait_s, outcome.epoch, ctx.cancelled
                )
        except ExecutionError as exc:
            return self._failed(cmd, ctx, outcome, exc)
        return self._succeeded(cmd, ctx, outcome, data, measured, commanded)

    def _decide_and_dispatch(
        self,
        cmd: Command,
        ctx: SubmitContext,
        actuation: bool,
        resolved: ResolvedApproval | None,
    ) -> ExecutionResult | _Dispatched | _ChecksDue:
        """Step 4 of the pipeline (gate lock held). _ChecksDue: run the device checks first, in
        the epoch of this decision."""
        safety_state, epoch = self._safety.gate.snapshot()
        lock_holder = self._lock.holder
        requester = self._requester(ctx)
        context = EvalContext(
            eval_mode=EvalMode.EXECUTE,
            mode=self._mode(),
            safety_state=safety_state,
            disabled_devices=frozenset(self.disabled_devices()),
            lock_holder=lock_holder,
            requester=requester,
            run=ctx.run,
            approval=resolved,
        )
        ev = evaluate(
            cmd,
            self._state.get(),
            self._compiled(),
            ctx.principal,
            context,
            self._clock,
            self._rates,
        )
        if ev.decision.outcome is not Outcome.ALLOW:
            return self._refused(cmd, ctx, ev)
        if actuation and requester is None:
            return self._deny(
                cmd,
                ctx,
                _reason(
                    ReasonCode.NOT_ALLOWED,
                    "Actuation needs a session or a run that can hold the control lock",
                    "runtime.control_lock",
                ),
            )
        device = cmd.device or ""
        if actuation and ev.energy is not Energy.DE_ENERGIZING and self._checks_due(device):
            return _ChecksDue(epoch)
        acquired = False
        if actuation and requester is not None:
            held = (
                self._lock.acquire(requester)
                if ctx.run is not None
                else self._session_lock(ctx.session_id or "")
            )
            if held is None:
                return self._deny(
                    cmd,
                    ctx,
                    _reason(
                        ReasonCode.NOT_ALLOWED,
                        "Your session has ended, so it can't take control of the bench",
                        "runtime.session",
                        hint="Call the tool again; a new session is started for you",
                    ),
                )
            if not held:
                return self._deny(
                    cmd,
                    ctx,
                    _reason(
                        ReasonCode.LOCKED_BY_OTHER,
                        f"Another session took control of the bench ({self._lock.holder})",
                        "runtime.control_lock",
                        holder=self._lock.holder,
                    ),
                )
            acquired = lock_holder is None
        if resolved is not None and resolved.valid:
            refusal = self._consume(cmd, ctx, resolved.approval_id)
            if refusal is not None:
                self._release_if(acquired, requester)
                return refusal
        worker = self._workers.get(device)
        if worker is None:
            self._release_if(acquired, requester)
            return self._deny(
                cmd,
                ctx,
                _reason(
                    ReasonCode.DEVICE_DISABLED,
                    f"{cmd.device} has no working driver",
                    f"runtime.device_disabled.{cmd.device}",
                ),
            )
        try:
            if acquired:
                self._audit.append(
                    AuditKind.LOCK,
                    event="acquired",
                    principal=ctx.principal.name,
                    session_id=ctx.session_id,
                    details={"holder": requester},
                )
            record = self._append(AuditKind.DECISION, cmd, ctx, decision=ev.decision)
        except AuditUnavailable as exc:
            self._release_if(acquired, requester)
            return self._audit_failed(exc)
        keys: tuple[str, ...] = ()
        seq = next(self._dispatch_seq)
        if actuation:
            keys = self._changed_keys(cmd)
            at = self._clock.now_utc()
            self._state.update(lambda s: s.mark_unknown(keys, at))
            for k in keys:
                self._pending[k] = self._pending.get(k, 0) + 1
                self._latest[k] = seq
        if ev.rate_update is not None:
            rate_key, bucket = ev.rate_update
            self._rates[rate_key] = bucket
        job, timeout = self._job(cmd, ctx, epoch)
        ticket = self._issuer.issue(
            device, TicketKind.NORMAL, cmd.op, cmd.request_hash(), epoch=epoch
        )
        return _Dispatched(record, worker.submit(ticket, job, timeout=timeout), epoch, keys, seq)

    def _consume(
        self, cmd: Command, ctx: SubmitContext, approval_id: str
    ) -> ExecutionResult | None:
        """Mark the approval used before dispatch (APR-3). A refusal, or None if it was used."""
        try:
            if self._approvals.consume(approval_id):
                return None
            row = self._approvals.get(approval_id)
        except AuditUnavailable as exc:
            return self._audit_failed(exc)
        except StoreError as exc:
            return self._store_failed(cmd, ctx, exc)
        why = {
            "used": "it was already used",
            "expired": "it has expired",
            "denied": "it was denied",
        }.get(row.status if row is not None else "", "it is no longer valid")
        return self._deny(
            cmd,
            ctx,
            _reason(
                ReasonCode.APPROVAL_INVALID,
                f"Approval {approval_id} can't be used: {why}",
                "runtime.approval",
            ),
        )

    def _store_failed(self, cmd: Command, ctx: SubmitContext, exc: StoreError) -> ExecutionResult:
        """Fail closed when the state database can't be used for an approval."""
        log.error("store error: %s", exc)
        return self._deny(
            cmd,
            ctx,
            _reason(
                ReasonCode.APPROVAL_INVALID,
                "The approval can't be checked or recorded because the state database is "
                "unavailable, so nothing is executed",
                "runtime.store",
                hint="Check the data directory, then try again",
            ),
        )

    def _release_if(self, acquired: bool, requester: str | None) -> None:
        if acquired and requester is not None:
            self._lock.release(requester)

    def _refused(self, cmd: Command, ctx: SubmitContext, ev: Evaluation) -> ExecutionResult:
        approval_id: str | None = None
        try:
            if ev.decision.outcome is Outcome.APPROVAL_REQUIRED:
                row = self._approvals.request(
                    cmd, ctx.principal.name, ev.decision.reasons, session_id=ctx.session_id
                )
                approval_id = row.id
        except ApprovalError as exc:  # too many pending approvals: an executor refusal
            return self._deny(
                cmd,
                ctx,
                _reason(
                    ReasonCode.RATE_LIMITED,
                    exc.message,
                    "runtime.approvals.max_pending",
                    hint=exc.hint,
                ),
            )
        except AuditUnavailable as exc:
            return self._audit_failed(exc)
        except StoreError as exc:
            return self._store_failed(cmd, ctx, exc)
        try:
            record = self._append(
                AuditKind.DECISION,
                cmd,
                ctx,
                decision=ev.decision,
                details={"approval_requested": approval_id} if approval_id else None,
            )
        except AuditUnavailable as exc:
            return self._audit_failed(exc)
        except StoreError as exc:
            return self._store_failed(cmd, ctx, exc)
        first = ev.decision.reasons[0] if ev.decision.reasons else None
        return ExecutionResult(
            False,
            ev.decision.outcome,
            ev.decision.reasons,
            approval_id=approval_id,
            audit_seq=record.seq,
            error_code=first.code.value if first else None,
            error_message=first.message if first else None,
            would_need_approval=ev.would_need_approval,
        )

    def _settle(self, cmd: Command, keys: tuple[str, ...], seq: int) -> frozenset[str]:
        """The command is done: drop its pending keys. Returns the keys it was the latest
        dispatched command for: its result is the device's current value, because the worker
        ran every earlier command on them before it, whether or not their threads have
        committed yet. The others belong to a later command (still running, or already
        committed) and must not be overwritten (soak finding of 2026-11-10, ADR-0028).
        Called with the gate lock held."""
        owned: set[str] = set()
        for key in keys:
            left = self._pending.get(key, 0) - 1
            if left > 0:
                self._pending[key] = left
            else:
                self._pending.pop(key, None)
            if self._latest.get(key) == seq:
                owned.add(key)
        return frozenset(owned)

    def _stale(self, key: str, seq: int) -> bool:
        """Has a command dispatched after `seq` changed `key`? (gate lock held)"""
        return self._latest.get(key, -1) > seq

    def _succeeded(
        self,
        cmd: Command,
        ctx: SubmitContext,
        sent: _Dispatched,
        data: dict[str, Any],
        measured: dict[str, Any],
        commanded: dict[str, Any],
    ) -> ExecutionResult:
        at = self._clock.now_utc()
        with self._gate:
            owned = self._settle(cmd, sent.keys, sent.seq)
            fresh_commanded = {k: v for k, v in commanded.items() if not self._stale(k, sent.seq)}
            fresh_measured = {k: v for k, v in measured.items() if not self._stale(k, sent.seq)}

            def apply(s: BenchState) -> BenchState:
                if self._issuer.epoch > sent.epoch:
                    return s  # a safe-state pass began after dispatch: it owns the state now
                done = s.with_entries_from(s.project(cmd, at), owned) if owned else s
                return done.with_commanded(fresh_commanded, at).with_measured(fresh_measured, at)

            self._state.update(apply)
        self._health[cmd.device or ""].timeouts = 0
        code: ExecCode | None = None
        if cmd.op == "action.run" and data.get("status") in ("failed", "timeout"):
            code = (
                ExecCode.ACTION_TIMEOUT if data["status"] == "timeout" else ExecCode.ACTION_FAILED
            )
        message = f"action {cmd.params.get('name')} {data.get('status')}" if code else None
        try:
            self._append(
                AuditKind.RESULT,
                cmd,
                ctx,
                result={
                    "ok": code is None,
                    "decision_seq": sent.record.seq,
                    "error_code": code.value if code else None,
                    "data_summary": _summary(data),
                },
            )
        except AuditUnavailable as exc:
            self._audit_failed(exc)  # the command did run: report it, then safe-state + latch
        return ExecutionResult(
            code is None,
            Outcome.ALLOW,
            audit_seq=sent.record.seq,
            data=data,
            error_code=code.value if code else None,
            error_message=message,
        )

    def _failed(
        self,
        cmd: Command,
        ctx: SubmitContext,
        sent: _Dispatched,
        exc: ExecutionError,
    ) -> ExecutionResult:
        fenced = exc.code is ExecCode.CANCELLED and self._issuer.epoch > sent.epoch
        with self._gate:
            # An actuation's keys have been unknown since dispatch (STA-4, INV-10) and stay so,
            # unless a safe-state pass or a later command has confirmed them since. A failed
            # read's are now unknown.
            self._settle(cmd, sent.keys, sent.seq)
        if not sent.keys:
            keys, at = self._read_keys(cmd), self._clock.now_utc()
            self._state.update(lambda s: s.mark_unknown(keys, at))
        health = self._health[cmd.device or ""]
        if not fenced:
            health.needs_reverify = True
            if exc.code in FAULT_COUNTED:
                health.timeouts += 1
            if exc.code is ExecCode.DEVICE_FAULT or health.timeouts >= FAULT_TIMEOUTS:
                why = (
                    exc.message
                    if exc.code is ExecCode.DEVICE_FAULT
                    else f"{cmd.device}: {health.timeouts} consecutive failed calls"
                )
                self._safety.trigger(Trigger.DRIVER_FAULT, why)
        try:
            self._append(
                AuditKind.RESULT,
                cmd,
                ctx,
                result={
                    "ok": False,
                    "decision_seq": sent.record.seq,
                    "error_code": exc.code.value,
                    "error": exc.message,
                },
            )
        except AuditUnavailable as audit_exc:
            self._audit_failed(audit_exc)
        return ExecutionResult(
            False,
            Outcome.ALLOW,
            audit_seq=sent.record.seq,
            error_code=exc.code.value,
            error_message=exc.message,
        )

    def _changed_keys(self, cmd: Command) -> tuple[str, ...]:
        """State keys an allowed actuation changes (pending while it runs, STA-4)."""
        before = self._state.get()
        after = before.project(cmd)  # valid: the command was allowed
        return tuple(k for k, e in after.entries.items() if before.entries.get(k) is not e)

    @staticmethod
    def _read_keys(cmd: Command) -> list[str]:
        """Measurement keys of a read (unknown after a failed read)."""
        if cmd.op == "psu.measure":
            dev, ch = cmd.device, cmd.params.get("channel")
            return [f"{dev}.{ch}.voltage_meas", f"{dev}.{ch}.current_meas"]
        return []

    def record_read_failure(self, device: str, exc: ExecutionError, keys: list[str]) -> None:
        """A monitor read failed (EXE-6, STA-4): keys unknown, re-verify, count toward a fault."""
        at = self._clock.now_utc()
        self._state.update(lambda s: s.mark_unknown(keys, at))
        health = self._health[device]
        health.needs_reverify = True
        if exc.code in FAULT_COUNTED:
            health.timeouts += 1
        if exc.code is ExecCode.DEVICE_FAULT or health.timeouts >= FAULT_TIMEOUTS:
            why = (
                exc.message
                if exc.code is ExecCode.DEVICE_FAULT
                else (f"{device}: {health.timeouts} consecutive failed calls")
            )
            self._safety.trigger(Trigger.DRIVER_FAULT, why)

    def record_read_success(self, device: str) -> None:
        """A monitor read worked: the consecutive-failure count starts again."""
        self._health[device].timeouts = 0

    # ------------------------------------------------------------------ action waits
    def _wait_action(
        self,
        data: dict[str, Any],
        measured: dict[str, Any],
        wait_s: float,
        epoch: int,
        cancelled: Callable[[], bool] | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Wait for a started action in short worker jobs (never one long job), so a safe-state
        step on the actions worker runs within one poll. A fenced poll ends the wait; so does
        `cancelled()`, which also kills the action (side effect: the process is killed)."""
        worker = self._workers["actions"]
        action_id = data["action_id"]
        polls = math.ceil(max(0.0, wait_s) / ACTION_POLL_S)

        def poll(d: Any) -> JobResult:
            st = d.wait(action_id, ACTION_POLL_S)
            return _action_data(st), _action_measured(d), {}

        def kill(d: Any) -> JobResult:
            st = d.cancel(action_id, timeout=ACTION_KILL_WAIT_S)
            return _action_data(st), _action_measured(d), {}

        while data.get("status") == "running" and polls > 0:
            if cancelled is not None and cancelled():
                ticket = self._issuer.issue(
                    "actions", TicketKind.NORMAL, "action.cancel", epoch=epoch
                )
                try:
                    data, measured, _ = worker.call(
                        ticket, kill, timeout=ACTION_KILL_WAIT_S + DEVICE_TIMEOUT_S
                    )
                except ExecutionError as exc:  # fenced: the safe-state pass kills it instead
                    log.warning("cancelling action %s: %s", action_id, exc.message)
                break
            polls -= 1
            ticket = self._issuer.issue("actions", TicketKind.NORMAL, "action.wait", epoch=epoch)
            try:
                data, measured, _ = worker.call(
                    ticket, poll, timeout=ACTION_POLL_S + DEVICE_TIMEOUT_S
                )
            except ExecutionError as exc:
                log.warning("waiting for action %s stopped: %s", action_id, exc.message)
                break
        return data, measured

    # ------------------------------------------------------------------ policy_check
    def check(self, command: Command, ctx: SubmitContext) -> ExecutionResult:
        """Evaluate in check mode (POL-15): no device, no rate token. Audited as `check`."""
        cmd = self._normalize(command, ctx)
        safety_state, _ = self._safety.gate.snapshot()
        context = EvalContext(
            eval_mode=EvalMode.CHECK,
            mode=self._mode(),
            safety_state=safety_state,
            disabled_devices=frozenset(self.disabled_devices()),
            lock_holder=self._lock.holder,
            requester=self._requester(ctx),
            run=ctx.run,
        )
        ev = evaluate(
            cmd,
            self._state.get(),
            self._compiled(),
            ctx.principal,
            context,
            self._clock,
            dict(self._rates),
        )
        try:
            record = self._append(AuditKind.CHECK, cmd, ctx, decision=ev.decision)
        except AuditUnavailable as exc:
            return self._audit_failed(exc)
        first = ev.decision.reasons[0] if ev.decision.reasons else None
        return ExecutionResult(
            ev.decision.outcome is Outcome.ALLOW,
            ev.decision.outcome,
            ev.decision.reasons,
            audit_seq=record.seq,
            error_code=first.code.value if first else None,
            error_message=first.message if first else None,
            would_need_approval=ev.would_need_approval,
        )

    # ------------------------------------------------------------------ runs (ADR-0019)
    def decide_run_start(
        self,
        command: Command,
        ctx: SubmitContext,
        *,
        plan_approval_rules: tuple[str, ...] = (),
        approval: ResolvedApproval | None = None,
    ) -> ExecutionResult:
        """Evaluate `run.start` (nothing is dispatched) and write its fsynced decision record.

        A valid plan approval is marked used before the allow is returned. Fails closed like
        `submit` on audit or store failures.
        """
        cmd = self._normalize(command, ctx)
        with self._gate:
            safety_state, _ = self._safety.gate.snapshot()
            context = EvalContext(
                eval_mode=EvalMode.EXECUTE,
                mode=self._mode(),
                safety_state=safety_state,
                disabled_devices=frozenset(self.disabled_devices()),
                lock_holder=self._lock.holder,
                requester=self._requester(ctx),
                run=None,
                approval=approval,
                plan_approval_rules=plan_approval_rules,
            )
            ev = evaluate(
                cmd, self._state.get(), self._compiled(), ctx.principal, context, self._clock, {}
            )
            if ev.decision.outcome is Outcome.ALLOW and approval is not None and approval.valid:
                refusal = self._consume(cmd, ctx, approval.approval_id)
                if refusal is not None:
                    return refusal
            try:
                record = self._append(AuditKind.DECISION, cmd, ctx, decision=ev.decision)
            except AuditUnavailable as exc:
                return self._audit_failed(exc)
        first = ev.decision.reasons[0] if ev.decision.reasons else None
        return ExecutionResult(
            ev.decision.outcome is Outcome.ALLOW,
            ev.decision.outcome,
            ev.decision.reasons,
            approval_id=approval.approval_id if approval else None,
            audit_seq=record.seq,
            error_code=first.code.value if first else None,
            error_message=first.message if first else None,
            would_need_approval=ev.would_need_approval,
        )

    def start_trace(self, ctx: SubmitContext, bus: str, path: str, fmt: str) -> str:
        """Start a CAN trace for a run capture (RUN-8). Passive: no frame is sent. The run's
        policy allowed `can.read` on the bus (preflight and `capture_allowed`). Audited.
        Raises ExecutionError."""
        worker = self._capture_worker(bus)
        self._audit_capture("capture_started", ctx, {"device": bus, "format": fmt, "path": path})
        ticket = self._issuer.issue(bus, TicketKind.NORMAL, "capture.start")
        trace_id: str = worker.call(
            ticket, lambda d: d.start_trace(path, fmt), timeout=DEVICE_TIMEOUT_S
        )
        return trace_id

    def stop_trace(self, ctx: SubmitContext, bus: str, trace_id: str) -> int:
        """Stop a capture trace; returns its frame count. Audited. Raises ExecutionError."""
        worker = self._capture_worker(bus)
        ticket = self._issuer.issue(bus, TicketKind.NORMAL, "capture.stop")
        info = worker.call(ticket, lambda d: d.stop_trace(trace_id), timeout=DEVICE_TIMEOUT_S)
        frames = int(info.frames)
        self._audit_capture("capture_stopped", ctx, {"device": bus, "frames": frames})
        return frames

    def sample(self, device: str, channel: str) -> tuple[float, float]:
        """One PSU sample for a capture CSV. Like the monitor's reads, samples are not audited
        one by one (ADR-0019); the capture's start and stop are. Raises ExecutionError."""
        worker = self._capture_worker(device)

        def job(d: Any) -> tuple[float, float]:
            m = d.measure(channel, timeout=DEVICE_TIMEOUT_S)
            return float(m.voltage), float(m.current)

        ticket = self._issuer.issue(device, TicketKind.NORMAL, "capture.sample")
        values: tuple[float, float] = worker.call(ticket, job, timeout=DEVICE_TIMEOUT_S * 2)
        return values

    def capture_allowed(self, ctx: SubmitContext, command: Command) -> ExecutionResult:
        """Is the read a capture is made of allowed right now? (check mode, audited)"""
        return self.check(command, ctx)

    def _capture_worker(self, device: str) -> DeviceWorker[Any]:
        worker = self._workers.get(device)
        if worker is None:
            raise ExecutionError(ExecCode.DEVICE_FAULT, f"{device} has no working driver.")
        return worker

    def _audit_capture(self, event: str, ctx: SubmitContext, details: dict[str, Any]) -> None:
        """Audit a capture start/stop. Fails closed like a command (INV-2): an audit failure
        triggers safe-state + latch at once and raises ExecutionError (nothing is started)."""
        try:
            self._audit.append(
                AuditKind.SYSTEM,
                event=event,
                principal=ctx.principal.name,
                run_id=ctx.run.run_id if ctx.run else None,
                details=details,
            )
        except AuditUnavailable as exc:
            self._audit_failed(exc)
            raise ExecutionError(
                ExecCode.INTERNAL_ERROR, f"the capture's audit record failed ({exc.message})"
            ) from None

    # ------------------------------------------------------------------ device enablement
    def reverify_due(self) -> list[str]:
        """Re-run the device checks that are due (called by the monitor while energized).

        Only in NORMAL: a latched bench writes nothing to its instruments (INV-7). Returns the
        devices that became disabled. Raises AuditUnavailable.
        """
        state, epoch = self._safety.gate.snapshot()
        if state is not SafetyState.NORMAL:
            return []
        newly: list[str] = []
        for device in self._bench.devices:
            health = self._health[device]
            if health.disabled or not health.verified or not self._needs_checks(device):
                continue
            self._ensure_enabled(device, epoch)
            if self._health[device].disabled:  # (re-read: _ensure_enabled may have set it)
                newly.append(device)
        return newly

    def _needs_checks(self, device: str) -> bool:
        cfg = self._bench.devices.get(device)
        return isinstance(cfg, PsuDevice) and (
            cfg.native_protection.mode == "required" or cfg.expect_identity is not None
        )

    def _checks_due(self, device: str) -> bool:
        """Must the device be (re-)verified before this actuation? (gate lock held)"""
        health = self._health.get(device)
        if health is None or health.disabled or not self._needs_checks(device):
            return False
        return self._verification_due(device, health)

    def _verification_due(self, device: str, health: DeviceHealth) -> bool:
        worker = self._workers.get(device)
        if not health.verified or health.needs_reverify or (worker and worker.needs_reverify):
            return True
        if health.policy_hash != self._compiled().policy_hash:
            return True  # the protection follows the policy maximum (Phase 8 audit, finding 3)
        cfg = self._bench.devices[device]
        interval = (
            cfg.native_protection.reverify_interval.seconds if isinstance(cfg, PsuDevice) else 0.0
        )
        age = self._clock.monotonic() - (health.verified_mono or 0.0)
        return interval > 0 and age >= interval and self._state.get().energized()

    def _ensure_enabled(self, device: str, epoch: int) -> None:
        """Identity + native protection before an actuation (§8.5, §8.6), in the safety `epoch`
        of the decision that asked for them: if a safe-state pass began since, nothing runs (the
        next decision sees the new state), and the check jobs carry `epoch`, so a pass that
        begins while they are queued drops them (INV-7). Raises AuditUnavailable only. A failed
        check disables the device (the engine then denies all but de-energizing commands) and,
        if the bench may be energized, triggers safe-state (`driver_fault`, latching). A check
        cancelled by safe-state leaves it unverified."""
        health = self._health.get(device)
        if health is None or health.disabled or not self._needs_checks(device):
            return
        with self._verify_locks[device]:
            if self._issuer.epoch != epoch:  # a pass began after the decision
                return
            if health.disabled or not self._verification_due(device, health):
                return
            # Protection programming changes instrument state: audit it first (INV-2).
            self._audit.append(
                AuditKind.SYSTEM,
                event="device_check_started",
                sync=True,
                details={"device": device, "reverify": health.verified},
            )
            policy_hash = self._compiled().policy_hash  # before programming: a reload re-checks
            problem, details, cancelled = self._verify(device, epoch)
            if cancelled:
                health.verified = False
                self._audit.append(
                    AuditKind.SYSTEM,
                    event="device_check_cancelled",
                    sync=True,
                    details={"device": device, "reason": problem, **details},
                )
            elif problem is None:
                health.verified = True
                health.details = dict(details)
                health.needs_reverify = False
                health.policy_hash = policy_hash
                health.verified_mono = self._clock.monotonic()
                self._workers[device].clear_reverify()
                self._audit.append(
                    AuditKind.SYSTEM,
                    event="device_verified",
                    sync=True,
                    details={"device": device, **details},
                )
            else:
                health.disabled = problem
                self._audit.append(
                    AuditKind.SYSTEM,
                    event="device_disabled",
                    sync=True,
                    details={"device": device, "reason": problem, **details},
                )
                log.error("device %s disabled: %s", device, problem)
                if self._state.get().energized():
                    self._safety.trigger(Trigger.DRIVER_FAULT, f"{device} disabled: {problem}")

    def _verify(self, device: str, epoch: int) -> tuple[str | None, dict[str, Any], bool]:
        """(problem or None, details, cancelled by safe-state). Jobs carry `epoch`."""
        cfg = self._bench.devices[device]
        assert isinstance(cfg, PsuDevice)  # noqa: S101 - _needs_checks() made sure
        worker = self._workers.get(device)
        if worker is None:
            return f"{device} has no working driver", {}, False
        details: dict[str, Any] = {}

        def run(purpose: str, fn: Callable[[Any], Any]) -> Any:
            ticket = self._issuer.issue(device, TicketKind.NORMAL, purpose, epoch=epoch)
            return worker.call(ticket, fn, timeout=DEVICE_TIMEOUT_S * 3)

        try:
            if cfg.expect_identity is not None:
                pin = cfg.expect_identity
                identity = run(
                    "identity", lambda d: check_identity(d, pin, timeout=DEVICE_TIMEOUT_S)
                )
                details["identity"] = identity.identity
                if not identity.ok:
                    return f"identity check failed: {identity.reason}", details, False
            if cfg.native_protection.mode == "required":
                profile = self._profiles.get(cfg.profile)
                if profile is None:
                    return f"profile {cfg.profile} was not found", details, False
                caps = profile.native_protection
                for channel in cfg.channels:
                    vmax, imax = self._policy_maxima(device, profile.ratings)
                    targets = protection_targets(vmax, imax, cfg.native_protection, caps)
                    result = run(
                        "protection",
                        functools.partial(_program, channel=channel, targets=targets, caps=caps),
                    )
                    details[f"{channel}.ovp"] = targets.ovp
                    details[f"{channel}.ocp"] = targets.ocp
                    if not result.ok:
                        return f"native protection on {channel}: {result.reason}", details, False
        except ExecutionError as exc:
            if exc.code is ExecCode.CANCELLED and self._issuer.epoch > epoch:
                return exc.message, details, True
            return f"the check could not run ({exc.message})", details, False
        return None, details, False

    def _readback_tolerances(self, device: str) -> tuple[float, float]:
        """(volts, amps) a PSU setpoint may differ on read-back (the profile's tolerances)."""
        cfg = self._bench.devices.get(device)
        profile = self._profiles.get(cfg.profile) if isinstance(cfg, PsuDevice) else None
        if profile is None:
            return 0.05, 0.02  # the profile defaults
        caps = profile.native_protection
        return caps.readback_tolerance_v, caps.readback_tolerance_a

    def _policy_maxima(self, device: str, ratings: Any) -> tuple[float, float]:
        """psu.set limits (or the ratings without a max) for the protection targets."""
        rule = self._compiled().rules.get((device, "psu.set"))
        limits = getattr(rule, "limits", {}) or {}
        v = limits.get("voltage")
        i = limits.get("current_limit")
        vmax = v.max if v is not None and v.max is not None else ratings.voltage_max
        imax = i.max if i is not None and i.max is not None else ratings.current_max
        return float(vmax), float(imax)

    # ------------------------------------------------------------------ jobs
    def _job(self, cmd: Command, ctx: SubmitContext, epoch: int) -> tuple[Job, float]:
        """The driver call for a validated, allowed command, and its timeout. Long reads stop as
        soon as a safe-state pass fences `epoch` (Phase 8 audit, finding 1): a pass never waits
        for them."""
        p = dict(cmd.params)

        def fenced() -> bool:  # a pass began since the decision, or one is running now
            return self._issuer.epoch > epoch or self._safety.state is SafetyState.SAFING

        dev = cmd.device or ""
        op = cmd.op
        t = DEVICE_TIMEOUT_S
        if op == "psu.set":
            tol_v, tol_a = self._readback_tolerances(dev)

            def psu_set(d: Any) -> JobResult:
                ch, volts, amps = p["channel"], p["voltage"], p["current_limit"]
                d.set(ch, volts, amps, timeout=t)
                if not d.capabilities.readback:
                    return {}, {}, {}
                rb = d.read_back(ch, timeout=t)
                # INV-4: an instrument (or a profile template) that clamps or rounds is a fault.
                if abs(rb.voltage - volts) > tol_v or abs(rb.current_limit - amps) > tol_a:
                    raise ExecutionError(
                        ExecCode.DEVICE_FAULT,
                        f"{dev}.{ch} was set to {volts:g} V / {amps:g} A but reads back "
                        f"{rb.voltage:g} V / {rb.current_limit:g} A.",
                    )
                return (
                    {"read_back": {"voltage": rb.voltage, "current_limit": rb.current_limit}},
                    {},
                    {},
                )

            return psu_set, t
        if op == "psu.output":
            return (lambda d: d.output(p["channel"], p["enabled"], timeout=t) or ({}, {}, {})), t
        if op == "psu.measure":
            ch = p["channel"]

            def measure(d: Any) -> JobResult:
                m = d.measure(ch, timeout=t)
                data = {"channel": ch, "voltage": m.voltage, "current": m.current}
                return (
                    data,
                    {f"{dev}.{ch}.voltage_meas": m.voltage, f"{dev}.{ch}.current_meas": m.current},
                    {},
                )

            return measure, t
        if op == "relay.set":
            relay, want = p["relay"], p["state"]

            def relay_set(d: Any) -> JobResult:
                d.set(relay, want, timeout=t)
                if not d.capabilities.readback:
                    return {}, {}, {}
                got = d.get(relay, timeout=t)
                if got != want:
                    raise ExecutionError(
                        ExecCode.DEVICE_FAULT, f"{dev}: {relay} read back {got}, expected {want}."
                    )
                return {"read_back": got}, {f"{dev}.{relay}": got}, {}

            return relay_set, t
        if op in ("can.send", "can.periodic_start"):
            frame = CanFrame(
                p["id"],
                bytes.fromhex(p["data"]),
                extended=p.get("extended", False),
                fd=p.get("fd", False),
                brs=p.get("brs", False),
            )
            if op == "can.send":
                return (lambda d: d.send(frame, timeout=t) or ({}, {}, {})), t
            duration = parse_duration(p["duration"]).seconds if p.get("duration") else None
            period = p["period_ms"] / 1000.0

            def periodic_start(d: Any) -> JobResult:
                task_id = d.periodic_start(frame, period, duration, timeout=t)
                return {"task_id": task_id}, {f"{dev}.periodic_tasks": d.periodic_count()}, {}

            return periodic_start, t
        if op == "can.periodic_stop":

            def periodic_stop(d: Any) -> JobResult:
                stopped = d.periodic_stop(p["task_id"], timeout=t)
                return {"stopped": stopped}, {f"{dev}.periodic_tasks": d.periodic_count()}, {}

            return periodic_stop, t
        if op == "can.read":
            ids = (
                None
                if p.get("ids") is None
                else [IdRange(i["from"], i["to"]) if isinstance(i, dict) else i for i in p["ids"]]
            )
            read_s = p["duration_ms"] / 1000.0

            def can_read(d: Any) -> JobResult:
                r = d.receive(
                    read_s, p["max_frames"], ids, timeout=read_s + READ_MARGIN_S, cancelled=fenced
                )
                frames = [
                    {
                        "ts": f.timestamp,
                        "id": f.id,
                        "extended": f.extended,
                        "fd": f.fd,
                        "dlc": len(f.data),
                        "data_hex": f.data.hex(" "),
                    }
                    for f in r.frames
                ]
                data = {
                    "frames": frames,
                    "count_total": r.count_total,
                    "per_id": {str(k): v for k, v in r.per_id.items()},
                    "dropped": r.dropped,
                }
                return data, {}, {}

            return can_read, read_s + READ_MARGIN_S * 2
        if op == "serial.write":
            payload = (p["data"] + ("\n" if p.get("newline", True) else "")).encode("utf-8")
            return (lambda d: d.write(payload, timeout=t) or ({}, {}, {})), t
        if op == "serial.read":
            read_s = p["duration_ms"] / 1000.0

            def serial_read(d: Any) -> JobResult:
                r = d.read(
                    read_s,
                    p["max_bytes"],
                    p.get("pattern"),
                    timeout=read_s + READ_MARGIN_S,
                    cancelled=fenced,
                )
                return (
                    {"device_text": r.text, "matched": r.matched, "truncated": r.truncated},
                    {},
                    {},
                )

            return serial_read, read_s + READ_MARGIN_S * 2
        if op == "dmm.measure":
            point, quantity = p["point"], p["quantity"]

            def dmm_measure(d: Any) -> JobResult:
                r = d.measure(point, quantity, timeout=t)
                value, unit = r.value, r.unit
                # A reading is passed on exactly as the meter gave it (INV-4), or not at all.
                if isinstance(value, bool) or not isinstance(value, int | float):
                    raise ExecutionError(
                        ExecCode.DRIVER_PROTOCOL_ERROR, f"{dev}: the reading is not a number."
                    )
                if not math.isfinite(value):
                    raise ExecutionError(
                        ExecCode.DRIVER_PROTOCOL_ERROR,
                        f"{dev}: the reading at {point} is not a finite number.",
                    )
                if unit != DMM_UNITS[quantity]:
                    raise ExecutionError(
                        ExecCode.DRIVER_PROTOCOL_ERROR,
                        f"{dev}: the reading at {point} is in {unit!r}, expected "
                        f"{DMM_UNITS[quantity]!r}.",
                    )
                data = {"point": point, "quantity": quantity, "value": float(value), "unit": unit}
                return data, {}, {}

            return dmm_measure, t
        if op == "action.run":

            def action_run(d: Any) -> JobResult:  # start only; submit() waits in short polls
                st = d.run(p["name"], p.get("params", {}), output=ctx.output, wait_s=0.0, timeout=t)
                return _action_data(st), _action_measured(d), {}

            return action_run, t + ACTION_MARGIN_S

        def unsupported(d: Any) -> JobResult:
            raise ExecutionError(ExecCode.INTERNAL_ERROR, f"{op} can't be executed here.")

        return unsupported, t


def _program(d: Any, *, channel: str, targets: Any, caps: Any) -> Any:
    return program_protection(d, channel, targets, caps, timeout=DEVICE_TIMEOUT_S)


def _action_data(st: Any) -> dict[str, Any]:
    return {
        "action_id": st.action_id,
        "status": st.state,
        "exit_code": st.exit_code,
        "duration_ms": st.duration_ms,
        "device_text": st.output_tail,
    }


def _action_measured(d: Any) -> dict[str, Any]:
    return {"actions.running": d.running(), "actions.energizing": d.energizing()}


def _summary(data: Mapping[str, Any]) -> dict[str, Any]:
    """A bounded summary of result data for the audit (no frame lists, no long text)."""
    out: dict[str, Any] = {}
    for key, value in data.items():
        if key == "frames":
            out["frames"] = len(value)
        elif isinstance(value, str) and len(value) > 256:
            out[key] = value[-256:]
        else:
            out[key] = value
    return out

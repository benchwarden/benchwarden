"""The plan runner (ARCHITECTURE §10.4, RUN-4..RUN-9, RUN-14, INV-1, INV-12).

`Runner.run()` executes one expanded plan on the calling thread (the run service gives it a
thread and the control lock `run:<id>` first):

    setup -> every case instance -> teardown

then returns; the service runs the final safe-state (`run_end`, or `run_deadline` after a
deadline). Every device step is one `Executor.submit` with the run context, so every step is
re-checked against the *current* policy and state when it executes (INV-12); a step needing a
human approval that the plan approval does not cover is a denial, never a wait (RUN-14).

Device steps save what they read for later `assert` steps: `psu.measure` `.voltage` and
`.current` (under `save_as`), `dmm.measure` `.value` (under `save_as`, else the step id).

Observation steps are built from executor reads, with windows starting at the step's start:
- `wait`: an interruptible sleep;
- `can.expect`: one `can.read` over `within` on the step's id; passes with `min_count` frames
  that match the `data` pattern; saves `.count`, `.latency_ms` (first frame vs step start),
  `.data`;
- `can.expect_absent`: one `can.read` over `during`; fails on any matching frame;
- `serial.expect`: one `serial.read` up to `within` with the pattern; saves `.match`
  (untrusted device text) and `.latency_ms`;
- `assert`: compares a variable saved earlier in the same scope; no expressions.

A case attempt fails at its first failing step. With `on_failure`, its `recover` steps run and
the case is retried up to `retry` times; a pass after a retry is `flaky`. A case that ends in
`error`, or a recovery that fails, stops the run when `on_infrastructure_error` is `abort`
(the remaining cases are `skipped`); assertion failures never stop the run.

Captures (RUN-8), per case attempt under `runs/<id>/artifacts/<case>/attempt-<n>/`: a CAN trace
per listed bus in ASC and BLF (started and stopped through the executor, audited) and a PSU
CSV sampled at the configured interval (`Executor.sample`). Files are registered in the
artifact index with their sha256.

`request_stop(why)` (abort, deadline, a safe-state pass) interrupts the current step at the
next check (waits are interruptible; device calls end within their own timeouts). After an
abort or a deadline the teardown still runs, bounded by `teardown_timeout_s`; after a
safe-state pass it is skipped (the bench was just made safe).

Results are written to the store as they happen (runs, cases, steps).
"""

from __future__ import annotations

import logging
import re
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from benchwarden import patterns
from benchwarden.clock import Clock
from benchwarden.config.types import validate_can_pattern
from benchwarden.core.artifacts import ArtifactStore
from benchwarden.core.commands import Command, Origin
from benchwarden.core.executor import ExecutionResult, Executor, SubmitContext
from benchwarden.core.policy import Outcome, Principal, RunContext
from benchwarden.core.runs.classify import AttemptOutcome, case_result, classify_error
from benchwarden.core.runs.model import (
    CaseInstance,
    CaseStatus,
    Classification,
    ExpandedPlan,
    ExpandedStep,
    RunStatus,
    StepStatus,
)
from benchwarden.core.runs.preflight import SERIAL_EXPECT_BYTES, window_s
from benchwarden.core.store import CaseRow, StepRow, Store
from benchwarden.errors import ArtifactError, ExecCode, ExecutionError, StoreError

log = logging.getLogger(__name__)

TEARDOWN_TIMEOUT_S = 60.0
EXPECT_MAX_FRAMES = 500
StopWhy = Literal["abort", "deadline", "safe_state", "shutdown"]
# Stops that skip the teardown: the bench goes (or went) straight to its safe state.
URGENT_STOPS: frozenset[str] = frozenset({"safe_state", "shutdown"})


@dataclass
class StepOutcome:
    status: StepStatus
    code: str | None = None
    message: str | None = None
    observed: Any = None
    classification: Classification | None = None
    audit_seq: int | None = None
    data: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status is StepStatus.OK


@dataclass
class RunOutcome:
    status: RunStatus
    error_code: str | None = None
    message: str | None = None
    counters: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


@dataclass
class Progress:
    case_index: int = 0
    cases_total: int = 0
    case: str | None = None
    step: str | None = None


def slug(name: str) -> str:
    """A path-safe directory name for a case instance (`startup[voltage=9.0]#2`)."""
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("_")


class Runner:
    """Executes one expanded plan. `run()` blocks; the other methods are thread-safe."""

    def __init__(
        self,
        *,
        run_id: str,
        expanded: ExpandedPlan,
        principal: Principal,
        unattended: bool,
        plan_approved: bool,
        on_infrastructure_error: str,
        executor: Executor,
        artifacts: ArtifactStore,
        store: Store,
        clock: Clock,
        teardown_timeout_s: float = TEARDOWN_TIMEOUT_S,
        on_progress: Callable[[], object] = lambda: None,
    ) -> None:
        self.run_id = run_id
        self.expanded = expanded
        self.principal = principal
        self.unattended = unattended
        self.plan_approved = plan_approved
        self.abort_on_infra = on_infrastructure_error == "abort"
        self.executor = executor
        self.artifacts = artifacts
        self.store = store
        self.clock = clock
        self.teardown_timeout_s = teardown_timeout_s
        self.on_progress = on_progress
        self.progress = Progress(cases_total=len(expanded.cases))
        self.counters: dict[str, Any] = {
            "cases_total": len(expanded.cases),
            "passed": 0,
            "failed": 0,
            "flaky": 0,
            "error": 0,
            "skipped": 0,
            "aborted": 0,
            "denied": 0,
        }
        self.warnings: list[str] = []
        self._stop = threading.Event()
        self._why: StopWhy | None = None
        self._lock = threading.Lock()
        self._capture_ok: dict[str, bool] = {}
        self._cases: dict[int, CaseRow] = {}  # the last row written per case index

    # ------------------------------------------------------------------ control
    def request_stop(self, why: StopWhy) -> None:
        with self._lock:
            if self._why is None:
                self._why = why
        self._stop.set()

    @property
    def stop_reason(self) -> StopWhy | None:
        with self._lock:
            return self._why

    def _ctx(self, wait_s: float = 30.0) -> SubmitContext:
        return SubmitContext(
            self.principal,
            run=RunContext(self.run_id, self.unattended, self.plan_approved),
            wait_s=wait_s,
            cancelled=self._stop.is_set,  # a stop ends (and kills) a running action at once
        )

    # ------------------------------------------------------------------ the run
    def run(self) -> RunOutcome:
        """Setup, cases, teardown. Returns the run's outcome (before the final safe-state)."""
        plan = self.expanded
        teardown_idx = len(plan.cases) + 1
        self._put_case(0, "setup", CaseStatus.RUNNING, {"phase": "setup"})
        ok, outcome = self._scope(0, 1, plan.setup)
        self._put_case(0, "setup", CaseStatus.PASSED if ok else _status_of(outcome), {})
        error: tuple[str, str] | None = None
        if not ok and self.stop_reason is None:
            error = ("setup_failed", outcome.message or "a setup step failed")
        for case in plan.cases:
            if error is not None or self._stop.is_set():
                self._skip(case)
                continue
            status = self._run_case(case)
            if status in (CaseStatus.ERROR,) and self.abort_on_infra and not self._stop.is_set():
                error = ("case_error", f"case {case.name} ended in error")
        if self.stop_reason not in URGENT_STOPS:
            self._teardown(teardown_idx)
        else:
            self._put_case(teardown_idx, "teardown", CaseStatus.SKIPPED, {"phase": "teardown"})
        return self._outcome(error)

    def _outcome(self, error: tuple[str, str] | None) -> RunOutcome:
        why = self.stop_reason
        counters = dict(self.counters)
        if why == "abort":
            return RunOutcome(RunStatus.ABORTED, "aborted", "the run was aborted", counters)
        if why == "shutdown":
            return RunOutcome(RunStatus.ABORTED, "shutdown", "the server shut down", counters)
        if why == "deadline":
            return RunOutcome(
                RunStatus.DEADLINE_EXCEEDED, "deadline", "the run's deadline passed", counters
            )
        if why == "safe_state":
            return RunOutcome(
                RunStatus.ERROR, "safe_state", "a safe-state pass interrupted the run", counters
            )
        if error is not None:
            return RunOutcome(RunStatus.ERROR, error[0], error[1], counters, self.warnings)
        return RunOutcome(RunStatus.COMPLETED, None, None, counters, self.warnings)

    def _teardown(self, idx: int) -> None:
        self._put_case(idx, "teardown", CaseStatus.RUNNING, {"phase": "teardown"})
        budget = self.teardown_timeout_s if self._stop.is_set() else None
        ok, outcome = self._scope(idx, 1, self.expanded.teardown, budget=budget, teardown=True)
        status = CaseStatus.PASSED if ok else _status_of(outcome)
        self._put_case(idx, "teardown", status, {"phase": "teardown"})
        if not ok:
            self.warnings.append(f"teardown: {outcome.message or 'a step failed'}")

    def _skip(self, case: CaseInstance) -> None:
        self.counters["skipped"] += 1
        self._put_case(case.idx, case.name, CaseStatus.SKIPPED, {"case_id": case.case_id})

    # ------------------------------------------------------------------ cases
    def _run_case(self, case: CaseInstance) -> CaseStatus:
        self.progress.case_index, self.progress.case = case.idx, case.name
        self.on_progress()
        started = self.clock.now_utc()
        self._put_case(case.idx, case.name, CaseStatus.RUNNING, {"case_id": case.case_id})
        attempts: list[AttemptOutcome] = []
        artifacts: list[str] = []
        recovery_failed = False
        attempt = 0
        while True:
            attempt += 1
            captures = self._start_captures(case, attempt)
            try:
                ok, outcome = self._scope(case.idx, attempt, case.steps)
            finally:
                artifacts += self._stop_captures(captures)
            if self._stop.is_set() and not ok and outcome.status is StepStatus.SKIPPED:
                break
            attempts.append(_attempt(ok, outcome))
            if ok or self._stop.is_set() or attempt > case.retry:
                break
            if case.recover:
                rec_ok, rec = self._scope(case.idx, attempt, case.recover, phase="recover")
                if not rec_ok:
                    recovery_failed = True
                    attempts.append(
                        AttemptOutcome(
                            False,
                            rec.classification or Classification.INFRASTRUCTURE,
                            rec.data.get("step_id"),
                            rec.code,
                            rec.observed,
                            f"recovery failed: {rec.message}",
                        )
                    )
                    break
        if self._stop.is_set() and (not attempts or not attempts[-1].passed):
            status, classification, signature = CaseStatus.ABORTED, None, None
        else:
            status, classification, signature = case_result(case.case_id, attempts)
            if recovery_failed:
                status = CaseStatus.ERROR
        self.counters[status.value] = self.counters.get(status.value, 0) + 1
        last = attempts[-1] if attempts else None
        self._put_case(
            case.idx,
            case.name,
            status,
            {
                "case_id": case.case_id,
                "matrix": dict(case.matrix),
                "failure": None
                if last is None or last.passed
                else {
                    "step_id": last.step_id,
                    "code": last.code,
                    "observed": last.observed,
                    "message": last.message,
                },
                "artifacts": artifacts,
                "attempt_failures": [
                    {"attempt": n, "step_id": a.step_id, "code": a.code, "message": a.message}
                    for n, a in enumerate(attempts, start=1)
                    if not a.passed
                ],
                "recovery_failed": recovery_failed,
            },
            classification=classification.value if classification else None,
            attempts=len(attempts),
            signature=signature,
            started=started,
        )
        return status

    # ------------------------------------------------------------------ steps
    def _scope(
        self,
        case_idx: int,
        attempt: int,
        steps: tuple[ExpandedStep, ...],
        *,
        phase: str = "steps",
        budget: float | None = None,
        teardown: bool = False,
    ) -> tuple[bool, StepOutcome]:
        """Run steps in one variable scope until one fails. (ok, the failing/last outcome)"""
        variables: dict[str, Any] = {}
        start = self.clock.monotonic()
        base = 1000 if phase == "recover" else 0
        last = StepOutcome(StepStatus.OK)
        for i, step in enumerate(steps):
            over_budget = budget is not None and self.clock.monotonic() - start > budget
            if (self._stop.is_set() and not teardown) or over_budget:
                why = "teardown_timeout" if over_budget else (self.stop_reason or "stopped")
                skipped = StepOutcome(StepStatus.SKIPPED, why, f"skipped ({why})")
                self._record_step(case_idx, attempt, base + i, step, skipped, None)
                return False, skipped
            self.progress.step = step.step_id
            self.on_progress()
            started = self.clock.now_utc()
            outcome = self._step(step, variables)
            outcome.data["step_id"] = step.step_id
            self._record_step(case_idx, attempt, base + i, step, outcome, started)
            last = outcome
            if not outcome.ok:
                return False, outcome
        return True, last

    def _step(self, step: ExpandedStep, variables: dict[str, Any]) -> StepOutcome:
        try:
            if step.op == "wait":
                return self._wait(step)
            if step.op == "assert":
                return _assert(step, variables)
            if step.op in ("can.expect", "can.expect_absent"):
                return self._can_expect(step, variables)
            if step.op == "serial.expect":
                return self._serial_expect(step, variables)
            return self._command(step, variables)
        except ExecutionError as exc:  # a capture or read helper failed outright
            return StepOutcome(
                StepStatus.ERROR,
                exc.code.value,
                exc.message,
                classification=classify_error(exc.code.value),
            )

    def _submit(self, step: ExpandedStep, command: Command, wait_s: float) -> ExecutionResult:
        result = self.executor.submit(command, self._ctx(wait_s))
        if result.outcome is not Outcome.ALLOW:
            self.counters["denied"] += 1
        return result

    def _failure(self, result: ExecutionResult) -> StepOutcome:
        """A command that did not succeed: denied at execution, or failed while executing."""
        code = result.error_code or "ERROR"
        if result.outcome is not Outcome.ALLOW:
            classification = Classification.POLICY_DENIED
        else:
            classification = classify_error(code)
        return StepOutcome(
            StepStatus.ERROR,
            code,
            result.error_message,
            classification=classification,
            audit_seq=result.audit_seq,
            data={"reasons": [r.to_dict() for r in result.reasons]},
        )

    def _command(self, step: ExpandedStep, variables: dict[str, Any]) -> StepOutcome:
        command = step.command(self.run_id, self.principal.name)
        started = self.clock.monotonic()
        result = self._submit(step, command, step.timeout_s)
        if not result.ok:
            return self._failure(result)
        if step.op == "action.run" and result.data.get("status") == "running":
            return StepOutcome(
                StepStatus.ERROR,
                "STEP_TIMEOUT",
                f"{step.step_id}: the action was still running after {step.timeout_s:g} s",
                classification=Classification.TIMEOUT,
                audit_seq=result.audit_seq,
            )
        elapsed = self.clock.monotonic() - started
        if elapsed > step.timeout_s:
            return StepOutcome(
                StepStatus.ERROR,
                "STEP_TIMEOUT",
                f"{step.step_id} took {elapsed:.1f} s, over its timeout of {step.timeout_s:g} s",
                classification=Classification.TIMEOUT,
                audit_seq=result.audit_seq,
            )
        data: dict[str, Any] = {}
        if step.op == "psu.measure" and step.save_as:
            variables[f"{step.save_as}.voltage"] = result.data.get("voltage")
            variables[f"{step.save_as}.current"] = result.data.get("current")
            data = {"voltage": result.data.get("voltage"), "current": result.data.get("current")}
        if step.op == "dmm.measure":
            data = {k: result.data.get(k) for k in ("point", "quantity", "value", "unit")}
            if step.save_as:
                variables[f"{step.save_as}.value"] = result.data.get("value")
        return StepOutcome(StepStatus.OK, audit_seq=result.audit_seq, data=data)

    def _wait(self, step: ExpandedStep) -> StepOutcome:
        if self._stop.wait(window_s(step)):
            why = self.stop_reason or "stopped"
            return StepOutcome(StepStatus.SKIPPED, why, f"interrupted ({why})")
        return StepOutcome(StepStatus.OK)

    def _can_expect(self, step: ExpandedStep, variables: dict[str, Any]) -> StepOutcome:
        p = step.params
        window = window_s(step)
        absent = step.op == "can.expect_absent"
        start_wall = self.clock.now_utc().timestamp()
        read = Command(
            "can.read",
            step.device,
            {
                "duration_ms": max(1, int(window * 1000)),
                "max_frames": EXPECT_MAX_FRAMES,
                "ids": [p["id"]],
            },
            origin=Origin.RUN,
        )
        result = self._submit(step, read, window + step.timeout_s)
        if not result.ok:
            return self._failure(result)
        pattern = validate_can_pattern(p["data"]) if p.get("data") else None
        frames = [
            f
            for f in result.data.get("frames", [])
            if pattern is None or pattern.matches(bytes.fromhex(f["data_hex"].replace(" ", "")))
        ]
        count = len(frames)
        if pattern is None:
            count = max(count, int(result.data.get("count_total", 0)))
        if absent:
            if count:
                return StepOutcome(
                    StepStatus.FAILED,
                    "can.expect_absent",
                    f"{count} frame(s) with id 0x{p['id']:X} arrived during {window:g} s",
                    observed=count,
                    classification=Classification.ASSERTION,
                    audit_seq=result.audit_seq,
                )
            return StepOutcome(StepStatus.OK, audit_seq=result.audit_seq, data={"count": 0})
        latency = round((frames[0]["ts"] - start_wall) * 1000, 3) if frames else None
        saved = {
            "count": count,
            "latency_ms": latency,
            "data": frames[0]["data_hex"] if frames else None,
        }
        if step.save_as:
            for key, value in saved.items():
                variables[f"{step.save_as}.{key}"] = value
        need = int(p.get("min_count", 1))
        if count < need:
            return StepOutcome(
                StepStatus.FAILED,
                "can.expect",
                f"expected {need} frame(s) with id 0x{p['id']:X} within {window:g} s, got {count}",
                observed=count,
                classification=Classification.ASSERTION,
                audit_seq=result.audit_seq,
                data=saved,
            )
        return StepOutcome(StepStatus.OK, audit_seq=result.audit_seq, data=saved)

    def _serial_expect(self, step: ExpandedStep, variables: dict[str, Any]) -> StepOutcome:
        p = step.params
        window = window_s(step)
        started = self.clock.monotonic()
        read = Command(
            "serial.read",
            step.device,
            {
                "duration_ms": max(1, int(window * 1000)),
                "max_bytes": SERIAL_EXPECT_BYTES,
                "pattern": p["pattern"],
            },
            origin=Origin.RUN,
        )
        result = self._submit(step, read, window + step.timeout_s)
        if not result.ok:
            return self._failure(result)
        text = str(result.data.get("device_text", ""))
        try:  # bounded (ADR-0022): the plan's pattern runs on device text
            match = patterns.search(patterns.compile_pattern(str(p["pattern"])), text)
        except patterns.PatternTooSlow as exc:
            return StepOutcome(
                StepStatus.ERROR,
                ExecCode.DRIVER_PROTOCOL_ERROR.value,
                str(exc),
                classification=Classification.INFRASTRUCTURE,
                audit_seq=result.audit_seq,
            )
        latency = round((self.clock.monotonic() - started) * 1000, 3)
        if step.save_as:
            variables[f"{step.save_as}.match"] = match.group(0) if match else None
            variables[f"{step.save_as}.latency_ms"] = latency
        if match is None:
            return StepOutcome(
                StepStatus.FAILED,
                "serial.expect",
                f"no output matched {p['pattern']!r} within {window:g} s",
                classification=Classification.ASSERTION,
                audit_seq=result.audit_seq,
            )
        return StepOutcome(StepStatus.OK, audit_seq=result.audit_seq, data={"latency_ms": latency})

    # ------------------------------------------------------------------ captures (RUN-8)
    def _capture_allowed(self, key: str, command: Command) -> bool:
        if key not in self._capture_ok:
            check = self.executor.capture_allowed(self._ctx(), command)
            self._capture_ok[key] = check.ok
            if not check.ok:
                self.warnings.append(
                    f"capture {key} skipped: {check.error_message or check.error_code}"
                )
        return self._capture_ok[key]

    def _start_captures(self, case: CaseInstance, attempt: int) -> _Captures:
        cap = self.expanded.plan.capture
        rel = f"runs/{self.run_id}/artifacts/{slug(case.name)}/attempt-{attempt}"
        out = _Captures(rel)
        if not cap.can and not cap.psu:
            return out
        for bus in cap.can:
            probe = Command("can.read", bus, {"duration_ms": 100, "max_frames": 1})
            if not self._capture_allowed(f"can/{bus}", probe):
                continue
            for fmt in ("asc", "blf"):
                name = f"{rel}/{bus}.{fmt}"
                try:
                    path = self._prepare(name)
                    trace = self.executor.start_trace(self._ctx(), bus, str(path), fmt)
                except (ExecutionError, ArtifactError, OSError) as exc:
                    self.warnings.append(f"{case.name}: {bus} {fmt} trace not started ({exc})")
                    continue
                out.traces.append((bus, trace, name))
        for psu in cap.psu:
            probe = Command("psu.measure", psu.device, {"channel": psu.channel})
            if not self._capture_allowed(f"psu/{psu.device}.{psu.channel}", probe):
                continue
            name = f"{rel}/{psu.device}.{psu.channel}.csv"
            sampler = _Sampler(self, psu.device, psu.channel, psu.interval.seconds, name)
            sampler.start()
            out.samplers.append(sampler)
        return out

    def _prepare(self, rel: str) -> Any:
        parent = rel.rsplit("/", 1)[0]
        self.artifacts.ensure_dir(parent)
        return self.artifacts.resolve(rel)

    def _stop_captures(self, captures: _Captures) -> list[str]:
        names: list[str] = []
        for bus, trace, name in captures.traces:
            try:
                self.executor.stop_trace(self._ctx(), bus, trace)
                self.artifacts.adopt(name, run_id=self.run_id)
                names.append(name)
            except (ExecutionError, ArtifactError, OSError) as exc:
                self.warnings.append(f"{name}: trace not saved ({exc})")
        for sampler in captures.samplers:
            sampler.stop()
            if sampler.saved:
                names.append(sampler.name)
        return names

    # ------------------------------------------------------------------ persistence
    def _put_case(
        self,
        idx: int,
        name: str,
        status: CaseStatus,
        data: Mapping[str, Any],
        *,
        classification: str | None = None,
        attempts: int = 0,
        signature: str | None = None,
        started: Any = None,
    ) -> None:
        now = self.clock.now_utc()
        final = status not in (CaseStatus.RUNNING, CaseStatus.PENDING)
        existing = self._cases.get(idx)
        row = CaseRow(
            run_id=self.run_id,
            idx=idx,
            name=name,
            status=status.value,
            instance={"name": name},
            classification=classification,
            attempts=attempts,
            signature=signature,
            started_at=started or (existing.started_at if existing else now),
            finished_at=now if final else None,
            data=dict(data) or (dict(existing.data) if existing else {}),
        )
        self.store.put_case(row)
        self._cases[idx] = row
        self.on_progress()

    def _record_step(
        self,
        case_idx: int,
        attempt: int,
        idx: int,
        step: ExpandedStep,
        outcome: StepOutcome,
        started: Any,
    ) -> None:
        now = self.clock.now_utc()
        data = {k: v for k, v in outcome.data.items() if k != "step_id"}
        data.update(
            {
                "ref": step.ref,
                "message": outcome.message,
                "observed": outcome.observed,
                "classification": outcome.classification.value if outcome.classification else None,
            }
        )
        try:
            self.store.add_step(
                StepRow(
                    run_id=self.run_id,
                    case_idx=case_idx,
                    attempt=attempt,
                    idx=idx,
                    step_id=step.step_id,
                    status=outcome.status.value,
                    op=step.op,
                    error_code=outcome.code if not outcome.ok else None,
                    started_at=started or now,
                    finished_at=now,
                    audit_seq=outcome.audit_seq,
                    data=data,
                )
            )
        except StoreError as exc:  # a lost step row degrades the report, not the run
            log.exception("run %s: could not store step %s", self.run_id, step.ref)
            self.warnings.append(f"step {step.ref} not stored ({exc.message})")


@dataclass
class _Captures:
    rel: str
    traces: list[tuple[str, str, str]] = field(default_factory=list)  # (bus, trace id, name)
    samplers: list[_Sampler] = field(default_factory=list)


class _Sampler:
    """PSU sampling into a CSV artifact on its own thread (RUN-8)."""

    def __init__(self, runner: Runner, device: str, channel: str, interval: float, name: str):
        self.runner = runner
        self.device = device
        self.channel = channel
        self.interval = interval
        self.name = name
        self.saved = False
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name=f"sampler-{device}", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=self.interval + 5.0)

    def _loop(self) -> None:
        rt = self.runner
        t0 = rt.clock.monotonic()
        try:
            with rt.artifacts.open_write(self.name, media_type="text/csv", run_id=rt.run_id) as out:
                out.write(b"t_s,voltage_v,current_a,error\n")
                while True:
                    t = rt.clock.monotonic() - t0
                    try:
                        v, i = rt.executor.sample(self.device, self.channel)
                        out.write(f"{t:.3f},{v:.4f},{i:.4f},\n".encode())
                    except ExecutionError as exc:
                        out.write(f"{t:.3f},,,{exc.code.value}\n".encode())
                    if self._stop.wait(self.interval):
                        break
            self.saved = True
        except (ArtifactError, OSError) as exc:
            rt.warnings.append(f"{self.name}: PSU samples not saved ({exc})")


# ---------------------------------------------------------------------------- helpers
def _attempt(ok: bool, outcome: StepOutcome) -> AttemptOutcome:
    if ok:
        return AttemptOutcome(True)
    return AttemptOutcome(
        False,
        outcome.classification or Classification.INFRASTRUCTURE,
        outcome.data.get("step_id"),
        outcome.code,
        outcome.observed,
        outcome.message,
    )


def _status_of(outcome: StepOutcome) -> CaseStatus:
    if outcome.status is StepStatus.SKIPPED:
        return CaseStatus.ABORTED
    if outcome.status is StepStatus.FAILED:
        return CaseStatus.FAILED
    return CaseStatus.ERROR


_COMPARE: dict[str, Callable[[Any, Any], bool]] = {
    "eq": lambda a, b: a == b,
    "ne": lambda a, b: a != b,
    "lt": lambda a, b: a < b,
    "le": lambda a, b: a <= b,
    "gt": lambda a, b: a > b,
    "ge": lambda a, b: a >= b,
    "in": lambda a, b: a in b,
}


def _assert(step: ExpandedStep, variables: Mapping[str, Any]) -> StepOutcome:
    p = step.params
    var = str(p["var"])
    op, expected = next((k, v) for k, v in p.items() if k in _COMPARE)
    message = p.get("message") or f"{var} {op} {expected}"
    if var not in variables or variables[var] is None:
        return StepOutcome(
            StepStatus.FAILED,
            "assert:missing",
            f"{message}: {var} has no value",
            classification=Classification.ASSERTION,
        )
    value = variables[var]
    try:
        held = _COMPARE[op](value, expected)
    except TypeError:
        held = False
    if not held:
        return StepOutcome(
            StepStatus.FAILED,
            f"assert:{op}",
            f"{message} ({var} = {value!r}, expected {op} {expected!r})",
            observed=value,
            classification=Classification.ASSERTION,
        )
    return StepOutcome(StepStatus.OK, data={"value": value})

"""The run service: plans, runs, the scheduler and reports (ARCHITECTURE §10, RUN-*, APR-4).

- `validate` (MCP `plan_validate`): load, cross-check, expand and preflight a plan.
- `start` (MCP `run_start`): the same, then `run.start` is decided by the executor (audited):
  `rejected` (any denied step, or `run.start` denied), `pending_approval` (a plan approval is
  requested, bound to plan hash + unattended + deadline), or `queued`.
- `on_approval(row)` (from the admin API): an approved plan approval re-runs preflight on the
  current policy and state, is consumed by the executor's `run.start` decision, and the run is
  queued automatically; a denied one rejects the run. `tick()` (on the watchdog thread) rejects
  runs whose approval expired (`plan_ttl`) and enforces deadlines.
- The scheduler thread runs one run at a time: it waits for the control lock (`queued`), takes
  it as `run:<id>` (handing it over from the starter's session if that session holds it), runs
  the `Runner`, then the final safe-state (`run_end`, non-latching; `run_deadline`, latching,
  after a deadline), releases the lock and writes the report.
- Deadline (RUN-5): the watchdog's tick stops the runner when the deadline passes; teardown is
  bounded; if the runner thread is still not done `teardown_timeout` + 10 s later, the watchdog
  itself triggers the `run_deadline` safe-state.
- Any safe-state pass during a run (an e-stop, a fault) interrupts it: status `error`.
- At start-up, runs left `running` or `queued` become `error` with `daemon_restart` (RUN-10).
- Time windows (RUN-11): an unattended run starts only inside `runs.windows`; with
  `cap_deadline_to_window_end` its deadline is cut to the end of the current window.
"""

from __future__ import annotations

import collections
import contextlib
import logging
import threading
from collections.abc import Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from benchwarden.config.canonical import canonical_json, sha256_hex
from benchwarden.config.crossval import Context as CrossContext
from benchwarden.config.crossval import rule_10_plans
from benchwarden.config.issues import ConfigError
from benchwarden.config.loader import MAX_PLAN_BYTES, load_text
from benchwarden.config.plan import Plan
from benchwarden.config.types import Duration, parse_duration
from benchwarden.core.artifacts import ArtifactStore, confine
from benchwarden.core.audit import AuditKind, iter_records
from benchwarden.core.commands import Command, Origin
from benchwarden.core.executor import SubmitContext
from benchwarden.core.policy import Outcome, Principal
from benchwarden.core.policy.context import ResolvedApproval, SafetyState
from benchwarden.core.policy.windows import window_active
from benchwarden.core.reports import render
from benchwarden.core.runs.compare import compare
from benchwarden.core.runs.expand import ExpansionError, expand
from benchwarden.core.runs.model import FINAL_RUN_STATES, ExpandedPlan, RunStatus
from benchwarden.core.runs.preflight import PreflightResult, preflight
from benchwarden.core.runs.runner import Runner, RunOutcome
from benchwarden.core.safety import Trigger
from benchwarden.core.store import ApprovalRow, PlanRow, RunRow, Store
from benchwarden.errors import ArtifactError, AuditUnavailable, BenchWardenError, ReasonCode
from benchwarden.services.traces import summarize

if TYPE_CHECKING:
    from benchwarden.services.bench import BenchRuntime

log = logging.getLogger(__name__)

LOCK_POLL_S = 0.2
DEADLINE_GRACE_S = 10.0
SHUTDOWN_JOIN_S = 20.0  # a stopping run only kills its action and skips the teardown
PAGE = 20
MAX_LIST = 100


class RunError(BenchWardenError):
    """A run request that can't be served (unknown run, not yours, bad input)."""

    def __init__(self, code: ReasonCode, message: str, *, hint: str | None = None) -> None:
        super().__init__(code, message, hint=hint)


def binding_hash(plan_hash: str, unattended: bool, deadline: str | None) -> str:
    """What a plan approval is bound to (APR-4)."""
    return sha256_hex(
        canonical_json({"plan_hash": plan_hash, "unattended": unattended, "deadline": deadline})
    )


class _Active:
    def __init__(self, run_id: str, runner: Runner, deadline_mono: float | None) -> None:
        self.run_id = run_id
        self.runner = runner
        self.deadline_mono = deadline_mono
        self.deadline_hit = False
        self.forced = False
        self.started_mono = 0.0
        self.finishing = False


class RunService:
    """Plans and runs for one BenchRuntime. Thread-safe."""

    def __init__(self, rt: BenchRuntime) -> None:
        self._rt = rt
        self._cond = threading.Condition()
        self._queue: collections.deque[str] = collections.deque()
        self._active: _Active | None = None
        self._expanded: dict[str, ExpandedPlan] = {}
        self._stopping = False
        self._thread: threading.Thread | None = None
        rt.safety.add_cancel_hook(self._on_safe_state)

    # ------------------------------------------------------------------ plans
    def _load(self, plan_yaml: str | None, plan_file: str | None) -> tuple[Plan, str]:
        if (plan_yaml is None) == (plan_file is None):
            raise RunError(ReasonCode.INVALID_PARAMS, "Give exactly one of plan_yaml or plan_file.")
        if plan_file is not None:
            rel = plan_file.removeprefix("plans/")
            try:
                path = confine(self._rt.bench_dir / "plans", rel, hint="Use plans/<name>.yaml.")
            except ArtifactError as exc:
                raise RunError(ReasonCode.INVALID_PARAMS, exc.message, hint=exc.hint) from None
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                raise RunError(
                    ReasonCode.INVALID_PARAMS, f"The plan file {plan_file} can't be read ({exc})."
                ) from None
            display = f"plans/{rel}"
        else:
            assert plan_yaml is not None  # noqa: S101 - checked above
            text, display, path = plan_yaml, "plan_yaml", None
        if len(text.encode("utf-8")) > MAX_PLAN_BYTES:
            raise RunError(ReasonCode.INVALID_PARAMS, "The plan is larger than 256 KiB.")
        try:
            doc = load_text(text, Plan, file=display, path=path)
        except ConfigError as exc:
            raise _PlanInvalid([i.to_dict() for i in exc.issues]) from None
        ctx = CrossContext(
            self._rt.bench_doc, self._rt.policy_doc, self._rt.profiles, [doc], self._rt.bench_dir
        )
        errors = [i.to_dict() for i in rule_10_plans(ctx) if i.severity == "error"]
        if errors:
            raise _PlanInvalid(errors)
        return doc.model, text

    def _expand(self, plan: Plan) -> ExpandedPlan:
        limits = self._rt.policy.limits
        try:
            return expand(plan, max_cases=limits.max_cases, max_steps=limits.max_plan_steps)
        except ExpansionError as exc:
            issue = {"path": exc.path, "message": exc.message, "hint": exc.hint}
            raise _PlanInvalid([issue]) from None

    def _deadline(self, plan: Plan, requested: str | None) -> str | None:
        """The run deadline: the smallest of the call's, the plan's and the window end."""
        candidates: list[Duration] = []
        if requested is not None:
            candidates.append(parse_duration(requested))
        if plan.deadline is not None:
            candidates.append(plan.deadline)
        runs = self._rt.policy.runs
        # POLICY_SPEC §8: without a deadline from the call or the plan, runs.max_duration
        # applies, so no run is ever unbounded (RUN-5).
        deadline = min(candidates, key=lambda d: d.seconds) if candidates else runs.max_duration
        if runs.cap_deadline_to_window_end and runs.windows:
            end = self._window_end(runs.windows)
            if end is not None:
                remaining = max(1, int((end - self._rt.clock.now_utc()).total_seconds()))
                if deadline is None or remaining < deadline.seconds:
                    deadline = parse_duration(f"{remaining}s")
        return str(deadline) if deadline is not None else None

    def _window_end(self, names: list[str]) -> datetime | None:
        """End of the current window run (minute resolution, up to 8 days ahead)."""
        compiled = self._rt.compiled
        if compiled.tz is None:
            return None
        spans = [s for n in names for s in compiled.windows.get(n, ())]
        t = self._rt.clock.now_utc()
        if not window_active(spans, compiled.tz, t):
            return None
        step = timedelta(minutes=1)
        for _ in range(8 * 24 * 60):
            t += step
            if not window_active(spans, compiled.tz, t):
                return t
        return None

    def _preflight(
        self, expanded: ExpandedPlan, principal: Principal, unattended: bool, deadline: str | None
    ) -> PreflightResult:
        return preflight(
            expanded,
            self._rt.compiled,
            principal,
            self._rt.clock,
            unattended=unattended,
            deadline=deadline,
            mode=self._rt._mode,
        )

    def validate(
        self,
        who: str,
        *,
        plan_yaml: str | None = None,
        plan_file: str | None = None,
        unattended: bool = True,
        deadline: str | None = None,
    ) -> dict[str, Any]:
        """`plan_validate` (RUN-1, RUN-3). No side effects besides the lease."""
        principal = self._rt.principal(who)
        try:
            plan, _ = self._load(plan_yaml, plan_file)
            expanded = self._expand(plan)
        except _PlanInvalid as exc:
            return _invalid(exc.errors)
        result = self._preflight(expanded, principal, unattended, self._deadline(plan, deadline))
        return result.to_dict()

    # ------------------------------------------------------------------ starting runs
    def start(
        self,
        who: str,
        *,
        plan_yaml: str | None = None,
        plan_file: str | None = None,
        unattended: bool = True,
        deadline: str | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """`run_start`. Returns {run_id, status, approval_id, plan_hash, ...}. `session_id`
        defaults to the starter's live session, whose control lock the run may take over."""
        rt = self._rt
        principal = rt.principal(who)
        if session_id is None and (session := rt.sessions.get(who)) is not None:
            session_id = session.id
        try:
            plan, source = self._load(plan_yaml, plan_file)
            expanded = self._expand(plan)
        except _PlanInvalid as exc:
            return {"run_id": None, "status": RunStatus.REJECTED.value, **_invalid(exc.errors)}
        deadline = self._deadline(plan, deadline)
        result = self._preflight(expanded, principal, unattended, deadline)
        now = rt.clock.now_utc()
        rt.store.add_plan(PlanRow(expanded.plan_hash, plan.name, source, expanded.to_dict(), now))
        run_id = rt._ids.run()
        self._expanded[run_id] = expanded
        row = RunRow(
            id=run_id,
            plan_hash=expanded.plan_hash,
            status=RunStatus.VALIDATING.value,
            unattended=unattended,
            started_by=who,
            created_at=now,
            counters={"deadline": deadline, "preflight": result.to_dict(), "session": session_id},
        )
        rt.store.add_run(row)
        out: dict[str, Any] = {
            "run_id": run_id,
            "plan_hash": expanded.plan_hash,
            "approval_id": None,
        }
        if not result.valid:
            code = _first_code(result)
            self._finish_early(run_id, RunStatus.REJECTED, code)
            return {**out, "status": RunStatus.REJECTED.value, "preflight": result.to_dict()}
        decision = rt.executor.decide_run_start(
            self._start_command(expanded.plan_hash, unattended, deadline, run_id),
            SubmitContext(principal, session_id=session_id),
            plan_approval_rules=result.approval_rules,
        )
        if decision.outcome is Outcome.DENY:
            self._finish_early(run_id, RunStatus.REJECTED, decision.error_code)
            return {
                **out,
                "status": RunStatus.REJECTED.value,
                "reasons": [r.to_dict() for r in decision.reasons],
            }
        if decision.outcome is Outcome.APPROVAL_REQUIRED:
            approval = rt.approvals.request_plan(
                plan_hash=expanded.plan_hash,
                binding_hash=binding_hash(expanded.plan_hash, unattended, deadline),
                principal=who,
                summary=_plan_summary(plan, expanded, result, who, unattended, deadline),
                session_id=session_id,
            )
            rt.store.update_run(
                run_id, status=RunStatus.PENDING_APPROVAL.value, approval_id=approval.id
            )
            self._audit_run(run_id, "pending_approval", who, {"approval_id": approval.id})
            rt.notifier.notify(
                "approval_requested", {"approval_id": approval.id, "run_id": run_id, "kind": "plan"}
            )
            return {**out, "status": RunStatus.PENDING_APPROVAL.value, "approval_id": approval.id}
        self._enqueue(run_id, plan_approved=False)
        return {**out, "status": RunStatus.QUEUED.value}

    def _start_command(
        self, plan_hash: str, unattended: bool, deadline: str | None, run_id: str
    ) -> Command:
        params: dict[str, Any] = {"plan_hash": plan_hash, "unattended": unattended}
        if deadline is not None:
            params["deadline"] = deadline
        return Command("run.start", "bench", params, origin=Origin.RUN, run_id=run_id)

    def _finish_early(self, run_id: str, status: RunStatus, code: str | None) -> None:
        self._rt.store.update_run(
            run_id, status=status.value, error_code=code, finished_at=self._rt.clock.now_utc()
        )
        self._audit_run(run_id, status.value, None, {"error_code": code})
        self._expanded.pop(run_id, None)

    def _enqueue(self, run_id: str, *, plan_approved: bool) -> None:
        run = self._rt.store.get_run(run_id)
        assert run is not None  # noqa: S101 - just created
        counters = {**run.counters, "plan_approved": plan_approved}
        self._rt.store.update_run(run_id, status=RunStatus.QUEUED.value, counters=counters)
        self._audit_run(run_id, "queued", None, {"plan_approved": plan_approved})
        with self._cond:
            self._queue.append(run_id)
            self._cond.notify_all()

    # ------------------------------------------------------------------ plan approvals (APR-4)
    def on_approval(self, row: ApprovalRow) -> None:
        """Called after an admin decided a plan approval. Never raises."""
        if row.kind != "plan":
            return
        try:
            self._decided(row)
        except Exception:
            log.exception("plan approval %s: the run could not be updated", row.id)

    def _decided(self, row: ApprovalRow) -> None:
        rt = self._rt
        runs = [
            r
            for r in rt.store.list_runs(status=RunStatus.PENDING_APPROVAL.value, limit=MAX_LIST)
            if r.approval_id == row.id
        ]
        for run in runs:
            if row.status == "denied":
                self._finish_early(run.id, RunStatus.REJECTED, "APPROVAL_DENIED")
                continue
            if row.status != "approved":
                continue
            expanded = self._expanded_for(run)
            principal = rt.principal(run.started_by)
            deadline = run.counters.get("deadline")
            result = self._preflight(expanded, principal, run.unattended, deadline)
            if not result.valid:
                self._finish_early(run.id, RunStatus.REJECTED, _first_code(result))
                continue
            if row.plan_hash != binding_hash(expanded.plan_hash, run.unattended, deadline):
                self._finish_early(run.id, RunStatus.REJECTED, "APPROVAL_INVALID")
                continue
            session = rt.sessions.get(run.started_by)  # the starter's lock may pass to the run
            decision = rt.executor.decide_run_start(
                self._start_command(expanded.plan_hash, run.unattended, deadline, run.id),
                SubmitContext(principal, session_id=session.id if session else None),
                plan_approval_rules=result.approval_rules,
                approval=ResolvedApproval(row.id, True, kind="plan"),
            )
            if decision.outcome is not Outcome.ALLOW:
                self._finish_early(run.id, RunStatus.REJECTED, decision.error_code)
                continue
            self._enqueue(run.id, plan_approved=True)

    def _expanded_for(self, run: RunRow) -> ExpandedPlan:
        cached = self._expanded.get(run.id)
        if cached is not None:
            return cached
        plan_row = self._rt.store.get_plan(run.plan_hash)
        if plan_row is None:
            raise RunError(ReasonCode.NOT_ALLOWED, f"The plan of run {run.id} is missing.")
        doc = load_text(plan_row.source, Plan, file=f"run {run.id}")
        expanded = self._expand(doc.model)
        self._expanded[run.id] = expanded
        return expanded

    def tick(self) -> None:
        """On the watchdog thread: approval expiry and deadlines. Never raises."""
        try:
            self._expire_pending()
        except Exception:
            log.exception("runs: expiring pending runs failed")
        self._check_deadline()

    def _expire_pending(self) -> None:
        rt = self._rt
        for run in rt.store.list_runs(status=RunStatus.PENDING_APPROVAL.value, limit=MAX_LIST):
            approval = rt.approvals.get(run.approval_id) if run.approval_id else None
            if approval is None or approval.status in ("expired", "denied"):
                self._finish_early(run.id, RunStatus.REJECTED, "APPROVAL_EXPIRED")

    def _check_deadline(self) -> None:
        active = self._active
        if active is None or active.deadline_mono is None or active.finishing:
            return
        now = self._rt.clock.monotonic()
        if now >= active.deadline_mono and not active.deadline_hit:
            active.deadline_hit = True
            log.warning("run %s: deadline reached", active.run_id)
            active.runner.request_stop("deadline")
        limit = active.deadline_mono + active.runner.teardown_timeout_s + DEADLINE_GRACE_S
        if now >= limit and not active.forced:
            active.forced = True
            log.error("run %s: still running after the deadline; safe-state now", active.run_id)
            self._rt.safety.trigger(Trigger.RUN_DEADLINE, f"run {active.run_id} deadline")

    def _on_safe_state(self) -> None:
        """Safety cancel hook: a safe-state pass interrupts the running run."""
        active = self._active
        if active is not None and not active.finishing:
            active.runner.request_stop("safe_state")

    # ------------------------------------------------------------------ the scheduler
    def start_thread(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="run-scheduler", daemon=True)
            self._thread.start()

    def request_shutdown(self) -> None:
        """Shutdown, step 1 (ARCHITECTURE §8.8, ADR-0024): stop the scheduler and tell the
        running run to stop urgently: a running action is killed and the teardown is skipped,
        because the shutdown safe-state follows at once. Does not wait."""
        with self._cond:
            self._stopping = True
            self._cond.notify_all()
        active = self._active
        if active is not None:
            active.runner.request_stop("shutdown")

    def stop(self, reason: str = "shutdown", timeout_s: float = SHUTDOWN_JOIN_S) -> None:
        """Shutdown, step 2: stop the run as in `request_shutdown` and wait (up to
        `timeout_s`) for the run thread to record its final status."""
        self.request_shutdown()
        if self._thread is not None:
            self._thread.join(timeout=timeout_s)
            if self._thread.is_alive():
                log.error("the run thread did not end within %.0f s of the %s", timeout_s, reason)
            self._thread = None

    def _loop(self) -> None:
        while True:
            with self._cond:
                while not self._queue and not self._stopping:
                    self._cond.wait(1.0)
                if self._stopping:
                    return
                run_id = self._queue.popleft()
            try:
                self.run_now(run_id)
            except Exception:
                log.exception("run %s failed in the scheduler", run_id)
                with contextlib.suppress(Exception):
                    self._finish_early(run_id, RunStatus.ERROR, "INTERNAL_ERROR")

    def run_now(self, run_id: str) -> RunStatus:
        """Run a queued run on this thread (the scheduler; tests call it directly)."""
        rt = self._rt
        run = rt.store.get_run(run_id)
        if run is None or run.status != RunStatus.QUEUED.value:
            return RunStatus(run.status) if run else RunStatus.ERROR
        holder = f"run:{run_id}"
        if not self._take_lock(run, holder):
            run = rt.store.get_run(run_id)
            return RunStatus(run.status) if run else RunStatus.ERROR
        try:
            return self._execute(run, holder)
        finally:
            self._release(run, holder)

    def _release(self, run: RunRow, holder: str) -> None:
        if self._rt.lock.release(holder):
            with contextlib.suppress(AuditUnavailable):
                self._rt.audit.append(
                    AuditKind.LOCK,
                    event="released",
                    principal=run.started_by,
                    run_id=run.id,
                    details={"holder": holder, "why": "run_end"},
                )

    def _take_lock(self, run: RunRow, holder: str) -> bool:
        rt = self._rt
        while True:
            current = rt.store.get_run(run.id)
            if current is None or current.status != RunStatus.QUEUED.value or self._stopping:
                return False
            session = rt.sessions.get(run.started_by)
            how = None
            if rt.lock.acquire(holder):
                how = "acquired"
            elif session is not None and rt.lock.transfer(session.holder, holder):
                how = "transferred"
            if how is not None:
                with contextlib.suppress(AuditUnavailable):
                    rt.audit.append(
                        AuditKind.LOCK,
                        event=how,
                        principal=run.started_by,
                        run_id=run.id,
                        details={"holder": holder},
                    )
                return True
            with self._cond:
                self._cond.wait(LOCK_POLL_S)

    def _execute(self, run: RunRow, holder: str) -> RunStatus:
        rt = self._rt
        expanded = self._expanded_for(run)
        principal = rt.principal(run.started_by)
        now = rt.clock.now_utc()
        deadline = run.counters.get("deadline")
        deadline_s = parse_duration(deadline).seconds if deadline else None
        settings = (expanded.plan.on_infrastructure_error, rt.policy.runs.on_infrastructure_error)
        effective = "abort" if "abort" in settings else "continue"
        runner = Runner(
            run_id=run.id,
            expanded=expanded,
            principal=principal,
            unattended=run.unattended,
            plan_approved=bool(run.counters.get("plan_approved")),
            on_infrastructure_error=effective,
            executor=rt.executor,
            artifacts=rt.artifacts,
            store=rt.store,
            clock=rt.clock,
            on_progress=lambda: self._save_counters(run.id),
        )
        mono = rt.clock.monotonic()
        active = _Active(run.id, runner, mono + deadline_s if deadline_s else None)
        active.started_mono = mono
        with self._cond:  # an abort decides under the same lock (queued or running)
            started = rt.store.update_run(
                run.id,
                expect_status=RunStatus.QUEUED.value,
                status=RunStatus.RUNNING.value,
                started_at=now,
                deadline_at=now + timedelta(seconds=deadline_s) if deadline_s else None,
            )
            if started:
                self._active = active
        if not started:  # aborted while it waited for the lock
            current = rt.store.get_run(run.id)
            return RunStatus(current.status) if current else RunStatus.ERROR
        first = self._audit_run(run.id, "started", run.started_by, {"deadline": deadline})
        rt.store.update_run(run.id, audit_seq_first=first)
        try:
            if rt.safety.state is not SafetyState.NORMAL:
                outcome = RunOutcome(
                    RunStatus.ERROR, "not_normal", f"the bench is {rt.safety.state.value}"
                )
            else:
                try:
                    outcome = runner.run()
                except Exception as exc:  # fail closed: the safe-state below still runs
                    log.exception("run %s: the runner failed", run.id)
                    outcome = RunOutcome(
                        RunStatus.ERROR, "INTERNAL_ERROR", f"the runner failed: {exc}"
                    )
            active.finishing = True
            trigger = (
                Trigger.RUN_DEADLINE
                if outcome.status is RunStatus.DEADLINE_EXCEEDED
                else Trigger.RUN_END
            )
            # Always, also after a forced deadline pass: a teardown that outlived that pass may
            # have actuated again, and the run must end in the safe state (INV-6).
            rt.safety.trigger(trigger, f"run {run.id} {outcome.status.value}").wait(60)
        finally:
            self._active = None
            self._release(run, holder)  # before the run is reported final
        counters = {**run.counters, **outcome.counters}
        counters["warnings"] = list(outcome.warnings)
        counters["safe_states"] = self._safe_states(first)
        last = self._audit_run(
            run.id,
            "finished",
            run.started_by,
            {"status": outcome.status.value, "error_code": outcome.error_code},
        )
        rt.store.update_run(
            run.id,
            error_code=outcome.error_code,
            finished_at=rt.clock.now_utc(),
            counters=counters,
            audit_seq_last=last,
        )
        self._expanded.pop(run.id, None)
        try:  # the report exists before anyone sees the run final
            report = self.report_data(run.id)
            report["run"]["status"] = outcome.status.value
            write_run_report(report, rt.artifacts, run.id)
        except Exception:
            log.exception("run %s: the report could not be written", run.id)
        rt.store.update_run(run.id, status=outcome.status.value)
        rt.notifier.notify("run_finished", {"run_id": run.id, "status": outcome.status.value})
        return outcome.status

    def _safe_states(self, first: int | None) -> int:
        return sum(
            1
            for r in self._records(first, None)
            if r.get("kind") == "safe_state" and r.get("event") == "triggered"
        )

    def _save_counters(self, run_id: str) -> None:
        active = self._active
        if active is None or active.run_id != run_id:
            return
        run = self._rt.store.get_run(run_id)
        if run is None:
            return
        progress = active.runner.progress
        counters = {
            **run.counters,
            **active.runner.counters,
            "progress": {
                "case_index": progress.case_index,
                "cases_total": progress.cases_total,
                "case": progress.case,
                "step": progress.step,
            },
        }
        with contextlib.suppress(Exception):
            self._rt.store.update_run(run_id, counters=counters)

    def _audit_run(
        self, run_id: str, event: str, who: str | None, details: Mapping[str, Any]
    ) -> int | None:
        try:
            rec = self._rt.audit.append(
                AuditKind.RUN, event=event, principal=who, run_id=run_id, details=dict(details)
            )
        except AuditUnavailable as exc:
            log.error("run %s: audit unavailable (%s)", run_id, exc.message)
            return None
        return rec.seq

    # ------------------------------------------------------------------ restart (RUN-10)
    def recover_after_restart(self) -> list[str]:
        """Runs left `running` or `queued` by a previous process become `error`
        (`daemon_restart`). Called after safe-on-boot."""
        out = []
        for status in (RunStatus.RUNNING, RunStatus.QUEUED):
            for run in self._rt.store.list_runs(status=status.value, limit=MAX_LIST):
                self._finish_early(run.id, RunStatus.ERROR, "daemon_restart")
                out.append(run.id)
        return out

    # ------------------------------------------------------------------ status and abort
    def _get(self, run_id: str) -> RunRow:
        run = self._rt.store.get_run(run_id)
        if run is None:
            raise RunError(ReasonCode.INVALID_PARAMS, f"There is no run {run_id}.")
        return run

    def status(self, run_id: str) -> dict[str, Any]:
        """`run_status` (RUN-12)."""
        run = self._get(run_id)
        c = run.counters
        progress = dict(c.get("progress") or {})
        active = self._active
        elapsed = None
        eta = None
        if active is not None and active.run_id == run_id:
            live = active.runner.progress  # fresher than the stored copy
            progress.update(
                case_index=live.case_index,
                cases_total=live.cases_total,
                case=live.case,
                step=live.step,
            )
            elapsed = round(self._rt.clock.monotonic() - active.started_mono, 3)
            done = max(0, live.case_index - 1)  # cases finished
            if done:  # the measured rate of the cases so far
                eta = round(elapsed / done * max(0, live.cases_total - done), 1)
            else:  # the preflight estimate until the first case is done
                estimate = float((c.get("preflight") or {}).get("estimated_duration_s") or 0)
                eta = round(max(0.0, estimate - elapsed), 1)
        elif run.started_at and run.finished_at:
            elapsed = round((run.finished_at - run.started_at).total_seconds(), 3)
        progress.update({"elapsed_s": elapsed, "eta_s": eta})
        return {
            "run_id": run.id,
            "status": run.status,
            "error_code": run.error_code,
            "plan_hash": run.plan_hash,
            "approval_id": run.approval_id,
            "progress": progress,
            "counts": {k: c.get(k, 0) for k in ("passed", "failed", "flaky", "error", "skipped")},
            "safety": {"denied": c.get("denied", 0), "safe_states": c.get("safe_states", 0)},
            "deadline_at": run.deadline_at.isoformat() if run.deadline_at else None,
            "started_by": run.started_by,
        }

    def list_runs(
        self, *, status: str | None = None, limit: int = PAGE, cursor: str | None = None
    ) -> dict[str, Any]:
        """`run_list`, newest first. The cursor is an offset."""
        offset = int(cursor) if cursor and cursor.isdigit() else 0
        if not 1 <= limit <= MAX_LIST:
            raise RunError(ReasonCode.INVALID_PARAMS, f"limit must be 1..{MAX_LIST}.")
        rows = self._rt.store.list_runs(status=status, limit=offset + limit + 1)[offset:]
        more = len(rows) > limit
        runs = []
        for r in rows[:limit]:
            plan = self._rt.store.get_plan(r.plan_hash)
            runs.append(
                {
                    "run_id": r.id,
                    "plan_name": plan.name if plan else None,
                    "status": r.status,
                    "started_at": r.started_at.isoformat() if r.started_at else None,
                    "finished_at": r.finished_at.isoformat() if r.finished_at else None,
                    "counts": {
                        k: r.counters.get(k, 0) for k in ("passed", "failed", "flaky", "error")
                    },
                }
            )
        return {"runs": runs, "next_cursor": str(offset + limit) if more else None}

    def abort(self, who: str, run_id: str, reason: str, *, admin: bool = False) -> dict[str, Any]:
        """`run_abort`: operators abort only runs they started; admins any (EXE-9)."""
        run = self._get(run_id)
        if not admin and run.started_by != who:
            raise RunError(
                ReasonCode.ROLE_FORBIDS,
                f"Run {run_id} was started by {run.started_by}; only they or an admin can "
                "abort it.",
            )
        if run.status in {s.value for s in FINAL_RUN_STATES}:
            return {"run_id": run_id, "status": run.status}
        self._audit_run(run_id, "abort_requested", who, {"reason": reason})
        waiting = (RunStatus.QUEUED, RunStatus.PENDING_APPROVAL, RunStatus.VALIDATING)
        with self._cond:  # the scheduler starts a run under the same lock
            active = self._active
            if active is not None and active.run_id == run_id:
                active.runner.request_stop("abort")
                return {"run_id": run_id, "status": "aborting"}
            if run_id in self._queue:
                self._queue.remove(run_id)
            ended = any(
                self._rt.store.update_run(
                    run_id,
                    expect_status=st.value,
                    status=RunStatus.ABORTED.value,
                    error_code="aborted",
                    finished_at=self._rt.clock.now_utc(),
                )
                for st in waiting
            )
        if ended:
            self._audit_run(run_id, RunStatus.ABORTED.value, who, {"error_code": "aborted"})
            self._expanded.pop(run_id, None)
            return {"run_id": run_id, "status": RunStatus.ABORTED.value}
        current = self._get(run_id)
        return {"run_id": run_id, "status": current.status}

    def wait(self, run_id: str, timeout: float) -> str:
        """Block until the run is final (its report is written by then) or `timeout` passes
        (tests, the demo)."""
        import time

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            run = self._rt.store.get_run(run_id)
            if run is not None and run.status in {s.value for s in FINAL_RUN_STATES}:
                return run.status
            time.sleep(0.05)
        run = self._rt.store.get_run(run_id)
        return run.status if run else "unknown"

    # ------------------------------------------------------------------ reports (RPT-1)
    def _records(self, first: int | None, last: int | None) -> list[dict[str, Any]]:
        with contextlib.suppress(AuditUnavailable):
            self._rt.audit.flush()
        if first is None:
            return []
        return [
            r
            for r in iter_records(self._rt.data_dir / "audit")
            if r["seq"] >= first and (last is None or r["seq"] <= last)
        ]

    def report_data(self, run_id: str) -> dict[str, Any]:
        rt = self._rt
        with contextlib.suppress(AuditUnavailable):
            rt.audit.flush()
        return build_run_report(
            rt.store,
            rt.artifacts,
            rt.data_dir / "audit",
            run_id,
            bench={"name": rt.bench.name, "description": rt.bench.description},
        )

    def write_report(self, run_id: str) -> dict[str, Any]:
        """(Re)generate runs/<id>/report.{json,md,html} (RPT-1)."""
        return write_run_report(self.report_data(run_id), self._rt.artifacts, run_id)

    def report(
        self, run_id: str, fmt: str = "summary", cursor: str | None = None
    ) -> dict[str, Any]:
        """`run_report`: the summary, or a page of the Markdown or JSON text."""
        report = self.report_data(run_id)
        if fmt == "summary":
            return render.summary(report)
        text = render.render_markdown(report) if fmt == "markdown" else render.render_json(report)
        offset = int(cursor) if cursor and cursor.isdigit() else 0
        page = 16_000
        chunk = text[offset : offset + page]
        more = offset + page < len(text)
        return {"text": chunk, "next_cursor": str(offset + page) if more else None}

    def failures(
        self, run_id: str, *, group: bool = True, cursor: str | None = None
    ) -> dict[str, Any]:
        """`run_failures`."""
        self._get(run_id)
        cases = [c for c in self._rt.store.list_cases(run_id) if c.data.get("phase") is None]
        steps = self._rt.store.list_steps(run_id)
        offset = int(cursor) if cursor and cursor.isdigit() else 0
        if group:
            items = render.failure_groups(cases, steps)
            key = "groups"
        else:
            items = [
                {
                    "case": c.name,
                    "status": c.status,
                    "classification": c.classification,
                    "signature": c.signature,
                    "failure": c.data.get("failure"),
                    "artifacts": c.data.get("artifacts", []),
                }
                for c in cases
                if c.status in ("failed", "error", "flaky")
            ]
            key = "failures"
        page = items[offset : offset + PAGE]
        more = offset + PAGE < len(items)
        return {key: page, "next_cursor": str(offset + PAGE) if more else None}

    def compare(self, run_id: str, baseline_run_id: str | None = None) -> dict[str, Any]:
        """`run_compare` (RUN-13). Baseline: the previous completed run of the same plan name."""
        run = self._get(run_id)
        plan = self._rt.store.get_plan(run.plan_hash)
        if baseline_run_id is None:
            for other in self._rt.store.list_runs(limit=MAX_LIST):
                other_plan = self._rt.store.get_plan(other.plan_hash)
                if (
                    other.id != run_id
                    and other.status == RunStatus.COMPLETED.value
                    and other_plan is not None
                    and plan is not None
                    and other_plan.name == plan.name
                    and other.created_at < run.created_at
                ):
                    baseline_run_id = other.id
                    break
        if baseline_run_id is None:
            raise RunError(
                ReasonCode.INVALID_PARAMS,
                f"There is no earlier completed run of {plan.name if plan else 'this plan'}.",
                hint="Pass baseline_run_id.",
            )
        base = self._get(baseline_run_id)
        base_plan = self._rt.store.get_plan(base.plan_hash)

        def statuses(rid: str) -> dict[str, str]:
            return {
                c.name: c.status
                for c in self._rt.store.list_cases(rid)
                if c.data.get("phase") is None
            }

        result = compare(
            statuses(run_id),
            statuses(baseline_run_id),
            dict(plan.expanded.get("dut", {})) if plan else {},
            dict(base_plan.expanded.get("dut", {})) if base_plan else {},
        )
        return {"run_id": run_id, "baseline_run_id": baseline_run_id, **result}


class _PlanInvalid(Exception):
    def __init__(self, errors: list[dict[str, Any]]) -> None:
        super().__init__("invalid plan")
        self.errors = errors


def _invalid(errors: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "valid": False,
        "plan_hash": None,
        "errors": errors,
        "warnings": [],
        "expanded": {"cases": 0, "steps": 0},
        "estimated_duration_s": 0,
        "approvals_needed": [],
        "denied_steps": [],
    }


def _first_code(result: PreflightResult) -> str | None:
    if result.denied_steps:
        reasons = result.denied_steps[0]["reasons"]
        return str(reasons[0]["code"]) if reasons else "NOT_ALLOWED"
    if result.run_reasons:
        return str(result.run_reasons[0]["code"])
    return "INVALID_PARAMS"


def _plan_summary(
    plan: Plan,
    expanded: ExpandedPlan,
    result: PreflightResult,
    who: str,
    unattended: bool,
    deadline: str | None,
) -> dict[str, Any]:
    """What a human needs to decide on a plan approval (APR-1)."""
    mode = "unattended" if unattended else "attended"
    return {
        "text": (
            f"run of plan {plan.name} ({len(expanded.cases)} cases, {expanded.step_count} steps, "
            f"{mode}, deadline {deadline or 'none'}) requested by {who}"
        ),
        "plan": plan.name,
        "plan_hash": expanded.plan_hash,
        "cases": len(expanded.cases),
        "steps": expanded.step_count,
        "unattended": unattended,
        "deadline": deadline,
        "requester": who,
        "dut": dict(plan.dut),
        "estimated_duration_s": round(result.estimated_duration_s, 1),
        "approvals_needed": [a["step_ref"] for a in result.approvals_needed],
    }


def plans_dir(bench_dir: Path) -> Path:
    return bench_dir / "plans"


# ---------------------------------------------------------------------------- reports
def build_run_report(
    store: Store,
    artifacts: ArtifactStore,
    audit_dir: Path,
    run_id: str,
    *,
    bench: Mapping[str, Any],
) -> dict[str, Any]:
    """The canonical report of a run from the store and the audit log (live or offline).
    The bench and policy hashes come from the run's own audit records."""
    run = store.get_run(run_id)
    if run is None:
        raise RunError(ReasonCode.INVALID_PARAMS, f"There is no run {run_id}.")
    plan = store.get_plan(run.plan_hash)
    if plan is None:
        raise RunError(ReasonCode.INVALID_PARAMS, f"The plan of run {run_id} is missing.")
    files = [
        a for a in store.list_artifacts(run_id=run_id, limit=10_000) if "/report." not in a.path
    ]
    traces: dict[str, Any] = {}
    for a in files:
        if a.path.endswith(".asc"):
            try:
                traces[a.path] = summarize(artifacts.resolve(a.path))
            except (OSError, ValueError, ArtifactError) as exc:  # the report notes it
                traces[a.path] = {"error": str(exc)}
    first, last = run.audit_seq_first, run.audit_seq_last
    records = (
        [
            r
            for r in iter_records(audit_dir)
            if r["seq"] >= first and (last is None or r["seq"] <= last)
        ]
        if first is not None
        else []
    )
    policies = sorted({str(r["policy_hash"]) for r in records if r.get("policy_hash")})
    benches = sorted({str(r["bench_hash"]) for r in records if r.get("bench_hash")})
    plan_approval = None
    if run.approval_id:
        row = store.get_approval(run.approval_id)
        if row is not None:
            plan_approval = {
                "approval_id": row.id,
                "status": row.status,
                "decided_by": row.decided_by,
                "decided_at": row.decided_at.isoformat() if row.decided_at else None,
                "note": row.reason,
            }
    return render.build_report(
        plan_approval=plan_approval,
        run=run,
        plan=plan,
        cases=store.list_cases(run_id),
        steps=store.list_steps(run_id),
        artifacts=files,
        records=records,
        bench=bench,
        hashes={
            "bench": benches[0] if len(benches) == 1 else benches or None,
            "policy": policies[0] if len(policies) == 1 else policies or None,
            "plan": run.plan_hash,
        },
        trace_summaries=traces,
    )


def write_run_report(
    report: Mapping[str, Any], artifacts: ArtifactStore, run_id: str
) -> dict[str, Any]:
    base = f"runs/{run_id}/report"
    artifacts.write_replacing(f"{base}.json", render.render_json(report).encode(), run_id=run_id)
    artifacts.write_replacing(f"{base}.md", render.render_markdown(report).encode(), run_id=run_id)
    html = render.render_html(report).encode()
    artifacts.write_replacing(f"{base}.html", html, media_type="text/html", run_id=run_id)
    return dict(report)


# ---------------------------------------------------------------------------- offline (CLI)
class Offline:
    """Read-only access to the runs of a data directory, with or without a server running
    (SQLite WAL readers). Used by `benchwarden runs list|show`, `report` and `stats`."""

    def __init__(self, data_dir: Path) -> None:
        from benchwarden.clock import SystemClock
        from benchwarden.core.store import state_db_path

        if not state_db_path(data_dir).exists():
            raise RunError(
                ReasonCode.INVALID_PARAMS, f"{data_dir} has no state.db; no runs were recorded."
            )
        self.data_dir = data_dir
        self.store = Store.open(state_db_path(data_dir))
        self.artifacts = ArtifactStore(data_dir, self.store, SystemClock())

    def close(self) -> None:
        self.store.close()

    def _row(self, r: RunRow) -> dict[str, Any]:
        plan = self.store.get_plan(r.plan_hash)
        return {
            "run_id": r.id,
            "plan_name": plan.name if plan else None,
            "status": r.status,
            "error_code": r.error_code,
            "started_by": r.started_by,
            "created_at": r.created_at.isoformat(),
            "started_at": r.started_at.isoformat() if r.started_at else None,
            "finished_at": r.finished_at.isoformat() if r.finished_at else None,
            "counts": {
                k: r.counters.get(k, 0) for k in ("passed", "failed", "flaky", "error", "skipped")
            },
        }

    def list(self, status: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        return [self._row(r) for r in self.store.list_runs(status=status, limit=limit)]

    def show(self, run_id: str) -> dict[str, Any]:
        run = self.store.get_run(run_id)
        if run is None:
            raise RunError(ReasonCode.INVALID_PARAMS, f"There is no run {run_id}.")
        return {
            "run": self._row(run),
            "cases": [
                {
                    "idx": c.idx,
                    "name": c.name,
                    "status": c.status,
                    "classification": c.classification,
                    "attempts": c.attempts,
                }
                for c in self.store.list_cases(run_id)
            ],
        }

    def report(self, run_id: str, bench_name: str) -> dict[str, Any]:
        report = build_run_report(
            self.store, self.artifacts, self.data_dir / "audit", run_id, bench={"name": bench_name}
        )
        return write_run_report(report, self.artifacts, run_id)

    def stats(self, policy: Any, *, since: datetime | None = None) -> dict[str, Any]:
        from zoneinfo import ZoneInfo

        from benchwarden.core.policy.windows import compile_window
        from benchwarden.core.reports.stats import usage

        tw = policy.time_windows
        windows = {n: compile_window(e) for n, e in tw.windows.items()}
        tz = ZoneInfo(tw.timezone) if tw.timezone else None
        return usage(
            self.store.list_runs(limit=100_000),
            iter_records(self.data_dir / "audit"),
            windows,
            tz,
            since=since,
        )

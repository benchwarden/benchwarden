"""SafeStateController, the safety state machine, safe-on-boot and the latch (ARCHITECTURE §8).

State machine (§8.1): BOOTING -> SAFING (safe-on-boot) -> NORMAL | LATCHED | SAFE_STATE_FAILED;
NORMAL -> SAFING on any trigger; SAFING -> NORMAL (confirmed, non-latching trigger), LATCHED
(confirmed, latching trigger, or a stored latch at boot), SAFE_STATE_FAILED (a step failed after
its retries); LATCHED -> NORMAL by admin reset; SAFE_STATE_FAILED -> NORMAL by reset --force.

- Latching: `driver_fault`, `audit_unavailable` and `monitor_violation` always latch; the other
  triggers latch if they are in `session.latch_on`. A pass that starts in LATCHED or
  SAFE_STATE_FAILED ends there (only an admin reset clears a latch).
- The latch is persistent (ADR-0012): it is written to the store *and* to a fsynced marker file
  next to it before the state is reported. At boot the more severe of the stored latch, the
  marker and the pass result is entered after the safe-state sequence; an unreadable record
  latches (fail closed). If neither copy can be written, the bench enters SAFE_STATE_FAILED
  with a critical log (a restart could otherwise forget the latch).
- A pass (§8.2): fence the ticket epoch so no older queued normal job can run after it (ADR-0017),
  run the cancel hooks (running plan steps), then each `safe_state.steps` entry on its device
  worker at priority 0 with `step_timeout` and `retries`, confirming by read-back where the
  driver can (PSU output, relay contacts, periodic task count, running actions). Confirmed keys
  become known; keys of a failed step become unknown.
- Safe-state bypasses policy and is never blocked by the audit (INV-8): its records go to a
  queue written by a separate thread, so a slow or hung disk never delays a step; an audit
  failure is logged to stderr only. `SafeStateHandle.wait` also waits (within its timeout) for
  the pass's records to be written.
- Re-entrant: a trigger during SAFING is merged into the running pass (recorded); a latching
  merged trigger makes the pass end LATCHED.
- `trigger()` returns at once with a handle; the pass runs on its own thread, so the lease
  watchdog and the executor never wait for it. `boot()` runs synchronously.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import itertools
import json
import logging
import os
import queue
import threading
import time
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from benchwarden.clock import Clock
from benchwarden.config.bench import (
    Bench,
    SafeActionCancelAll,
    SafeCanStopAll,
    SafePsuOutput,
    SafeRelaySetSafe,
    SafeStateStep,
    SafeWait,
)
from benchwarden.core.audit import AuditKind, AuditWriter
from benchwarden.core.policy.context import SafetyState
from benchwarden.core.state import BenchLayout, BenchState
from benchwarden.core.store import LatchRow, Store
from benchwarden.drivers.worker import DeviceWorker, TicketIssuer, TicketKind
from benchwarden.errors import (
    AuditUnavailable,
    BenchWardenError,
    ExecCode,
    ExecutionError,
    ReasonCode,
    StoreError,
)

log = logging.getLogger(__name__)

AUDIT_LOCK_TIMEOUT_S = 0.2
BOOT_AUDIT_FLUSH_S = 2.0  # boot waits this long for its records before commands are accepted
LATCH_FILE = "latch.json"
_CONFIRM_GRACE_S = 1.0  # extra wait beyond step_timeout; the worker supervisor fires first


class Trigger(StrEnum):
    BOOT = "boot"
    SHUTDOWN = "shutdown"
    MANUAL_ADMIN = "manual_admin"
    MANUAL_AGENT = "manual_agent"
    SESSION_END = "session_end"
    LEASE_EXPIRED_ENERGIZED = "lease_expired_energized"
    RUN_DEADLINE = "run_deadline"
    RUN_END = "run_end"
    DRIVER_FAULT = "driver_fault"
    AUDIT_UNAVAILABLE = "audit_unavailable"
    MONITOR_VIOLATION = "monitor_violation"


ALWAYS_LATCH = frozenset(
    {Trigger.DRIVER_FAULT, Trigger.AUDIT_UNAVAILABLE, Trigger.MONITOR_VIOLATION}
)
LATCH_STATES = frozenset({SafetyState.LATCHED, SafetyState.SAFE_STATE_FAILED})
_SEVERITY = {SafetyState.LATCHED: 1, SafetyState.SAFE_STATE_FAILED: 2}


def latch_file_path(data_dir: Path) -> Path:
    """The latch marker next to state.db (ADR-0012, ADR-0017 addendum)."""
    return data_dir / LATCH_FILE


class SafetyError(BenchWardenError):
    """An admin safety operation that is not possible now (e.g. reset while not latched)."""

    def __init__(self, message: str, *, hint: str | None = None) -> None:
        super().__init__(ReasonCode.NOT_ALLOWED, message, hint=hint)


class StateCell:
    """The live BenchState, shared by executor, safety and monitor. Thread-safe."""

    def __init__(self, state: BenchState) -> None:
        self._lock = threading.Lock()
        self._state = state

    def get(self) -> BenchState:
        with self._lock:
            return self._state

    def update(self, change: Callable[[BenchState], BenchState]) -> BenchState:
        """Apply a pure change atomically and return the new state."""
        with self._lock:
            self._state = change(self._state)
            return self._state


class SafetyGate:
    """The safety state plus the ticket epoch, read together by the executor (ADR-0017)."""

    def __init__(self, issuer: TicketIssuer) -> None:
        self._lock = threading.Lock()
        self._issuer = issuer
        self._state = SafetyState.BOOTING
        self.trigger: str | None = None
        self.reason: str | None = None

    @property
    def state(self) -> SafetyState:
        with self._lock:
            return self._state

    def snapshot(self) -> tuple[SafetyState, int]:
        """(state, epoch) atomically: a ticket stamped with this epoch is fenced by any pass that
        began after the snapshot, and the state shows any pass that began before it."""
        with self._lock:
            return self._state, self._issuer.epoch

    def begin(self) -> None:
        """Enter SAFING and fence the epoch, as one atomic step."""
        with self._lock:
            self._issuer.fence()
            self._state = SafetyState.SAFING

    def set(
        self, state: SafetyState, trigger: str | None = None, reason: str | None = None
    ) -> None:
        with self._lock:
            self._state = state
            if trigger is not None:
                self.trigger, self.reason = trigger, reason


@dataclass(frozen=True, slots=True)
class StepResult:
    index: int
    op: str
    device: str | None
    ok: bool
    attempts: int
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "op": self.op,
            "device": self.device,
            "ok": self.ok,
            "attempts": self.attempts,
            "error": self.error,
        }


@dataclass(frozen=True, slots=True)
class SafeStateOutcome:
    pass_id: int
    triggers: tuple[str, ...]
    steps: tuple[StepResult, ...]
    confirmed: bool
    final_state: SafetyState
    started_mono: float
    finished_mono: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "triggers": list(self.triggers),
            "steps": [s.to_dict() for s in self.steps],
            "confirmed": self.confirmed,
            "safety_state": self.final_state.value,
            "duration_s": round(self.finished_mono - self.started_mono, 3),
        }


class SafeStateHandle:
    """The result of a triggered pass, available once it has finished."""

    def __init__(self, flush: Callable[[float], bool] = lambda _t: True) -> None:
        self._done = threading.Event()
        self._outcome: SafeStateOutcome | None = None
        self._flush = flush

    def _finish(self, outcome: SafeStateOutcome) -> None:
        self._outcome = outcome
        self._done.set()

    @property
    def done(self) -> bool:
        return self._done.is_set()

    def wait(self, timeout: float | None = None) -> SafeStateOutcome | None:
        """The outcome, or None if the pass is still running after `timeout` seconds. Also
        waits, within the same timeout, for the pass's audit records to be written."""
        deadline = None if timeout is None else time.monotonic() + timeout
        if not self._done.wait(timeout):
            return None
        left = 30.0 if deadline is None else max(0.0, deadline - time.monotonic())
        self._flush(left)
        return self._outcome


@dataclass
class _Pass:
    pass_id: int
    triggers: list[str]
    reasons: list[str]
    previous: SafetyState
    boot: bool
    started_mono: float
    handle: SafeStateHandle


Changes = tuple[dict[str, Any], dict[str, Any]]  # (measured/read-back values, commanded values)


class SafeStateController:
    """Runs the bench's safe-state sequence and owns the safety state machine."""

    def __init__(
        self,
        *,
        bench: Bench,
        layout: BenchLayout,
        workers: Mapping[str, DeviceWorker[Any]],
        issuer: TicketIssuer,
        state: StateCell,
        store: Store,
        audit: AuditWriter,
        clock: Clock,
        latch_on: Callable[[], Collection[str]],
        latch_file: Path,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._bench = bench
        self._layout = layout
        self._workers = workers
        self._issuer = issuer
        self._state = state
        self._store = store
        self._audit = audit
        self._clock = clock
        self._latch_on = latch_on
        self._latch_file = latch_file
        self._sleep = sleep
        self.gate = SafetyGate(issuer)
        self._mutex = threading.Lock()
        self._current: _Pass | None = None
        self._ids = itertools.count(1)
        self._cancel_hooks: list[Callable[[], object]] = []
        self._listeners: list[Callable[[SafetyState, str | None, str | None], object]] = []
        self._records: queue.SimpleQueue[dict[str, Any] | None] = queue.SimpleQueue()
        self._unwritten = 0
        self._written = threading.Condition()
        self._closed = False
        self._writer = threading.Thread(
            target=self._write_records, name="safe-state-audit", daemon=True
        )
        self._writer.start()

    # ------------------------------------------------------------------ wiring
    @property
    def state(self) -> SafetyState:
        return self.gate.state

    def add_cancel_hook(self, hook: Callable[[], object]) -> None:
        """Called at the start of every pass (e.g. to cancel running plan steps, P7)."""
        self._cancel_hooks.append(hook)

    def add_listener(
        self, listener: Callable[[SafetyState, str | None, str | None], object]
    ) -> None:
        """Called after every state change with (state, trigger, reason) (e.g. notifier)."""
        self._listeners.append(listener)

    def latches(self, trigger: str) -> bool:
        return trigger in ALWAYS_LATCH or trigger in set(self._latch_on())

    # ------------------------------------------------------------------ audit (never blocks)
    def _audit_safe(self, event: str, **fields: Any) -> None:
        """Queue a safe-state record; a separate thread writes it (INV-8). Never blocks.
        After `close()` the record is only logged."""
        with self._written:
            if self._closed:
                log.error("safe-state audit (%s) after close: not written", event)
                return
            self._unwritten += 1
        self._records.put({"event": event, **fields})

    def _write_records(self) -> None:
        while True:
            fields = self._records.get()
            if fields is None:  # close()
                return
            try:
                self._audit.append(
                    AuditKind.SAFE_STATE, sync=True, lock_timeout=AUDIT_LOCK_TIMEOUT_S, **fields
                )
            except (AuditUnavailable, ValueError) as exc:
                log.error("safe-state audit (%s) failed: %s", fields["event"], exc)
            except Exception:
                log.exception("safe-state audit (%s) failed", fields["event"])
            with self._written:
                self._unwritten -= 1
                self._written.notify_all()

    def close(self, timeout: float) -> bool:
        """Write the queued records (waiting up to `timeout` s), then stop the writer thread.
        Idempotent. Returns True if everything was written and the thread stopped."""
        flushed = self.flush_audit(timeout)
        with self._written:
            if not self._closed:
                self._closed = True
                self._records.put(None)
        self._writer.join(timeout)
        return flushed and not self._writer.is_alive()

    def flush_audit(self, timeout: float) -> bool:
        """Wait up to `timeout` s until every queued safe-state record is written (or failed)."""
        with self._written:
            return self._written.wait_for(lambda: self._unwritten == 0, timeout)

    def _notify(self, state: SafetyState, trigger: str | None, reason: str | None) -> None:
        for listener in list(self._listeners):
            try:
                listener(state, trigger, reason)
            except Exception:
                log.exception("safety listener failed")

    # ------------------------------------------------------------------ triggering
    def trigger(
        self, trigger: Trigger | str, reason: str, *, principal: str | None = None
    ) -> SafeStateHandle:
        """Start (or join) a safe-state pass. Returns at once; never raises for audit."""
        name = str(trigger)
        with self._mutex:
            current = self._current
            if current is not None:
                current.triggers.append(name)
                current.reasons.append(reason)
                self._audit_safe(
                    "merged", principal=principal, details={"trigger": name, "reason": reason}
                )
                return current.handle
            run = self._begin(name, reason, boot=False)
        self._audit_safe(
            "triggered", principal=principal, details={"trigger": name, "reason": reason}
        )
        threading.Thread(
            target=self._run, args=(run,), name=f"safe-state-{run.pass_id}", daemon=True
        ).start()
        return run.handle

    def _begin(self, trigger: str, reason: str, *, boot: bool) -> _Pass:
        """Create the pass and enter SAFING (mutex held)."""
        run = _Pass(
            next(self._ids),
            [trigger],
            [reason],
            self.gate.state,
            boot,
            self._clock.monotonic(),
            SafeStateHandle(self.flush_audit),
        )
        self._current = run
        self.gate.begin()
        return run

    def boot(self) -> SafeStateOutcome:
        """Safe-on-boot (EXE-4): run the sequence before any command, then enter the stored or
        resulting state. Synchronous."""
        with self._mutex:
            run = self._begin(Trigger.BOOT.value, "safe-on-boot", boot=True)
        self._audit_safe("triggered", details={"trigger": "boot", "reason": "safe-on-boot"})
        outcome = self._run(run)
        self.flush_audit(BOOT_AUDIT_FLUSH_S)
        return outcome

    # ------------------------------------------------------------------ the pass
    def _run(self, run: _Pass) -> SafeStateOutcome:
        for hook in list(self._cancel_hooks):
            try:
                hook()
            except Exception:
                log.exception("safe-state cancel hook failed")
        steps = tuple(
            self._run_step(i, step) for i, step in enumerate(self._bench.safe_state.steps)
        )
        confirmed = all(s.ok for s in steps)
        with self._mutex:
            final, trigger, reason = self._final(run, confirmed)
            if final in LATCH_STATES and not self._persist_latch(final, trigger, reason):
                final = SafetyState.SAFE_STATE_FAILED
                reason = f"{reason}; the latch could not be saved, so a restart would forget it"
                log.critical("LATCH NOT PERSISTED: %s", reason)
            self.gate.set(final, trigger, reason)
            self._current = None
            triggers = tuple(run.triggers)
        outcome = SafeStateOutcome(
            run.pass_id,
            triggers,
            steps,
            confirmed,
            final,
            run.started_mono,
            self._clock.monotonic(),
        )
        self._audit_safe(
            "completed" if confirmed else "failed",
            details=outcome.to_dict(),
        )
        if not confirmed:
            log.critical("SAFE STATE NOT CONFIRMED: %s", [s.to_dict() for s in steps if not s.ok])
        self._notify(final, trigger, reason)
        run.handle._finish(outcome)
        return outcome

    def _final(self, run: _Pass, confirmed: bool) -> tuple[SafetyState, str, str]:
        """The state a pass ends in, with the trigger and reason that decided it (mutex held).

        The most severe of: the state before the pass (a latch survives every pass), the stored
        latch (at boot), and a latching trigger. Without any of them: NORMAL.
        """
        trigger, reason = run.triggers[0], run.reasons[0]
        if not confirmed:
            return SafetyState.SAFE_STATE_FAILED, trigger, "a safe-state step failed"
        found: list[tuple[SafetyState, str, str]] = []
        if run.previous in LATCH_STATES:
            found.append((run.previous, self.gate.trigger or trigger, self.gate.reason or reason))
        if run.boot or run.previous is SafetyState.BOOTING:
            found.append(self._stored_latch())
        for t, r in zip(run.triggers, run.reasons, strict=True):
            if self.latches(t):
                found.append((SafetyState.LATCHED, t, r))
                break
        latched = [f for f in found if f[0] in LATCH_STATES]
        if not latched:
            return SafetyState.NORMAL, trigger, reason
        return max(latched, key=lambda f: _SEVERITY[f[0]])

    def _stored_latch(self) -> tuple[SafetyState, str, str]:
        """The persisted latch (store and marker file; the more severe), NORMAL if none.
        An unreadable copy latches (fail closed)."""
        found: list[tuple[SafetyState, str, str]] = []
        try:
            row = self._store.get_latch()
            if row is not None:
                found.append((SafetyState(row.state), row.trigger, row.reason))
        except StoreError as exc:
            found.append((SafetyState.LATCHED, "boot", f"the latch record can't be read ({exc})"))
        try:
            data = json.loads(self._latch_file.read_text(encoding="utf-8"))
            found.append((SafetyState(data["state"]), str(data["trigger"]), str(data["reason"])))
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError) as exc:
            found.append((SafetyState.LATCHED, "boot", f"the latch file can't be read ({exc})"))
        latched = [f for f in found if f[0] in LATCH_STATES]
        if not latched:
            return SafetyState.NORMAL, "boot", "no stored latch"
        return max(latched, key=lambda f: _SEVERITY[f[0]])

    def _persist_latch(self, state: SafetyState, trigger: str, reason: str) -> bool:
        """Write the latch to the store and the marker file. True if at least one copy holds."""
        at = self._clock.now_utc()
        saved = False
        try:
            self._store.set_latch(LatchRow(state.value, trigger, reason, at))
            saved = True
        except StoreError:
            log.exception("could not persist the latch in the store")
        record = {"state": state.value, "trigger": trigger, "reason": reason, "at": at.isoformat()}
        try:
            _write_durably(self._latch_file, json.dumps(record))
            saved = True
        except OSError:
            log.exception("could not write the latch file %s", self._latch_file)
        return saved

    # ------------------------------------------------------------------ steps
    def _run_step(self, index: int, step: SafeStateStep) -> StepResult:
        if isinstance(step, SafeWait):
            self._sleep(step.params.duration.seconds)
            self._audit_safe("step", details={"index": index, "op": "wait", "ok": True})
            return StepResult(index, "wait", None, True, 1)
        device = "actions" if isinstance(step, SafeActionCancelAll) else step.device
        timeout = self._bench.safe_state.step_timeout.seconds
        attempts = 1 + self._bench.safe_state.retries
        worker = self._workers.get(device)
        error = f"{device} has no working driver"
        tried = 0
        if worker is not None:
            for tried in range(1, attempts + 1):
                ticket = self._issuer.issue(device, TicketKind.SAFE_STATE, step.op)
                try:
                    future = worker.submit(ticket, self._step_job(step), timeout=timeout)
                    measured, commanded = future.result(timeout=timeout + _CONFIRM_GRACE_S)
                except ExecutionError as exc:
                    error = exc.message
                    continue
                except concurrent.futures.TimeoutError:
                    error = f"{device}: {step.op} did not finish within {timeout:g} s"
                    continue
                self._apply(commanded, measured)
                self._audit_safe(
                    "step",
                    command={"op": step.op, "device": device},
                    details={"index": index, "ok": True, "attempts": tried, "confirmed": measured},
                )
                return StepResult(index, step.op, device, True, tried)
        keys = self._step_keys(step)
        at = self._clock.now_utc()
        self._state.update(lambda s: s.mark_unknown(keys, at))
        self._audit_safe(
            "step",
            command={"op": step.op, "device": device},
            details={"index": index, "ok": False, "attempts": tried, "error": error},
        )
        return StepResult(index, step.op, device, False, tried, error)

    def _apply(self, commanded: dict[str, Any], measured: dict[str, Any]) -> None:
        at = self._clock.now_utc()
        self._state.update(lambda s: s.with_commanded(commanded, at).with_measured(measured, at))

    def _step_keys(self, step: SafeStateStep) -> list[str]:
        if isinstance(step, SafePsuOutput):
            return [f"{step.device}.{step.channel}.output"]
        if isinstance(step, SafeRelaySetSafe):
            relays = self._layout.relay_safe.get(step.device, {})
            targets = [step.params.relay] if step.params.relay else list(relays)
            return [f"{step.device}.{r}" for r in targets if r in relays]
        if isinstance(step, SafeCanStopAll):
            return [f"{step.device}.periodic_tasks"]
        return ["actions.running", "actions.energizing"]

    def _step_job(self, step: SafeStateStep) -> Callable[[Any], Changes]:
        """The driver call(s) for one step, with read-back confirmation."""
        timeout = self._bench.safe_state.step_timeout.seconds

        def fail(device: str, what: str) -> ExecutionError:
            return ExecutionError(ExecCode.DEVICE_FAULT, f"{device}: read-back shows {what}.")

        if isinstance(step, SafePsuOutput):
            ch, dev = step.channel, step.device

            def psu_off(d: Any) -> Changes:
                d.output(ch, False, timeout=timeout)
                if not d.capabilities.readback:
                    return {}, {f"{dev}.{ch}.output": False}
                rb = d.read_back(ch, timeout=timeout)
                if rb.output:
                    raise fail(dev, f"{ch} output still on")
                return {
                    f"{dev}.{ch}.output": False,
                    f"{dev}.{ch}.voltage": rb.voltage,
                    f"{dev}.{ch}.current_limit": rb.current_limit,
                }, {}

            return psu_off
        if isinstance(step, SafeRelaySetSafe):
            dev = step.device
            safe = dict(self._layout.relay_safe.get(dev, {}))
            targets = [step.params.relay] if step.params.relay else list(safe)

            def relays_safe(d: Any) -> Changes:
                measured: dict[str, Any] = {}
                commanded: dict[str, Any] = {}
                for relay in targets:
                    d.set(relay, safe[relay], timeout=timeout)
                    if d.capabilities.readback:
                        got = d.get(relay, timeout=timeout)
                        if got != safe[relay]:
                            raise fail(dev, f"{relay} {got}, expected {safe[relay]}")
                        measured[f"{dev}.{relay}"] = got
                    else:
                        commanded[f"{dev}.{relay}"] = safe[relay]
                return measured, commanded

            return relays_safe
        if isinstance(step, SafeCanStopAll):
            dev = step.device

            def can_stop(d: Any) -> Changes:
                d.periodic_stop_all(timeout=timeout)
                if d.periodic_count():
                    raise fail(dev, f"{d.periodic_count()} periodic task(s) still running")
                return {f"{dev}.periodic_tasks": 0}, {}

            return can_stop

        def actions_cancel(d: Any) -> Changes:
            d.cancel_all(timeout=timeout)
            if d.running():
                raise fail("actions", f"{d.running()} action(s) still running")
            return {"actions.running": 0, "actions.energizing": 0}, {}

        return actions_cancel

    # ------------------------------------------------------------------ reset (admin only)
    def reset(self, admin: str, *, force: bool = False) -> SafetyState:
        """Clear a latch (admin API / CLI only, ARCHITECTURE §8.4). Audited; raises SafetyError,
        AuditUnavailable or StoreError, in which case the bench stays latched."""
        with self._mutex:
            state = self.gate.state
            if self._current is not None or state in (SafetyState.SAFING, SafetyState.BOOTING):
                raise SafetyError("Safe-state is running; reset after it has finished.")
            if state not in LATCH_STATES:
                raise SafetyError(
                    f"The bench is {state.value}, not latched; there is nothing to reset."
                )
            if state is SafetyState.SAFE_STATE_FAILED and not force:
                raise SafetyError(
                    "The last safe-state sequence did not complete, so a plain reset is refused.",
                    hint="Check the bench physically, then run: benchwarden reset --force",
                )
            stored = self._store.get_latch()
            self._store.clear_latch()
            marker = self._clear_latch_file()
            try:
                self._audit.append(
                    AuditKind.ADMIN,
                    event="reset",
                    principal=admin,
                    sync=True,
                    details={"from": state.value, "force": force, "trigger": self.gate.trigger},
                )
            except AuditUnavailable:
                if stored is not None:
                    self._store.set_latch(stored)
                if marker is not None:
                    with contextlib.suppress(OSError):
                        _write_durably(self._latch_file, marker)
                raise
            self.gate.set(SafetyState.NORMAL, "reset", f"reset by {admin}")
        self._notify(SafetyState.NORMAL, "reset", f"reset by {admin}")
        return SafetyState.NORMAL

    def _clear_latch_file(self) -> str | None:
        """Remove the latch marker; returns its old content (to restore). A marker that can't
        be removed latches the bench again at the next start, which is the safe side."""
        try:
            content = self._latch_file.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError:
            log.exception("could not read the latch file %s", self._latch_file)
            return None
        try:
            self._latch_file.unlink()
        except OSError:
            log.exception("could not remove the latch file %s", self._latch_file)
        return content


def _write_durably(path: Path, text: str) -> None:
    """Write a small file atomically and fsync it (and its directory where possible)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(path)
    if os.name == "posix":
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

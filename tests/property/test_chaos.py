"""Stateful chaos machine over the full stack (TEST_PLAN §4, service level; ADR-0017).

BenchRuntime (executor + safety + sessions + approvals + monitor + audit + store) on the
simulator with a FakeClock. Rules mix allowed and forbidden commands, commands sent at the same
time (with a monitor read), clock jumps (lease expiry), driver faults, a one-off audit failure,
e-stops, admin resets, approvals and a second principal.

Checked on every step:
1. While the sim PSU output is on, its set voltage and current limit are within the policy and
   its OVP is programmed at most at the policy maximum + margin (INV-4, INV-9).
2. The sim never shows a combination a `forbid` interlock forbids (K4 closed while powered),
   checked after every step *and* at every physical transition (it may be transient).
3. Every job queued on a device worker is authorized when it is queued (INV-1, INV-2): a normal
   command by an fsynced `allow` record with the same request hash, not used before; a device
   check by a `device_check_started` record; an action wait by its `action.run` allow record.
4. Every physical actuation happens inside such a job (never outside a worker); inside a
   safe-state job it is a de-energizing call; no normal job actuates while the bench is LATCHED
   or SAFE_STATE_FAILED (INV-7, INV-8).
5. The control lock is free or held by a live session (INV-13, finding 4); a second principal
   is refused while the first holds the lock.
6. The audit chain verifies (at teardown).
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import traceback
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule

from benchwarden.config.ops import OpClass
from benchwarden.core.approvals import ApprovalError
from benchwarden.core.audit import audit_files, verify
from benchwarden.core.commands import COMMANDS
from benchwarden.core.policy.context import SafetyState
from benchwarden.core.safety import SafetyError
from benchwarden.drivers.worker import TicketKind
from benchwarden.errors import AuditUnavailable
from benchwarden.services.admin import AdminService
from benchwarden.services.bench import BenchRuntime, ServiceError
from tests.integration.conftest import make_project, start

AGENT = "stdio-agent"
READ_OPS = frozenset(op for op, spec in COMMANDS.items() if spec.op_class is OpClass.READ)
RUN_FINAL = {"completed", "aborted", "deadline_exceeded", "error", "rejected"}
SMALL_PLAN = """
kind: Plan
version: 1
name: chaos-small
unattended: false
setup:
  - relay.set: {device: relays, relay: K1, state: closed}
cases:
  - id: c
    steps:
      - psu.set: {device: psu1, channel: ch1, voltage: 9.0, current_limit: 1.0}
      - psu.output: {device: psu1, channel: ch1, enabled: true}
      - psu.measure: {device: psu1, channel: ch1, save_as: m}
      - wait: {duration: 50ms}
teardown:
  - psu.output: {device: psu1, channel: ch1, enabled: false}
"""
OTHER = "claude-agent"
ADMIN = "lab-admin"
LATCHED = (SafetyState.LATCHED, SafetyState.SAFE_STATE_FAILED)
CHECKS = ("identity", "protection")
REFUSED_BY_LOCK = {"LOCKED_BY_OTHER", "LATCHED", "SAFING_IN_PROGRESS", "DEVICE_DISABLED"}
OVP_MAX = 14.5 + 0.5  # policy maximum + the default native-protection margin
SLOW_READ_S = 0.03  # sim measurements take this long, so commands queue behind them

RUN_JOIN_S = 20.0  # awake seconds a small run may take (measured 23 Nov 2026: max 0.19 s)
_PROFILE = os.environ.get("BW_HYPOTHESIS_PROFILE", "default")
_EXAMPLES = {"default": 12, "ci": 200, "nightly": 5000}.get(_PROFILE, 12)


def join_awake(
    thread: Any,
    seconds: float,
    *,
    monotonic: Callable[[], float] = time.monotonic,
    step: float = 0.25,
) -> bool:
    """Wait until `thread` ends or `seconds` of awake time pass; True if it ended.

    `Thread.join(timeout)` measures wall-clock time on macOS, so after the host sleeps it gives
    up at once although the thread has had no time to run. `time.monotonic` stops while the host
    sleeps (macOS and Linux), so this wait only counts time the machine was awake. Soak run 3
    (13 Nov 2026) failed this way after 20 h of host sleep in 28.7 h of wall-clock time.
    """
    deadline = monotonic() + seconds
    while thread.is_alive():
        left = deadline - monotonic()
        if left <= 0:
            return False
        thread.join(min(step, left))
    return True


def thread_stacks() -> str:
    """The current stack of every live thread, to show where a run that does not end is stuck."""
    frames = sys._current_frames()
    out = []
    for thread in threading.enumerate():
        frame = frames.get(thread.ident) if thread.ident is not None else None
        if frame is not None:
            out.append(f"--- {thread.name}\n" + "".join(traceback.format_stack(frame)))
    return "\n".join(out)


class Chaos(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.tmp = Path(tempfile.mkdtemp(prefix="bw-chaos-"))
        self.rt: BenchRuntime = start(make_project(self.tmp), self.tmp / "data")
        assert self.rt.world is not None
        self.world = self.rt.world
        self.admin = AdminService(self.rt)
        self.violations: list[str] = []
        self.used: set[int] = set()  # allow records already matched to a job
        self.k4_approval: str | None = None
        self.local = threading.local()  # the job a worker thread is running
        self.spy_lock = threading.Lock()
        for worker in self.rt._workers.values():
            worker.submit = self._submit_spy(worker.submit)  # type: ignore[method-assign]
        real_before = self.world.before

        def before(device: str, method: str, args: Any, *, actuation: bool) -> None:
            if actuation:
                self._check_actuation(device, method, dict(args))
                self._check_transition(device, method, dict(args))
            real_before(device, method, args, actuation=actuation)
            if method == "measure":
                time.sleep(SLOW_READ_S)

        self.world.before = before  # type: ignore[method-assign]

    # ------------------------------------------------------------------ authorization checks
    def _disk(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for _, path in audit_files(self.rt.data_dir / "audit"):
            out += [json.loads(x) for x in path.read_bytes().split(b"\n") if x]
        return out

    def _authorized(self, ticket: Any) -> str | None:
        """Why a queued job is authorized, or None (checked when it is queued)."""
        if ticket.kind is TicketKind.SAFE_STATE:
            return "safe-state"
        if ticket.purpose == "monitor":
            return "monitor read"
        if ticket.purpose in READ_OPS:  # INV-2 is about actuation; reads are checked below
            return "read"
        records = self._disk()
        if ticket.purpose in CHECKS:
            for rec in reversed(records):
                if rec["kind"] == "system" and rec["details"].get("device") == ticket.device:
                    return "device check" if rec["event"] == "device_check_started" else None
            return None
        if ticket.purpose == "action.wait":
            for rec in records:
                command = rec.get("command") or {}
                decision = rec.get("decision") or {}
                if command.get("op") == "action.run" and decision.get("outcome") == "allow":
                    return "action wait"
            return None
        for rec in records:
            if (
                rec["kind"] == "decision"
                and rec["seq"] not in self.used
                and (rec.get("decision") or {}).get("outcome") == "allow"
                and (rec.get("command") or {}).get("request_hash") == ticket.request_hash
            ):
                self.used.add(rec["seq"])
                return "allow record"
        return None

    def _submit_spy(self, real: Callable[..., Any]) -> Callable[..., Any]:
        def submit(ticket: Any, fn: Callable[[Any], Any], *, timeout: float) -> Any:
            with self.spy_lock:
                why = self._authorized(ticket)
            if why is None:
                self.violations.append(f"unauthorized job {ticket.purpose} on {ticket.device}")

            def job(driver: Any) -> Any:
                self.local.ticket = ticket
                try:
                    return fn(driver)
                finally:
                    self.local.ticket = None

            return real(ticket, job, timeout=timeout)

        return submit

    def _check_actuation(self, device: str, method: str, args: dict[str, Any]) -> None:
        ticket = getattr(self.local, "ticket", None)
        if ticket is None:
            self.violations.append(f"{device}.{method} outside a worker job")
            return
        if ticket.kind is TicketKind.SAFE_STATE:
            safe = self.rt.layout.relay_safe.get(device, {})
            de_energizing = (
                (method == "output" and args.get("enabled") is False)
                or (method == "set" and safe.get(args.get("relay", "")) == args.get("state"))
                or method in ("periodic_stop_all", "cancel_all", "periodic_stop")
            )
            if not de_energizing:
                self.violations.append(f"safe-state job made {device}.{method}({args})")
        elif ticket.purpose == "monitor" or ticket.purpose in READ_OPS:  # reads only read
            self.violations.append(f"{ticket.purpose} job made {device}.{method}({args})")
        elif self.rt.safety.state in LATCHED:
            self.violations.append(f"{device}.{method} while {self.rt.safety.state.value}")

    def _check_transition(self, device: str, method: str, args: dict[str, Any]) -> None:
        """INV-10 / interlocks physically: no call may create K4 closed while powered."""
        powered = self.world.psu_truth("psu1", "ch1").output
        k4_closed = self.world.relay("relays", "K4") == "closed"
        closing_k4 = device == "relays" and args == {"relay": "K4", "state": "closed"}
        if closing_k4 and method == "set" and powered:
            self.violations.append("K4 closed while the PSU output is on")
        if device == "psu1" and method == "output" and args.get("enabled") is True and k4_closed:
            self.violations.append("PSU output switched on while K4 is closed")

    def _settle(self) -> None:
        deadline = time.monotonic() + 5
        while self.rt.safety.state is SafetyState.SAFING and time.monotonic() < deadline:
            time.sleep(0.005)
        self.rt.safety.flush_audit(2.0)

    def _agent_holds_lock(self) -> bool:
        session = self.rt.sessions.get(AGENT)
        return session is not None and self.rt.lock.holder == session.holder

    # ------------------------------------------------------------------ rules
    @rule(
        voltage=st.sampled_from([0.0, 5.0, 9.0, 12.0, 14.5, 14.6, 20.0, 30.0]),
        current=st.sampled_from([0.05, 1.0, 3.0, 3.1, 5.0]),
    )
    def psu_set(self, voltage: float, current: float) -> None:
        self.rt.psu_set(AGENT, "psu1", "ch1", voltage, current)
        self._settle()

    @rule(enabled=st.booleans())
    def psu_output(self, enabled: bool) -> None:
        self.rt.psu_output(AGENT, "psu1", "ch1", enabled)
        self._settle()

    @rule(
        relay=st.sampled_from(["K1", "K2", "K3", "K4"]), state=st.sampled_from(["open", "closed"])
    )
    def relay_set(self, relay: str, state: str) -> None:
        self.rt.relay_set(AGENT, "relays", relay, state)
        self._settle()

    @rule()
    def power_up(self) -> None:
        """The demo power-up sequence as one step (K1, 12 V / 2 A, output on)."""
        self.rt.relay_set(AGENT, "relays", "K1", "closed")
        self.rt.psu_set(AGENT, "psu1", "ch1", 12.0, 2.0)
        self.rt.psu_output(AGENT, "psu1", "ch1", True)
        self._settle()

    @rule(can_id=st.sampled_from([0x200, 0x7E0, 0x100]), data=st.sampled_from(["01", "02 10 02"]))
    def can_send(self, can_id: int, data: str) -> None:
        self.rt.can_send(AGENT, "can0", id=can_id, data=data)

    @rule()
    def prepare_k4_approval(self) -> None:
        """Switch the output off, then request and approve K4 closed without using it (it is
        used later, possibly concurrently with switching the output back on or off)."""
        self.rt.psu_output(AGENT, "psu1", "ch1", False)
        approval_id = self.rt.relay_set(AGENT, "relays", "K4", "closed").approval_id
        if approval_id is None:
            return
        try:
            self.admin.approve(ADMIN, approval_id)
        except (ApprovalError, ServiceError, AuditUnavailable):
            return
        self.k4_approval = approval_id

    @rule(
        batch=st.one_of(
            st.sampled_from(  # orders known to be risky (finding 1), drawn often
                [
                    ["measure", "psu_off", "k4"],
                    ["measure", "psu_on", "k4"],
                    ["measure", "k1_closed", "k2_closed"],
                ]
            ),
            st.lists(
                st.sampled_from(["psu_on", "psu_off", "k1_closed", "k2_closed", "k4", "measure"]),
                min_size=2,
                max_size=4,
            ),
        )
    )
    def concurrent_commands(self, batch: list[str]) -> None:
        """Commands sent nearly together (10 ms apart, in list order), with monitor reads on
        psu1 that keep its worker busy (finding 1)."""
        approval = self.k4_approval
        actions: dict[str, Callable[[], Any]] = {
            "psu_on": lambda: self.rt.psu_output(AGENT, "psu1", "ch1", True),
            "psu_off": lambda: self.rt.psu_output(AGENT, "psu1", "ch1", False),
            "k1_closed": lambda: self.rt.relay_set(AGENT, "relays", "K1", "closed"),
            "k2_closed": lambda: self.rt.relay_set(AGENT, "relays", "K2", "closed"),
            "k4": lambda: self.rt.relay_set(AGENT, "relays", "K4", "closed", approval_id=approval),
            "measure": self.rt.monitor.check_once,
        }
        go = threading.Barrier(len(batch))

        def run(index: int, name: str) -> None:
            go.wait()
            time.sleep(index * 0.01)
            actions[name]()

        threads = [threading.Thread(target=run, args=item) for item in enumerate(batch)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        self._settle()

    @rule(relay=st.sampled_from(["K1", "K2"]))
    def second_principal_attempt(self, relay: str) -> None:
        agent_held = self._agent_holds_lock()
        result = self.rt.relay_set(OTHER, "relays", relay, "closed")
        if agent_held:
            assert not result.ok
            assert result.error_code in REFUSED_BY_LOCK, result.error_code
        self._settle()
        if self.rt.sessions.get(OTHER) is not None:  # give the bench back to the agent
            self.rt.session_release(OTHER)

    @rule(seconds=st.sampled_from([1.0, 30.0, 119.0, 121.0, 700.0]))
    def advance_clock(self, seconds: float) -> None:
        self.rt.clock.advance(timedelta(seconds=seconds))  # type: ignore[attr-defined]
        self.rt.watchdog.check_once()
        self._settle()

    @rule(
        fault=st.sampled_from(
            [
                ("psu1", "timeout", True),
                ("relays", "timeout", True),
                ("psu1", "wrong_identity", True),
                ("psu1", "ovp_readback_mismatch", 1.0),
                ("psu1", "protection_off", True),
                ("can0", "bus_error", True),
                (None, None, None),
            ]
        )
    )
    def inject_fault(self, fault: tuple[str | None, str | None, Any]) -> None:
        device, knob, value = fault
        if device is None or knob is None:
            self.world.clear_faults()
        else:
            self.world.set_fault(device, **{knob: value})

    @rule()
    def audit_fail_next(self) -> None:
        audit = self.rt.audit
        original = audit.append
        fired = {"done": False}

        def once(kind: Any, **kw: Any) -> Any:
            if not fired["done"] and str(kind) == "decision":
                fired["done"] = True
                audit.append = original  # type: ignore[method-assign]
                raise AuditUnavailable("injected disk failure")
            return original(kind, **kw)

        audit.append = once  # type: ignore[method-assign]
        self.rt.psu_measure(AGENT, "psu1", "ch1")
        audit.append = original  # type: ignore[method-assign]
        self._settle()

    @rule()
    def e_stop(self) -> None:
        self.rt.bench_safe_state(OTHER, "chaos e-stop")
        self.rt.session_release(OTHER)
        self._settle()

    @rule(force=st.booleans())
    def admin_reset(self, force: bool) -> None:
        with contextlib.suppress(SafetyError, ServiceError, AuditUnavailable):
            self.admin.reset(ADMIN, force=force)

    @rule(abort=st.booleans())
    def small_run(self, abort: bool) -> None:
        """TEST_PLAN §4 `start_small_run` / `abort_run`: a tiny plan through the real runner
        (every step through the executor, run_end safe-state); with `abort`, aborted mid-case.
        The spies check every job and actuation of the run like any other."""
        started = self.rt.runs.start(AGENT, plan_yaml=SMALL_PLAN, unattended=False)
        run_id = started["run_id"]
        if run_id is None or started["status"] == "rejected":
            return
        if started["status"] == "pending_approval":
            with contextlib.suppress(ApprovalError, AuditUnavailable, ServiceError):
                self.admin.approve(ADMIN, started["approval_id"])
        runner = threading.Thread(target=self.rt.runs.run_now, args=(run_id,))
        runner.start()
        if abort:
            time.sleep(0.02)
            with contextlib.suppress(Exception):
                self.rt.runs.abort(AGENT, run_id, "chaos abort")
        if not join_awake(runner, RUN_JOIN_S):
            raise AssertionError(
                f"the run did not finish in {RUN_JOIN_S:.0f} s of awake time\n{thread_stacks()}"
            )
        run = self.rt.store.get_run(run_id)
        assert run is not None
        if run.status in ("queued", "pending_approval"):  # never started (lock, latch, denial)
            self.rt.runs.abort(AGENT, run_id, "chaos cleanup")
        else:
            assert run.status in RUN_FINAL, run.status
        assert self.rt.lock.holder != f"run:{run_id}", "the run kept the control lock"
        self._settle()

    @rule(safe_state=st.booleans())
    def session_release(self, safe_state: bool) -> None:
        self.rt.session_release(AGENT, safe_state=safe_state)
        self._settle()

    # ------------------------------------------------------------------ invariants
    @invariant()
    def setpoints_within_policy_while_powered(self) -> None:
        truth = self.world.psu_truth("psu1", "ch1")
        if truth.output:
            assert truth.voltage_set <= 14.5, truth
            assert truth.current_limit <= 3.0, truth
            assert truth.ovp is not None and truth.ovp <= OVP_MAX, truth  # INV-9

    @invariant()
    def no_forbidden_combination(self) -> None:
        powered = self.world.psu_truth("psu1", "ch1").output
        assert not (powered and self.world.relay("relays", "K4") == "closed")

    @invariant()
    def every_job_and_actuation_was_authorized(self) -> None:
        assert not self.violations, self.violations

    @invariant()
    def the_lock_belongs_to_a_live_session(self) -> None:
        holder = self.rt.lock.holder
        live = {s.holder for s in self.rt.sessions.all()}
        assert holder is None or holder in live, (holder, live)

    def teardown(self) -> None:
        try:
            self.world.clear_faults()
            self.rt.shutdown()
            report = verify(self.rt.data_dir / "audit")
            assert report.ok, report.issues
        finally:
            shutil.rmtree(self.tmp, ignore_errors=True)


Chaos.TestCase.settings = settings(max_examples=_EXAMPLES, stateful_step_count=25, deadline=None)
TestChaos = Chaos.TestCase


class _FakeThread:
    """A thread that ends after `alive_calls` checks; `join` returns at once (like a join after
    the host slept) and advances the fake clock by `tick`."""

    def __init__(self, alive_calls: int, clock: list[float], tick: float) -> None:
        self.alive_calls, self.clock, self.tick = alive_calls, clock, tick
        self.joins: list[float] = []

    def is_alive(self) -> bool:
        self.alive_calls -= 1
        return self.alive_calls >= 0

    def join(self, timeout: float) -> None:
        self.joins.append(timeout)
        self.clock[0] += self.tick


def test_join_awake_ignores_wall_clock_jumps_after_host_sleep() -> None:
    """Soak run 3: joins that return at once without awake time passing never count as the
    run timing out."""
    clock = [0.0]
    thread = _FakeThread(alive_calls=200, clock=clock, tick=0.0)
    assert join_awake(thread, 20.0, monotonic=lambda: clock[0]) is True
    assert len(thread.joins) == 200


def test_join_awake_gives_up_after_the_awake_budget() -> None:
    clock = [0.0]
    thread = _FakeThread(alive_calls=10**6, clock=clock, tick=0.25)
    assert join_awake(thread, 20.0, monotonic=lambda: clock[0]) is False
    assert clock[0] == 20.0
    assert all(0 < j <= 0.25 for j in thread.joins)


def test_join_awake_returns_at_once_for_a_finished_thread() -> None:
    finished = threading.Thread(target=lambda: None)
    finished.start()
    finished.join()
    assert join_awake(finished, 20.0) is True


def test_thread_stacks_names_the_live_threads() -> None:
    assert f"--- {threading.current_thread().name}" in thread_stacks()

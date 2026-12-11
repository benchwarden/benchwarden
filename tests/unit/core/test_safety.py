"""SafeStateController and the safety state machine on the sim bench (EXE-2..4, INV-6..8).

Each test asserts physical truth in the simulator, not only return values.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from benchwarden.clock import SystemClock
from benchwarden.core.policy.context import SafetyState
from benchwarden.core.safety import ALWAYS_LATCH, SafetyError, Trigger, latch_file_path
from benchwarden.core.store import LatchRow
from benchwarden.drivers.worker import TicketKind
from benchwarden.errors import AuditUnavailable, ExecCode, ExecutionError, StoreError
from tests.rig import T0, Rig
from tests.sim_project import sim_policy


@pytest.fixture
def rig(tmp_path: Path) -> Iterator[Rig]:
    r = Rig(tmp_path)
    yield r
    r.close()


def booted(rig: Rig) -> Rig:
    outcome = rig.safety.boot()
    assert outcome.confirmed and rig.safety.state is SafetyState.NORMAL
    return rig


def wait(handle: Any, timeout: float = 5.0) -> Any:
    outcome = handle.wait(timeout)
    assert outcome is not None, "safe-state did not finish in time"
    return outcome


# ---------------------------------------------------------------- safe-on-boot (EXE-4)
def test_safe_on_boot_turns_an_energized_bench_safe(rig: Rig) -> None:
    rig.energize()
    assert rig.safety.state is SafetyState.BOOTING
    outcome = rig.safety.boot()
    assert outcome.confirmed
    assert outcome.triggers == ("boot",)
    assert rig.safety.state is SafetyState.NORMAL
    assert rig.physically_safe()
    assert rig.world.relays["relays"]["K3"] == "closed"  # its safe position is closed
    assert [s.op for s in outcome.steps] == [
        "can.periodic_stop_all",
        "action.cancel_all",
        "psu.output",
        "wait",
        "relay.set_safe",
    ]
    assert rig.slept == [0.2]
    state = rig.state.get()
    assert state.lookup("psu1.ch1.output") == (True, False)
    assert state.lookup("psu1.ch1.voltage") == (True, 12.0)  # read back
    assert state.lookup("relays.K1") == (True, "open")
    assert state.lookup("can0.periodic_tasks") == (True, 0)
    assert state.energized_state() is False
    events = [r["event"] for r in rig.records("safe_state")]
    assert events == ["triggered", "step", "step", "step", "step", "step", "completed"]


def test_boot_re_enters_a_persisted_latch(rig: Rig) -> None:
    """T-INV7-restart groundwork: a latch survives a restart (ADR-0012)."""
    rig.store.set_latch(LatchRow("LATCHED", "lease_expired_energized", "agent vanished", T0))
    rig.energize()
    outcome = rig.safety.boot()
    assert outcome.confirmed and rig.physically_safe()
    assert rig.safety.state is SafetyState.LATCHED
    assert rig.safety.gate.trigger == "lease_expired_energized"


def test_boot_re_enters_a_persisted_safe_state_failure(rig: Rig) -> None:
    rig.store.set_latch(LatchRow("SAFE_STATE_FAILED", "driver_fault", "psu1 hung", T0))
    rig.safety.boot()
    assert rig.safety.state is SafetyState.SAFE_STATE_FAILED


def test_unreadable_latch_record_latches(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken() -> None:
        raise StoreError("state.db is unusable")

    monkeypatch.setattr(rig.store, "get_latch", broken)
    rig.safety.boot()
    assert rig.safety.state is SafetyState.LATCHED
    assert "can't be read" in (rig.safety.gate.reason or "")


def test_failing_boot_ends_in_safe_state_failed_and_persists_it(rig: Rig) -> None:
    rig.energize()
    rig.world.set_fault("psu1", timeout=True)
    outcome = rig.safety.boot()
    assert not outcome.confirmed
    assert rig.safety.state is SafetyState.SAFE_STATE_FAILED
    psu_step = next(s for s in outcome.steps if s.op == "psu.output")
    assert (psu_step.ok, psu_step.attempts) == (False, 3)  # 1 + retries: 2
    assert "timed out" in (psu_step.error or "")
    assert rig.world.psu_truth("psu1", "ch1").output  # physically still on: not confirmed
    latch = rig.store.get_latch()
    assert latch is not None and latch.state == "SAFE_STATE_FAILED"
    assert rig.state.get().lookup("psu1.ch1.output") == (False, None)  # unknown
    assert rig.records("safe_state")[-1]["event"] == "failed"
    # The other steps still ran: relays are safe.
    assert rig.world.relays["relays"]["K1"] == "open"


def test_a_trigger_before_boot_still_honours_the_stored_latch(rig: Rig) -> None:
    rig.store.set_latch(LatchRow("LATCHED", "manual_agent", "e-stop", T0))
    wait(rig.safety.trigger(Trigger.MANUAL_ADMIN, "before boot"))
    assert rig.safety.state is SafetyState.LATCHED


# ---------------------------------------------------------------- triggers and latching (§8.1)
@pytest.mark.parametrize(
    ("trigger", "latched"),
    [
        (Trigger.MANUAL_ADMIN, False),
        (Trigger.MANUAL_AGENT, True),  # in latch_on by default
        (Trigger.SESSION_END, False),
        (Trigger.LEASE_EXPIRED_ENERGIZED, True),
        (Trigger.RUN_DEADLINE, True),
        (Trigger.RUN_END, False),
        (Trigger.DRIVER_FAULT, True),
        (Trigger.AUDIT_UNAVAILABLE, True),
        (Trigger.MONITOR_VIOLATION, True),
        (Trigger.SHUTDOWN, False),
    ],
)
def test_trigger_table(rig: Rig, trigger: Trigger, latched: bool) -> None:
    """INV-6: every trigger runs the sequence; INV-7: latching ones latch (persistently)."""
    booted(rig)
    rig.energize()
    outcome = wait(rig.safety.trigger(trigger, "test", principal="someone"))
    assert outcome.confirmed and rig.physically_safe()
    expected = SafetyState.LATCHED if latched else SafetyState.NORMAL
    assert rig.safety.state is expected
    assert (rig.store.get_latch() is not None) is latched
    triggered = [r for r in rig.records("safe_state") if r["event"] == "triggered"][-1]
    assert triggered["details"] == {"trigger": trigger.value, "reason": "test"}
    assert triggered["principal"] == "someone"


def test_some_triggers_always_latch(tmp_path: Path) -> None:
    policy = sim_policy().model_copy(
        update={"session": sim_policy().session.model_copy(update={"latch_on": []})}
    )
    r = Rig(tmp_path, policy=policy)
    try:
        booted(r)
        for trigger in sorted(ALWAYS_LATCH):
            assert r.safety.latches(trigger)
        assert not r.safety.latches(Trigger.MANUAL_AGENT)
        wait(r.safety.trigger(Trigger.MANUAL_AGENT, "e-stop"))
        assert r.safety.state is SafetyState.NORMAL
    finally:
        r.close()


def test_latch_on_can_make_session_end_latch(tmp_path: Path) -> None:
    policy = sim_policy().model_copy(
        update={"session": sim_policy().session.model_copy(update={"latch_on": ["session_end"]})}
    )
    r = Rig(tmp_path, policy=policy)
    try:
        booted(r)
        wait(r.safety.trigger(Trigger.SESSION_END, "release"))
        assert r.safety.state is SafetyState.LATCHED
    finally:
        r.close()


def test_a_latched_bench_stays_latched_through_another_pass(rig: Rig) -> None:
    booted(rig)
    wait(rig.safety.trigger(Trigger.MANUAL_AGENT, "e-stop"))
    wait(rig.safety.trigger(Trigger.MANUAL_ADMIN, "again"))
    assert rig.safety.state is SafetyState.LATCHED
    assert rig.safety.gate.trigger == "manual_agent"


def test_trigger_fences_the_ticket_epoch(rig: Rig) -> None:
    booted(rig)
    epoch = rig.issuer.epoch
    wait(rig.safety.trigger(Trigger.MANUAL_ADMIN, "x"))
    assert rig.issuer.epoch == epoch + 1


# ---------------------------------------------------------------- re-entrancy (§8.2)
def test_triggers_during_safing_are_merged(rig: Rig) -> None:
    booted(rig)
    rig.world.set_fault("relays", hang=True)
    first = rig.safety.trigger(Trigger.MANUAL_ADMIN, "first")
    deadline = time.monotonic() + 2
    while rig.safety.state is not SafetyState.SAFING and time.monotonic() < deadline:
        time.sleep(0.005)
    second = rig.safety.trigger(Trigger.MANUAL_AGENT, "second (latching)")
    assert second is first
    assert first.wait(0.05) is None and not first.done
    rig.world.release_hang()
    outcome = wait(first)
    assert outcome.triggers == ("manual_admin", "manual_agent")
    assert rig.safety.state is SafetyState.LATCHED
    assert "merged" in [r["event"] for r in rig.records("safe_state")]


# ---------------------------------------------------------------- INV-8
def test_safe_state_completes_with_the_audit_down(rig: Rig) -> None:
    """T-INV8-auditdown: safety beats audit."""
    booted(rig)
    rig.energize()
    rig.audit.close()
    outcome = wait(rig.safety.trigger(Trigger.AUDIT_UNAVAILABLE, "disk full"))
    assert outcome.confirmed and rig.physically_safe()
    assert rig.safety.state is SafetyState.LATCHED


def test_safe_state_preempts_queued_jobs_and_fences_them(rig: Rig) -> None:
    """T-INV8-preempt: a safe-state step jumps 50 queued jobs; the stale ones never run."""
    booted(rig)
    psu = rig.workers["psu1"]
    gate = threading.Event()
    started = threading.Event()

    def block(d: Any) -> None:
        started.set()
        gate.wait(2.0)

    psu.submit(rig.issuer.issue("psu1", TicketKind.NORMAL, "block"), block, timeout=5.0)
    assert started.wait(1.0)
    queued = [
        psu.submit(
            rig.issuer.issue("psu1", TicketKind.NORMAL, "psu.output"),
            lambda d: d.output("ch1", True, timeout=1.0),
            timeout=5.0,
        )
        for _ in range(50)
    ]
    handle = rig.safety.trigger(Trigger.MANUAL_ADMIN, "preempt")
    gate.set()
    outcome = wait(handle)
    assert outcome.confirmed
    for f in queued:
        with pytest.raises(ExecutionError) as err:
            f.result(timeout=2.0)
        assert err.value.code is ExecCode.CANCELLED
    assert not rig.world.psu_truth("psu1", "ch1").output
    outputs = [c for c in rig.world.calls if c.device == "psu1" and c.method == "output"]
    assert all(c.args["enabled"] is False for c in outputs[-1:])


# ---------------------------------------------------------------- confirmation and failures
def test_read_back_that_disagrees_fails_the_step(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    booted(rig)
    from benchwarden.drivers.base import PsuReadback

    psu = rig.built.drivers["psu1"]
    monkeypatch.setattr(psu, "read_back", lambda ch, timeout: PsuReadback(12.0, 2.0, True))
    outcome = wait(rig.safety.trigger(Trigger.MANUAL_ADMIN, "x"))
    step = next(s for s in outcome.steps if s.op == "psu.output")
    assert not step.ok and "output still on" in (step.error or "")
    assert rig.safety.state is SafetyState.SAFE_STATE_FAILED


def test_relay_read_back_mismatch(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    booted(rig)
    relays = rig.built.drivers["relays"]
    monkeypatch.setattr(relays, "get", lambda relay, timeout: "closed")
    outcome = wait(rig.safety.trigger(Trigger.MANUAL_ADMIN, "x"))
    step = next(s for s in outcome.steps if s.op == "relay.set_safe")
    assert not step.ok and "expected open" in (step.error or "")


def test_periodic_and_action_confirmation(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    booted(rig)
    monkeypatch.setattr(rig.built.drivers["can0"], "periodic_count", lambda: 1)
    monkeypatch.setattr(rig.built.drivers["actions"], "running", lambda: 2)
    outcome = wait(rig.safety.trigger(Trigger.MANUAL_ADMIN, "x"))
    errors = {s.op: s.error for s in outcome.steps if not s.ok}
    assert "1 periodic task(s) still running" in (errors["can.periodic_stop_all"] or "")
    assert "2 action(s) still running" in (errors["action.cancel_all"] or "")


def test_drivers_without_read_back_record_commanded_values(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from benchwarden.drivers.base import PsuCapabilities, RelayCapabilities

    monkeypatch.setattr(
        type(rig.built.drivers["psu1"]),
        "capabilities",
        property(lambda self: PsuCapabilities(channels=("ch1",), readback=False)),
    )
    monkeypatch.setattr(
        type(rig.built.drivers["relays"]),
        "capabilities",
        property(lambda self: RelayCapabilities(relays=("K1", "K2", "K3", "K4"))),
    )
    booted(rig)
    entry = rig.state.get().entry("psu1.ch1.output")
    assert (entry.commanded, entry.measured, entry.unknown) == (False, None, False)
    assert rig.state.get().entry("relays.K3").commanded == "closed"


def test_a_device_without_a_worker_fails_its_step(rig: Rig) -> None:
    rig.workers.pop("can0").shutdown()
    outcome = rig.safety.boot()
    step = next(s for s in outcome.steps if s.op == "can.periodic_stop_all")
    assert (step.ok, step.attempts, step.error) == (False, 0, "can0 has no working driver")
    assert rig.safety.state is SafetyState.SAFE_STATE_FAILED


def test_a_stuck_device_fails_fast(tmp_path: Path) -> None:
    """A worker stuck in a hung call fails safe-state jobs at once (ADR-0016)."""
    r = Rig(tmp_path)
    try:
        booted(r)
        r.world.set_fault("psu1", hang=True)
        psu = r.workers["psu1"]
        psu.submit(
            r.issuer.issue("psu1", TicketKind.NORMAL, "measure"),
            lambda d: d.measure("ch1", timeout=1.0),
            timeout=0.05,
        )
        time.sleep(0.15)  # the supervisor marks the worker stuck
        assert psu.stuck
        start = time.monotonic()
        outcome = wait(r.safety.trigger(Trigger.DRIVER_FAULT, "psu1 hung"))
        assert time.monotonic() - start < 1.0
        step = next(s for s in outcome.steps if s.op == "psu.output")
        assert not step.ok and "has not returned" in (step.error or "")
        assert r.safety.state is SafetyState.SAFE_STATE_FAILED
    finally:
        r.world.release_hang()
        r.close()


def test_a_step_result_that_never_arrives(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    import concurrent.futures

    import benchwarden.core.safety as safety

    booted(rig)
    monkeypatch.setattr(safety, "_CONFIRM_GRACE_S", 0.0)
    worker = rig.workers["can0"]
    real_submit = worker.submit

    def never(ticket: Any, fn: Any, *, timeout: float) -> Any:
        real_submit(ticket, fn, timeout=timeout)
        return concurrent.futures.Future()  # a future that is never completed

    monkeypatch.setattr(worker, "submit", never)
    outcome = wait(rig.safety.trigger(Trigger.MANUAL_ADMIN, "x"), timeout=30)
    step = next(s for s in outcome.steps if s.op == "can.periodic_stop_all")
    assert not step.ok and "did not finish within" in (step.error or "")


# ---------------------------------------------------------------- hooks and listeners
def test_cancel_hooks_and_listeners(rig: Rig) -> None:
    calls: list[str] = []
    rig.safety.add_cancel_hook(lambda: calls.append("cancel plan steps"))
    rig.safety.add_cancel_hook(lambda: 1 / 0)  # logged, never stops safe-state
    rig.safety.add_listener(lambda state, trigger, reason: calls.append(f"{state}:{trigger}"))
    rig.safety.add_listener(lambda *a: 1 / 0)
    booted(rig)
    assert calls == ["cancel plan steps", "NORMAL:boot"]


def test_store_failure_while_latching_keeps_the_latch_in_memory(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    booted(rig)

    def broken(row: Any) -> None:
        raise StoreError("disk gone")

    monkeypatch.setattr(rig.store, "set_latch", broken)
    wait(rig.safety.trigger(Trigger.DRIVER_FAULT, "x"))
    assert rig.safety.state is SafetyState.LATCHED
    assert latch_file_path(rig.data_dir).exists()  # the second copy holds it (finding 10)


# ---------------------------------------------------------------- reset (§8.4)
def test_reset_clears_a_latch(rig: Rig) -> None:
    booted(rig)
    wait(rig.safety.trigger(Trigger.MANUAL_AGENT, "e-stop"))
    seen: list[str] = []
    rig.safety.add_listener(lambda state, trigger, reason: seen.append(state.value))
    assert rig.safety.reset("lab-admin") is SafetyState.NORMAL
    assert rig.safety.state is SafetyState.NORMAL
    assert rig.store.get_latch() is None
    [record] = rig.records("admin")
    assert (record["event"], record["principal"]) == ("reset", "lab-admin")
    assert record["details"] == {"from": "LATCHED", "force": False, "trigger": "manual_agent"}
    assert seen == ["NORMAL"]


def test_reset_of_safe_state_failed_needs_force(rig: Rig) -> None:
    rig.world.set_fault("psu1", timeout=True)
    rig.safety.boot()
    rig.world.clear_faults()
    with pytest.raises(SafetyError, match="plain reset is refused") as err:
        rig.safety.reset("lab-admin")
    assert err.value.hint and "--force" in err.value.hint
    assert rig.safety.reset("lab-admin", force=True) is SafetyState.NORMAL


def test_reset_when_not_latched(rig: Rig) -> None:
    booted(rig)
    with pytest.raises(SafetyError, match="not latched"):
        rig.safety.reset("lab-admin")


def test_reset_while_safing(rig: Rig) -> None:
    booted(rig)
    rig.world.set_fault("relays", hang=True)
    handle = rig.safety.trigger(Trigger.MANUAL_AGENT, "x")
    try:
        with pytest.raises(SafetyError, match="Safe-state is running"):
            rig.safety.reset("lab-admin")
    finally:
        rig.world.release_hang()
        wait(handle)


def test_reset_needs_the_audit(rig: Rig) -> None:
    booted(rig)
    wait(rig.safety.trigger(Trigger.MANUAL_AGENT, "e-stop"))
    rig.audit.close()
    with pytest.raises(AuditUnavailable):
        rig.safety.reset("lab-admin")
    assert rig.safety.state is SafetyState.LATCHED
    assert rig.store.get_latch() is not None  # restored


def test_reset_without_a_stored_latch(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    booted(rig)
    wait(rig.safety.trigger(Trigger.MANUAL_AGENT, "e-stop"))
    rig.store.clear_latch()
    rig.audit.close()
    with pytest.raises(AuditUnavailable):
        rig.safety.reset("lab-admin")
    assert rig.store.get_latch() is None


# ---------------------------------------------------------------- NFR-PERF-3
@pytest.mark.slow
def test_sim_safe_state_completes_within_two_seconds(tmp_path: Path) -> None:
    r = Rig(tmp_path, clock=SystemClock(), sleep=time.sleep)
    try:
        r.safety.boot()
        r.energize()
        start = time.monotonic()
        outcome = wait(r.safety.trigger(Trigger.MANUAL_ADMIN, "timing"))
        assert time.monotonic() - start <= 2.0
        assert outcome.confirmed and r.physically_safe()
    finally:
        r.close()


# ---------------------------------------------------------------- review findings (ADR-0017)
def restarted(rig: Rig) -> Rig:
    """A new process on the same data dir: same store and latch file, a fresh controller."""
    from benchwarden.core.safety import SafeStateController

    rig.safety = SafeStateController(
        bench=rig.bench,
        layout=rig.layout,
        workers=rig.workers,
        issuer=rig.issuer,
        state=rig.state,
        store=rig.store,
        audit=rig.audit,
        clock=rig.clock,
        latch_on=lambda: rig.policy.session.latch_on,
        latch_file=latch_file_path(rig.data_dir),
        sleep=rig.slept.append,
    )
    return rig


def test_a_latch_survives_a_restart_through_the_file_alone(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding 10: the store can't keep the latch, the marker file can."""
    booted(rig)

    def broken(*a: Any) -> None:
        raise StoreError("disk gone")

    monkeypatch.setattr(rig.store, "set_latch", broken)
    wait(rig.safety.trigger(Trigger.MANUAL_AGENT, "e-stop"))
    monkeypatch.undo()
    assert rig.store.get_latch() is None
    restarted(rig).safety.boot()
    assert rig.safety.state is SafetyState.LATCHED
    assert rig.safety.gate.trigger == "manual_agent"


def test_a_latch_that_cannot_be_saved_anywhere_fails_safe(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    booted(rig)

    def broken(*a: Any, **kw: Any) -> None:
        raise StoreError("disk gone")

    def no_file(*a: Any) -> None:
        raise OSError("read-only file system")

    monkeypatch.setattr(rig.store, "set_latch", broken)
    monkeypatch.setattr("benchwarden.core.safety._write_durably", no_file)
    outcome = wait(rig.safety.trigger(Trigger.MANUAL_AGENT, "e-stop"))
    assert outcome.confirmed and rig.physically_safe()
    assert rig.safety.state is SafetyState.SAFE_STATE_FAILED
    assert "could not be saved" in (rig.safety.gate.reason or "")
    with pytest.raises(SafetyError):
        rig.safety.reset("lab-admin")  # needs --force after a physical check


def test_an_unreadable_latch_file_latches_at_boot(rig: Rig) -> None:
    latch_file_path(rig.data_dir).write_text("{not json", encoding="utf-8")
    rig.safety.boot()
    assert rig.safety.state is SafetyState.LATCHED
    assert "latch file" in (rig.safety.gate.reason or "")


def test_the_more_severe_stored_latch_wins_at_boot(rig: Rig) -> None:
    """Finding 11: a stored SAFE_STATE_FAILED with latch_on: [boot] stays SAFE_STATE_FAILED."""
    policy = rig.policy.model_copy(
        update={"session": rig.policy.session.model_copy(update={"latch_on": ["boot"]})}
    )
    rig.policy = policy
    rig.store.set_latch(LatchRow("SAFE_STATE_FAILED", "driver_fault", "psu1 hung", T0))
    rig.safety.boot()
    assert rig.safety.state is SafetyState.SAFE_STATE_FAILED
    assert rig.store.get_latch() == LatchRow("SAFE_STATE_FAILED", "driver_fault", "psu1 hung", T0)
    with pytest.raises(SafetyError):
        rig.safety.reset("lab-admin")


def test_the_file_and_the_store_disagree_the_more_severe_wins(rig: Rig) -> None:
    rig.store.set_latch(LatchRow("LATCHED", "manual_agent", "e-stop", T0))
    latch_file_path(rig.data_dir).write_text(
        '{"state": "SAFE_STATE_FAILED", "trigger": "driver_fault", "reason": "hung",'
        ' "at": "2026-10-02T12:00:00+00:00"}',
        encoding="utf-8",
    )
    rig.safety.boot()
    assert rig.safety.state is SafetyState.SAFE_STATE_FAILED


def test_reset_clears_both_copies(rig: Rig) -> None:
    booted(rig)
    wait(rig.safety.trigger(Trigger.MANUAL_AGENT, "e-stop"))
    assert latch_file_path(rig.data_dir).exists()
    rig.safety.reset("lab-admin")
    assert not latch_file_path(rig.data_dir).exists()
    restarted(rig).safety.boot()
    assert rig.safety.state is SafetyState.NORMAL


def test_a_failed_reset_audit_restores_both_copies(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    booted(rig)
    wait(rig.safety.trigger(Trigger.MANUAL_AGENT, "e-stop"))

    def broken(*a: Any, **kw: Any) -> None:
        raise AuditUnavailable("disk full")

    monkeypatch.setattr(rig.audit, "append", broken)
    with pytest.raises(AuditUnavailable):
        rig.safety.reset("lab-admin")
    monkeypatch.undo()
    assert rig.store.get_latch() is not None
    assert latch_file_path(rig.data_dir).exists()


def test_a_latch_file_that_cannot_be_removed_latches_again(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    booted(rig)
    wait(rig.safety.trigger(Trigger.MANUAL_AGENT, "e-stop"))

    def stuck(self: Path, *a: Any, **kw: Any) -> None:
        raise OSError("permission denied")

    monkeypatch.setattr(Path, "unlink", stuck)
    rig.safety.reset("lab-admin")
    monkeypatch.undo()
    restarted(rig).safety.boot()
    assert rig.safety.state is SafetyState.LATCHED  # the safe side


@pytest.mark.slow
def test_a_hung_audit_disk_never_delays_safe_state(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding 8, T-INV8-auditdown: every audit write hangs; the steps still run at once."""
    booted(rig)
    rig.energize()
    release = threading.Event()
    real = rig.audit.append

    def hung(*a: Any, **kw: Any) -> Any:
        release.wait(5)
        return real(*a, **kw)

    monkeypatch.setattr(rig.audit, "append", hung)
    started = time.monotonic()
    handle = rig.safety.trigger(Trigger.AUDIT_UNAVAILABLE, "disk hangs")
    deadline = started + 1.0
    while not handle.done and time.monotonic() < deadline:
        time.sleep(0.01)
    assert handle.done, "safe-state waited for the audit"
    assert rig.physically_safe()
    assert rig.safety.state is SafetyState.LATCHED
    release.set()
    assert rig.safety.flush_audit(5.0)
    monkeypatch.undo()
    assert "completed" in [r["event"] for r in rig.records("safe_state")]


def _writers() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == "safe-state-audit" and t.is_alive()]


def test_close_writes_the_queued_records_then_stops_the_writer(tmp_path: Path) -> None:
    """Shutdown leaves no safe-state audit thread behind (found by the soak, Phase 8)."""
    before = len(_writers())
    rig = Rig(tmp_path)
    try:
        booted(rig)
        rig.energize()
        rig.safety.trigger(Trigger.MANUAL_ADMIN, "close test").wait(5)
        assert len(_writers()) == before + 1
        assert rig.safety.close(5.0)
        assert len(_writers()) == before  # the writer has stopped
        assert "completed" in [r["event"] for r in rig.records("safe_state")]
        assert rig.safety.close(1.0)  # idempotent
    finally:
        rig.close()


def test_records_after_close_are_dropped_with_a_log_not_an_exception(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """INV-8: safe-state never blocks or fails on its audit, even after close."""
    rig = Rig(tmp_path)
    try:
        booted(rig)
        assert rig.safety.close(5.0)
        rig.energize()
        handle = rig.safety.trigger(Trigger.MANUAL_ADMIN, "after close")
        assert handle.wait(5).confirmed and rig.physically_safe()
        assert any("after close" in r.getMessage() for r in caplog.records)
    finally:
        rig.close()

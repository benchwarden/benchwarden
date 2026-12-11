"""Executor races and fail-closed paths found by the Phase 5 safety review (ADR-0017 addendum).

Each test reproduces a reviewer scenario on the simulator and asserts *physical truth*.
"""

from __future__ import annotations

import itertools
import threading
import time
from collections.abc import Callable, Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from benchwarden.config.bench import Action
from benchwarden.core.policy import Principal
from benchwarden.core.policy.context import SafetyState
from benchwarden.drivers.base import PsuCapabilities
from benchwarden.drivers.worker import TicketKind
from benchwarden.errors import AuditUnavailable, ExecCode, ExecutionError, StoreError
from tests.rig import ExecRig
from tests.sim_project import policy_from, sim_bench, sim_policy_data

ADMIN = Principal("lab-admin", "human", "admin")
K4 = {"relay": "K4", "state": "closed"}


@pytest.fixture
def rig(tmp_path: Path) -> Iterator[ExecRig]:
    r = ExecRig(tmp_path)
    r.safety.boot()
    yield r
    r.close()


def wait_state(rig: ExecRig, state: SafetyState, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while rig.safety.state is not state and time.monotonic() < deadline:
        time.sleep(0.005)
    assert rig.safety.state is state


class Blocker:
    """Keeps a device worker busy until released (a slow driver call or monitor read)."""

    def __init__(self, rig: ExecRig, device: str) -> None:
        self.release = threading.Event()
        started = threading.Event()

        def block(d: Any) -> None:
            started.set()
            self.release.wait(3)

        ticket = rig.issuer.issue(device, TicketKind.NORMAL, "block")
        rig.workers[device].submit(ticket, block, timeout=5.0)
        assert started.wait(1)


def in_thread(fn: Callable[[], Any]) -> tuple[threading.Thread, list[Any]]:
    out: list[Any] = []
    t = threading.Thread(target=lambda: out.append(fn()))
    t.start()
    time.sleep(0.2)  # let it reach the worker queue
    return t, out


# ------------------------------------------------------------------ finding 1 (INV-10)
def test_a_command_in_flight_makes_its_keys_unknown_for_others(rig: ExecRig) -> None:
    """psu.output off queued behind a slow psu1 call must not let K4 close while still on."""
    approval = rig.submit("relay.set", "relays", K4).approval_id
    assert approval is not None
    rig.approvals.approve(approval, ADMIN)
    rig.power_up()
    blocker = Blocker(rig, "psu1")
    t, out = in_thread(
        lambda: rig.submit("psu.output", "psu1", {"channel": "ch1", "enabled": False})
    )
    assert rig.state.get().entry("psu1.ch1.output").unknown  # pending
    k4 = rig.submit("relay.set", "relays", K4, approval_id=approval)
    assert not k4.ok
    assert k4.error_code == "UNKNOWN_STATE"
    assert rig.world.relay("relays", "K4") == "open"
    blocker.release.set()
    t.join(5)
    assert out[0].ok
    assert not rig.world.psu_truth("psu1", "ch1").output
    assert rig.state.get().lookup("psu1.ch1.output") == (True, False)  # confirmed again


def test_an_interlock_never_builds_on_a_command_that_has_not_run(rig: ExecRig) -> None:
    """K2 (ignition) needs K1 closed: it is not allowed on top of a K1 close still in flight."""
    blocker = Blocker(rig, "relays")
    t, out = in_thread(
        lambda: rig.submit("relay.set", "relays", {"relay": "K1", "state": "closed"})
    )
    k2 = rig.submit("relay.set", "relays", {"relay": "K2", "state": "closed"})
    assert k2.error_code == "UNKNOWN_STATE"
    rig.world.set_fault("relays", timeout=True)
    blocker.release.set()
    t.join(5)
    assert not out[0].ok  # K1 failed: K2 must never have closed
    assert rig.world.relay("relays", "K2") == "open"
    assert rig.state.get().entry("relays.K1").unknown


def test_two_commands_on_one_key_keep_it_pending_until_both_finish(rig: ExecRig) -> None:
    rig.power_up()
    blocker = Blocker(rig, "psu1")
    off = {"channel": "ch1", "enabled": False}
    t1, out1 = in_thread(lambda: rig.submit("psu.output", "psu1", off))
    t2, out2 = in_thread(lambda: rig.submit("psu.output", "psu1", off))  # de-energizing: allowed
    blocker.release.set()
    t1.join(5)
    t2.join(5)
    assert out1[0].ok and out2[0].ok
    assert rig.state.get().lookup("psu1.ch1.output") == (True, False)
    assert rig.executor._pending == {}


def test_a_result_committed_late_never_overwrites_a_later_command(rig: ExecRig) -> None:
    """Soak finding of 2026-11-10 (ADR-0028): psu.output off, then on, dispatched in that order
    and run in that order by the psu1 worker, but the off command's thread commits last. The
    state must say "on" (the truth), so K4 stays denied and open."""
    approval = rig.submit("relay.set", "relays", K4).approval_id
    assert approval is not None
    rig.approvals.approve(approval, ADMIN)
    rig.power_up()
    on_committed = threading.Event()
    real = rig.executor._succeeded

    def late_commit(cmd: Any, *args: Any) -> Any:
        if cmd.op == "psu.output" and cmd.params["enabled"] is False:
            assert on_committed.wait(5)  # the later command commits first
        result = real(cmd, *args)
        if cmd.op == "psu.output" and cmd.params["enabled"] is True:
            on_committed.set()
        return result

    rig.executor._succeeded = late_commit  # type: ignore[method-assign]
    t_off, out_off = in_thread(
        lambda: rig.submit("psu.output", "psu1", {"channel": "ch1", "enabled": False})
    )
    assert rig.submit("psu.output", "psu1", {"channel": "ch1", "enabled": True}).ok
    t_off.join(5)
    assert out_off[0].ok
    assert rig.world.psu_truth("psu1", "ch1").output is True
    assert rig.state.get().lookup("psu1.ch1.output") == (True, True)
    assert rig.executor._pending == {}
    k4 = rig.submit("relay.set", "relays", K4, approval_id=approval)
    assert not k4.ok and k4.error_code == "INTERLOCK", k4.error_code
    assert rig.world.relay("relays", "K4") == "open"


def test_a_command_superseded_by_safe_state_does_not_overwrite_its_result(rig: ExecRig) -> None:
    """A success that lands after a pass began leaves the state to the pass (it confirms)."""
    rig.power_up()
    gate_entered = threading.Event()
    real = rig.executor._settle

    def slow_settle(cmd: Any, keys: tuple[str, ...], seq: int) -> frozenset[str]:
        if cmd.op == "psu.set":
            gate_entered.set()
            rig.safety.trigger("manual_admin", "pass during settle").wait(5)
        return real(cmd, keys, seq)

    rig.executor._settle = slow_settle  # type: ignore[method-assign]
    assert rig.submit(
        "psu.set", "psu1", {"channel": "ch1", "voltage": 9.0, "current_limit": 1.0}
    ).ok
    assert gate_entered.is_set()
    assert rig.state.get().lookup("psu1.ch1.output") == (True, False)  # the pass's truth


# ------------------------------------------------------------------ finding 7 (INV-10)
def test_a_fenced_command_leaves_its_keys_unknown(rig: ExecRig) -> None:
    """psu.set 9 V cancelled by safe-state must not be remembered as the setpoint."""
    drv = type(rig.built.drivers["psu1"])
    original = drv.capabilities
    rig.power_up(voltage=3.0)
    try:
        drv.capabilities = property(  # type: ignore[assignment,method-assign]
            lambda self: PsuCapabilities(channels=("ch1",), readback=False)
        )
        blocker = Blocker(rig, "psu1")
        set9 = {"channel": "ch1", "voltage": 9.0, "current_limit": 1.0}
        t, out = in_thread(lambda: rig.submit("psu.set", "psu1", set9))
        handle = rig.safety.trigger("manual_admin", "fence it")
        blocker.release.set()
        t.join(5)
        handle.wait(5)
    finally:
        drv.capabilities = original  # type: ignore[method-assign]
    assert out[0].error_code == "CANCELLED"
    assert rig.world.psu_truth("psu1", "ch1").voltage_set == 3.0
    assert rig.state.get().entry("psu1.ch1.voltage").unknown
    assert rig.submit("psu.output", "psu1", {"channel": "ch1", "enabled": True}).ok
    jump = rig.submit("psu.set", "psu1", {"channel": "ch1", "voltage": 14.5, "current_limit": 1.0})
    assert jump.error_code == "UNKNOWN_STATE"  # max_step can't be checked against an unknown
    assert rig.world.psu_truth("psu1", "ch1").voltage_set == 3.0


# ------------------------------------------------------------------ finding 2 (INV-9)
def test_device_checks_run_inside_the_pipeline_whatever_was_predicted(rig: ExecRig) -> None:
    """psu.output arrives during a pass; the pass ends before it is decided: checks still run."""
    rig.world.clear_calls()
    blocker = Blocker(rig, "psu1")
    handle = rig.safety.trigger("manual_admin", "pass in progress")
    rig.executor._gate.acquire()  # another command is being decided
    t, out = in_thread(
        lambda: rig.submit("psu.output", "psu1", {"channel": "ch1", "enabled": True})
    )
    blocker.release.set()
    handle.wait(5)
    assert rig.safety.state is SafetyState.NORMAL
    rig.executor._gate.release()
    t.join(5)
    assert out[0].ok
    methods = [c.method for c in rig.world.calls if c.device == "psu1" and c.actuation]
    assert methods.index("set_protection") < len(methods) - 1 - methods[::-1].index("output")
    assert rig.executor.health("psu1").verified
    events = [r["event"] for r in rig.records("system")]
    assert events.index("device_check_started") < events.index("device_verified")


def test_checks_that_never_complete_deny_the_command(rig: ExecRig) -> None:
    rig.executor._ensure_enabled = lambda device, epoch: None  # type: ignore[method-assign]
    result = rig.submit("psu.output", "psu1", {"channel": "ch1", "enabled": True})
    assert result.error_code == "DEVICE_DISABLED"
    assert "did not complete" in (result.error_message or "")
    assert not rig.world.psu_truth("psu1", "ch1").output


def test_de_energizing_commands_need_no_device_checks(rig: ExecRig) -> None:
    rig.world.clear_calls()
    assert rig.submit("psu.output", "psu1", {"channel": "ch1", "enabled": False}).ok
    assert not rig.executor.health("psu1").verified
    assert "set_protection" not in [c.method for c in rig.world.calls]


# ------------------------------------------------------------------ finding 3 (INV-9, INV-6)
def test_failed_reverification_while_energized_latches(rig: ExecRig) -> None:
    rig.power_up()
    rig.clock.advance(timedelta(minutes=10))
    rig.world.set_fault("psu1", ovp_readback_mismatch=1.0)
    result = rig.submit(
        "psu.set", "psu1", {"channel": "ch1", "voltage": 11.0, "current_limit": 2.0}
    )
    assert not result.ok  # DEVICE_DISABLED, or SAFING_IN_PROGRESS once the pass has begun
    assert "psu1" in rig.executor.disabled_devices()
    wait_state(rig, SafetyState.LATCHED)
    assert rig.safety.gate.trigger == "driver_fault"
    assert not rig.world.psu_truth("psu1", "ch1").output


def test_a_check_failing_on_a_safe_bench_only_disables(rig: ExecRig) -> None:
    rig.world.set_fault("psu1", wrong_identity=True)
    result = rig.submit("psu.output", "psu1", {"channel": "ch1", "enabled": True})
    assert result.error_code == "DEVICE_DISABLED"
    assert rig.safety.state is SafetyState.NORMAL
    off = rig.submit("psu.output", "psu1", {"channel": "ch1", "enabled": False})
    assert off.ok  # de-energizing stays possible on a disabled device


# ------------------------------------------------------------------ finding 15
def test_a_check_cancelled_by_safe_state_leaves_the_device_unverified(rig: ExecRig) -> None:
    real = rig.workers["psu1"].call

    def call(ticket: Any, fn: Any, *, timeout: float) -> Any:
        if ticket.purpose == "protection":
            rig.safety.trigger("manual_admin", "during the check").wait(5)
        return real(ticket, fn, timeout=timeout)

    rig.workers["psu1"].call = call  # type: ignore[method-assign]
    result = rig.submit("psu.output", "psu1", {"channel": "ch1", "enabled": True})
    del rig.workers["psu1"].call
    assert not result.ok
    assert "psu1" not in rig.executor.disabled_devices()
    assert not rig.executor.health("psu1").verified
    assert "device_check_cancelled" in [r["event"] for r in rig.records("system")]
    assert rig.submit("psu.output", "psu1", {"channel": "ch1", "enabled": True}).ok


# ------------------------------------------------------------------ finding 16 (INV-7)
def test_no_reverification_writes_while_latched(rig: ExecRig) -> None:
    rig.power_up()
    rig.safety.trigger("driver_fault", "latch it").wait(5)
    rig.clock.advance(timedelta(minutes=10))
    rig.world.clear_calls()
    assert rig.executor.reverify_due() == []
    assert rig.world.actuations() == []


# ------------------------------------------------------------------ finding 17 (EXE-6)
def test_repeated_unexpected_driver_errors_latch(rig: ExecRig) -> None:
    rig.power_up()

    def broken(d: Any, *a: Any, **kw: Any) -> None:
        raise ExecutionError(ExecCode.INTERNAL_ERROR, "psu1: unexpected driver exception.")

    drv = type(rig.built.drivers["psu1"])
    original = drv.measure
    drv.measure = broken  # type: ignore[method-assign]
    try:
        for _ in range(3):
            assert rig.submit("psu.measure", "psu1", {"channel": "ch1"}).error_code == (
                "INTERNAL_ERROR"
            )
    finally:
        drv.measure = original  # type: ignore[method-assign]
    wait_state(rig, SafetyState.LATCHED)
    assert rig.safety.gate.trigger == "driver_fault"


# ------------------------------------------------------------------ finding 6 (INV-2, AUD-5)
def test_audit_failure_while_consuming_an_approval_latches(
    rig: ExecRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    approval = rig.submit("relay.set", "relays", K4).approval_id
    assert approval is not None
    rig.approvals.approve(approval, ADMIN)
    real = rig.audit.append

    def fail_on_used(kind: Any, **kw: Any) -> Any:
        if kw.get("event") == "used":
            raise AuditUnavailable("disk gone")
        return real(kind, **kw)

    monkeypatch.setattr(rig.audit, "append", fail_on_used)
    result = rig.submit("relay.set", "relays", K4, approval_id=approval)
    monkeypatch.setattr(rig.audit, "append", real)
    assert result.error_code == "AUDIT_UNAVAILABLE"
    assert rig.lock.holder is None  # the lock taken for this command was given back
    assert rig.world.relay("relays", "K4") == "open"
    wait_state(rig, SafetyState.LATCHED)


@pytest.mark.parametrize("where", ["resolve", "consume", "request"])
def test_store_failures_around_approvals_deny(
    rig: ExecRig, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    approval = rig.submit("relay.set", "relays", K4).approval_id
    assert approval is not None
    rig.approvals.approve(approval, ADMIN)

    def broken(*a: Any, **kw: Any) -> Any:
        raise StoreError("database is locked")

    monkeypatch.setattr(rig.approvals, where, broken)
    result = rig.submit(
        "relay.set", "relays", K4, approval_id=None if where == "request" else approval
    )
    assert result.error_code == "APPROVAL_INVALID"
    assert "state database" in (result.error_message or "")
    assert rig.lock.holder is None
    assert rig.world.relay("relays", "K4") == "open"


# ------------------------------------------------------------------ finding 20
def test_an_approval_that_expired_before_use_says_so(rig: ExecRig) -> None:
    approval = rig.submit("relay.set", "relays", K4).approval_id
    assert approval is not None
    rig.approvals.approve(approval, ADMIN)
    resolve = rig.approvals.resolve

    def resolve_then_expire(*a: Any) -> Any:
        resolved = resolve(*a)
        rig.clock.advance(timedelta(hours=2))
        return resolved

    rig.approvals.resolve = resolve_then_expire  # type: ignore[method-assign]
    result = rig.submit("relay.set", "relays", K4, approval_id=approval)
    assert result.error_code == "APPROVAL_INVALID"
    assert "expired" in (result.error_message or "")


# ------------------------------------------------------------------ finding 4 (INV-13)
def test_an_ended_session_cannot_take_the_lock(rig: ExecRig) -> None:
    ctx = rig.ctx()
    assert ctx.session_id is not None
    rig.ended.add(ctx.session_id)
    result = rig.submit("relay.set", "relays", {"relay": "K1", "state": "closed"})
    assert result.error_code == "NOT_ALLOWED"
    assert "session has ended" in (result.error_message or "")
    assert rig.lock.holder is None
    assert rig.world.relay("relays", "K1") == "open"


# ------------------------------------------------------------------ finding 5 (INV-8)
@pytest.mark.slow
def test_e_stop_is_not_queued_behind_a_waiting_action(tmp_path: Path) -> None:
    slow = Action.model_validate(
        {
            "argv": ["{python}", "-c", "import time; time.sleep(15)"],
            "allowed_executables": ["{python}"],
        }
    )
    bench = sim_bench()
    bench = bench.model_copy(update={"actions": {**bench.actions, "slow": slow}})
    data = sim_policy_data()
    data["devices"]["actions"]["action.run"]["actions"]["slow"] = {"allow": True}
    r = ExecRig(tmp_path, bench=bench, policy=policy_from(data))
    try:
        r.safety.boot()
        r.power_up()
        t, out = in_thread(lambda: r.submit("action.run", "actions", {"name": "slow"}, wait_s=12.0))
        time.sleep(0.3)
        started = time.monotonic()
        outcome = r.safety.trigger("manual_agent", "e-stop").wait(5)
        elapsed = time.monotonic() - started
        assert outcome is not None and outcome.confirmed
        assert elapsed <= 2.0, elapsed  # NFR-PERF-3
        assert not r.world.psu_truth("psu1", "ch1").output
        t.join(5)
        assert not t.is_alive()
        assert out[0].data["status"] != "completed"
    finally:
        r.close()


# ---------------------------------------------------------------- Phase 8 audit, finding 1
def _estop_during(rig: ExecRig, op: str, device: str, params: dict[str, Any]) -> tuple[float, Any]:
    """Start a long read on its own thread, e-stop 0.3 s later; (seconds until the PSU output
    is off, the read's result)."""
    rig.safety.boot()
    rig.power_up()
    assert rig.world.psu_truth("psu1", "ch1").output
    out: dict[str, Any] = {}
    reader = threading.Thread(target=lambda: out.setdefault("r", rig.submit(op, device, params)))
    reader.start()
    time.sleep(0.3)
    t0 = time.monotonic()
    handle = rig.safety.trigger("manual_agent", "e-stop during a long read")
    off_after = None
    while time.monotonic() - t0 < 15:
        if not rig.world.psu_truth("psu1", "ch1").output:
            off_after = time.monotonic() - t0
            break
        time.sleep(0.005)
    outcome = handle.wait(15)
    reader.join(15)
    assert outcome is not None and outcome.confirmed, outcome
    assert off_after is not None
    return off_after, out["r"]


@pytest.mark.slow
@pytest.mark.parametrize(
    ("op", "device", "params"),
    [
        ("can.read", "can0", {"duration_ms": 8000, "max_frames": 10}),
        ("serial.read", "dut_console", {"duration_ms": 8000, "max_bytes": 64, "pattern": "NEVER"}),
    ],
)
def test_safe_state_interrupts_a_running_read(
    tmp_path: Path, op: str, device: str, params: dict[str, Any]
) -> None:
    """NFR-PERF-3 / INV-8: a long read on a device of the safe-state sequence does not delay the
    pass. The read ends CANCELLED within one poll interval; the PSU is off well within 2 s."""
    rig = ExecRig(tmp_path)
    try:
        off_after, result = _estop_during(rig, op, device, params)
        assert off_after < 1.0, f"the PSU went off after {off_after:.2f} s"
        assert not result.ok and result.error_code == "CANCELLED"
    finally:
        rig.close()


# ---------------------------------------------------------------- Phase 8 audit, finding 2
def test_no_device_check_writes_after_a_pass_began_since_the_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """INV-7: the gate decided "checks due", then a pass latched the bench before the checks
    ran. The checks must not program the instrument; the command is denied."""
    rig = ExecRig(tmp_path)
    try:
        rig.safety.boot()
        assert rig.submit("relay.set", "relays", {"relay": "K1", "state": "closed"}).ok
        real = rig.executor._ensure_enabled
        fired: list[int] = []

        def ensure(*args: Any, **kwargs: Any) -> Any:
            if not fired:
                fired.append(1)
                rig.safety.trigger("driver_fault", "latch between decision and checks").wait(5)
                rig.world.clear_calls()
            return real(*args, **kwargs)

        monkeypatch.setattr(rig.executor, "_ensure_enabled", ensure)
        result = rig.submit(
            "psu.set", "psu1", {"channel": "ch1", "voltage": 12.0, "current_limit": 2.0}
        )
        assert rig.safety.state is SafetyState.LATCHED
        assert rig.world.actuations() == []  # nothing reached the instrument while latched
        assert not result.ok and result.error_code == "LATCHED"
    finally:
        rig.close()


# ---------------------------------------------------------------- Phase 8 audit, finding 3
def test_a_policy_change_reprograms_native_protection(rig: ExecRig) -> None:
    """INV-9: OVP follows the policy maximum after a reload, before the next energizing
    command (and from the monitor while energized)."""
    from benchwarden.config.canonical import document_hash
    from benchwarden.core.policy import CompiledPolicy

    rig.power_up()
    assert rig.world.psu_truth("psu1", "ch1").ovp == 15.0  # 14.5 V + 0.5 V margin
    data = sim_policy_data()
    data["devices"]["psu1"]["psu.set"]["limits"]["voltage"]["max"] = 5.0
    data["devices"]["psu1"]["psu.set"].pop("max_step", None)
    policy = policy_from(data)
    rig.compiled = CompiledPolicy.compile(policy, rig.bench, document_hash(policy))
    assert rig.executor.reverify_due() == []  # the monitor's call while energized
    assert rig.world.psu_truth("psu1", "ch1").ovp == 5.5
    assert rig.submit("psu.output", "psu1", {"channel": "ch1", "enabled": False}).ok
    assert rig.submit(
        "psu.set", "psu1", {"channel": "ch1", "voltage": 4.0, "current_limit": 1.0}
    ).ok
    assert rig.world.psu_truth("psu1", "ch1").ovp == 5.5


# ---------------------------------------------------------------- Phase 8 audit, INV-4 gap
def test_a_setpoint_the_instrument_changed_is_a_device_fault(
    rig: ExecRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """INV-4: a PSU that clamps or rounds a setpoint (a profile template like `{value:.0f}`, or
    the instrument itself) is caught by the read-back: DEVICE_FAULT, safe-state, latch."""
    from benchwarden.drivers.base import PsuReadback

    driver = rig.built.drivers["psu1"]
    real = driver.read_back

    def rounded(channel: str, *, timeout: float) -> PsuReadback:
        rb = real(channel, timeout=timeout)
        return PsuReadback(float(round(rb.voltage)), rb.current_limit, rb.output)

    monkeypatch.setattr(driver, "read_back", rounded)
    result = rig.submit(
        "psu.set", "psu1", {"channel": "ch1", "voltage": 12.4, "current_limit": 1.0}
    )
    assert not result.ok and result.error_code == "DEVICE_FAULT"
    assert "set to 12.4 V / 1 A but reads back 12 V / 1 A" in (result.error_message or "")
    wait_state(rig, SafetyState.LATCHED)
    monkeypatch.undo()
    assert (
        rig.submit(
            "psu.set", "psu1", {"channel": "ch1", "voltage": 12.4, "current_limit": 1.0}
        ).error_code
        == "LATCHED"
    )


def test_setpoints_within_the_tolerance_pass(rig: ExecRig) -> None:
    result = rig.submit(
        "psu.set", "psu1", {"channel": "ch1", "voltage": 12.3456789, "current_limit": 1.25}
    )
    assert result.ok and result.data["read_back"] == {"voltage": 12.3456789, "current_limit": 1.25}


# ---------------------------------------------------------------- Phase 8 audit, INV-2 note
def test_a_capture_whose_audit_fails_fails_closed(
    rig: ExecRig, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """INV-2: no capture starts without its record; the audit failure latches at once."""
    real = rig.audit.append

    def failing(kind: Any, **fields: Any) -> Any:
        if fields.get("event") == "capture_started":
            raise AuditUnavailable("disk full")
        return real(kind, **fields)

    monkeypatch.setattr(rig.audit, "append", failing)
    with pytest.raises(ExecutionError, match="audit"):
        rig.executor.start_trace(rig.ctx(), "can0", str(tmp_path / "t.asc"), "asc")
    wait_state(rig, SafetyState.LATCHED)
    assert rig.safety.gate.trigger == "audit_unavailable"
    assert not (tmp_path / "t.asc").exists()


# ---------------------------------------------------------------- second Phase 8 audit
@pytest.mark.slow
def test_a_read_decided_during_a_pass_ends_at_once(rig: ExecRig) -> None:
    """INV-8: a long read decided while SAFING (it carries the new epoch) must not hold a bus a
    later safe-state step needs; it ends CANCELLED within one poll."""
    rig.power_up()
    blocker = Blocker(rig, "psu1")  # the pass waits on its PSU step: SAFING lasts
    handle = rig.safety.trigger("manual_agent", "a pass in progress")
    time.sleep(0.1)
    assert rig.safety.state is SafetyState.SAFING
    start = time.monotonic()
    result = rig.submit("can.read", "can0", {"duration_ms": 8000, "max_frames": 10})
    took = time.monotonic() - start
    blocker.release.set()
    handle.wait(10)
    assert took < 1.0, f"the read held can0 for {took:.2f} s during the pass"
    assert not result.ok and result.error_code == "CANCELLED"


def test_an_agent_pattern_cannot_freeze_the_server(rig: ExecRig) -> None:
    """INV-6: a catastrophically backtracking serial.read pattern ends as a protocol error
    (not counted toward a driver fault) while every other thread keeps running."""
    rig.power_up()
    with rig.world.console_changed:
        rig.world.console("dut_console").buffer[:] = b"a" * 60 + b"b"
    ticks: list[float] = []
    stop = threading.Event()

    def ticker() -> None:
        while not stop.is_set():
            ticks.append(time.monotonic())
            time.sleep(0.01)

    t = threading.Thread(target=ticker)
    t.start()
    result = rig.submit(
        "serial.read", "dut_console", {"duration_ms": 500, "max_bytes": 64, "pattern": "(a|aa)+$"}
    )
    stop.set()
    t.join()
    gaps = [b - a for a, b in itertools.pairwise(ticks)]
    assert max(gaps) < 0.3, f"another thread was frozen for {max(gaps):.2f} s"
    assert not result.ok and result.error_code == "DRIVER_PROTOCOL_ERROR"
    assert "simpler pattern" in (result.error_message or "")
    assert rig.safety.state is SafetyState.NORMAL


def test_psu_set_without_read_back_capability(rig: ExecRig) -> None:
    """INV-4: without read-back the setpoint is not queried (the profile says it can't be)."""
    drv = type(rig.built.drivers["psu1"])
    original = drv.capabilities
    try:
        drv.capabilities = property(  # type: ignore[assignment,method-assign]
            lambda self: PsuCapabilities(channels=("ch1",), readback=False)
        )
        rig.world.clear_calls()
        result = rig.submit(
            "psu.set", "psu1", {"channel": "ch1", "voltage": 9.0, "current_limit": 1.0}
        )
    finally:
        drv.capabilities = original  # type: ignore[method-assign]
    assert result.ok and "read_back" not in result.data
    assert "read_back" not in [c.method for c in rig.world.calls if c.device == "psu1"]

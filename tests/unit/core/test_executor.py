"""Executor: every pipeline branch on the sim bench (EXE-1, EXE-6, STA-4, INV-1/2/4/5/7/9/10/13).

Physical truth comes from the simulator; audit order from the audit files on disk.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import can
import pytest

from benchwarden.config.bench import Action
from benchwarden.core.audit import AuditKind, audit_files
from benchwarden.core.commands import Command
from benchwarden.core.policy import Outcome, Principal
from benchwarden.core.policy.context import SafetyState
from benchwarden.drivers.base import driver_error
from benchwarden.drivers.worker import TicketKind
from benchwarden.errors import AuditUnavailable, ExecCode, ReasonCode
from tests.rig import ExecRig
from tests.sim_project import policy_from, sim_bench, sim_policy_data

ADMIN = Principal("lab-admin", "human", "admin")
PSU_SET = {"channel": "ch1", "voltage": 12.0, "current_limit": 2.0}


@pytest.fixture
def rig(tmp_path: Path) -> Iterator[ExecRig]:
    r = ExecRig(tmp_path)
    r.safety.boot()
    r.world.clear_calls()  # tests look at the calls after safe-on-boot
    yield r
    r.close()


def wait_state(rig: ExecRig, state: SafetyState, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while rig.safety.state is not state and time.monotonic() < deadline:
        time.sleep(0.01)
    assert rig.safety.state is state


def disk_records(rig: ExecRig) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for _, path in audit_files(rig.data_dir / "audit"):
        out += [json.loads(x) for x in path.read_bytes().split(b"\n") if x]
    return out


# ---------------------------------------------------------------- allow path
def test_allowed_set_reaches_the_device_with_exact_values(rig: ExecRig) -> None:
    """INV-4: the driver receives exactly the validated requested values."""
    result = rig.submit(
        "psu.set", "psu1", {"channel": "ch1", "voltage": 12.3456789, "current_limit": 1.25}
    )
    assert result.ok and result.outcome is Outcome.ALLOW
    assert result.audit_seq is not None
    truth = rig.world.psu_truth("psu1", "ch1")
    assert (truth.voltage_set, truth.current_limit) == (12.3456789, 1.25)
    assert rig.state.get().lookup("psu1.ch1.voltage") == (True, 12.3456789)
    kinds = [(r["kind"], (r["decision"] or {}).get("outcome")) for r in rig.records()][-2:]
    assert kinds == [("decision", "allow"), ("result", None)]


def test_write_ahead_record_is_on_disk_before_the_physical_call(rig: ExecRig) -> None:
    """T-INV2-order: the fsynced allow record with the same request hash precedes the call."""
    command = Command("psu.output", "psu1", {"channel": "ch1", "enabled": True})
    seen: list[list[dict[str, Any]]] = []
    original = rig.world.before

    def spy(device: str, method: str, args: Any, *, actuation: bool) -> None:
        if device == "psu1" and method == "output":
            seen.append(disk_records(rig))
        original(device, method, args, actuation=actuation)

    rig.world.before = spy  # type: ignore[method-assign]
    rig.submit("psu.set", "psu1", PSU_SET)
    assert rig.executor.submit(command, rig.ctx()).ok
    [on_disk] = seen
    allow = [r for r in on_disk if r["kind"] == "decision" and r["decision"]["outcome"] == "allow"]
    assert allow[-1]["command"]["request_hash"] == command.request_hash()


def test_reads_go_through_the_pipeline(rig: ExecRig) -> None:
    rig.power_up()
    rig.world.tick()
    result = rig.submit("psu.measure", "psu1", {"channel": "ch1"})
    assert result.ok
    assert result.data == {"channel": "ch1", "voltage": 12.0, "current": 0.12}
    assert rig.state.get().lookup("psu1.ch1.current_meas") == (True, 0.12)


def test_first_actuation_takes_the_control_lock(rig: ExecRig) -> None:
    ctx = rig.ctx()
    assert rig.lock.holder is None
    assert rig.submit("relay.set", "relays", {"relay": "K1", "state": "closed"}).ok
    assert rig.lock.holder == f"session:{ctx.session_id}"


def test_reads_need_no_lock(rig: ExecRig) -> None:
    rig.submit("relay.set", "relays", {"relay": "K1", "state": "closed"})
    result = rig.submit("psu.measure", "psu1", {"channel": "ch1"}, who="claude-agent")
    assert result.ok


# ---------------------------------------------------------------- INV-13
def test_another_principal_is_locked_out(rig: ExecRig) -> None:
    rig.submit("relay.set", "relays", {"relay": "K1", "state": "closed"})
    result = rig.submit(
        "relay.set", "relays", {"relay": "K2", "state": "closed"}, who="claude-agent"
    )
    assert not result.ok and result.error_code == "LOCKED_BY_OTHER"
    assert rig.world.relay("relays", "K2") == "open"


def test_lock_lost_between_evaluation_and_acquire(
    rig: ExecRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rig.lock, "acquire", lambda holder: False)
    result = rig.submit("relay.set", "relays", {"relay": "K1", "state": "closed"})
    assert result.error_code == "LOCKED_BY_OTHER"
    assert "Another session took control" in (result.error_message or "")
    assert rig.world.relay("relays", "K1") == "open"


def test_two_principals_racing_for_the_bench(rig: ExecRig) -> None:
    """Concurrency: exactly one principal ever actuates."""
    results: dict[str, list[bool]] = {"stdio-agent": [], "claude-agent": []}
    barrier = threading.Barrier(2)

    def go(who: str) -> None:
        barrier.wait()
        for relay in ("K1", "K2"):
            r = rig.submit("relay.set", "relays", {"relay": relay, "state": "closed"}, who=who)
            results[who].append(r.ok)

    threads = [threading.Thread(target=go, args=(w,)) for w in results]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    winners = [w for w, oks in results.items() if any(oks)]
    assert len(winners) == 1
    assert not any(results[next(w for w in results if w not in winners)])


# ---------------------------------------------------------------- deny and approvals
def test_out_of_range_is_denied_and_the_device_untouched(rig: ExecRig) -> None:
    """INV-4: out of range -> deny; the sim value is unchanged."""
    rig.submit("psu.set", "psu1", PSU_SET)
    before = len(rig.world.calls)
    result = rig.submit("psu.set", "psu1", {**PSU_SET, "voltage": 24.0})
    assert not result.ok and result.outcome is Outcome.DENY
    assert result.error_code == "LIMIT_EXCEEDED"
    assert result.reasons[0].rule_id == "devices.psu1.psu.set.limits.voltage.max"
    assert len(rig.world.calls) == before
    assert rig.world.psu_truth("psu1", "ch1").voltage_set == 12.0
    assert rig.records("decision")[-1]["decision"]["outcome"] == "deny"


def approval_flow(rig: ExecRig) -> tuple[str, Any]:
    params = {"relay": "K4", "state": "closed"}
    result = rig.submit("relay.set", "relays", params)
    assert result.outcome is Outcome.APPROVAL_REQUIRED and result.approval_id
    assert rig.world.relay("relays", "K4") == "open"
    return result.approval_id, params


def test_approval_required_then_approved_then_executed(rig: ExecRig) -> None:
    approval_id, params = approval_flow(rig)
    again = rig.submit("relay.set", "relays", params)
    assert again.approval_id == approval_id  # the pending request is reused
    rig.approvals.approve(approval_id, ADMIN)
    done = rig.submit("relay.set", "relays", params, approval_id=approval_id)
    assert done.ok
    assert rig.world.relay("relays", "K4") == "closed"
    reuse = rig.submit("relay.set", "relays", params, approval_id=approval_id)
    assert not reuse.ok and reuse.error_code == "APPROVAL_INVALID"
    assert "already used" in (reuse.error_message or "")


def test_too_many_pending_approvals_is_an_audited_deny(
    rig: ExecRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-0024: past the per-principal cap, a request needing approval is denied RATE_LIMITED
    (no new approval, no webhook) and the refusal is audited like any deny."""
    import benchwarden.core.approvals as approvals_module

    monkeypatch.setattr(approvals_module, "MAX_PENDING_PER_PRINCIPAL", 1)
    approval_flow(rig)
    second = rig.submit("relay.set", "relays", {"relay": "K4", "state": "open"})
    assert not second.ok and second.outcome is Outcome.DENY and second.approval_id is None
    assert second.error_code == "RATE_LIMITED"
    assert second.reasons[0].rule_id == "runtime.approvals.max_pending"
    assert rig.records("decision")[-1]["decision"]["outcome"] == "deny"


def test_approval_is_bound_to_the_request(rig: ExecRig) -> None:
    approval_id, _ = approval_flow(rig)
    rig.approvals.approve(approval_id, ADMIN)
    other = rig.submit(
        "relay.set", "relays", {"relay": "K4", "state": "open"}, approval_id=approval_id
    )
    assert other.error_code == "APPROVAL_INVALID"
    assert "different request" in (other.error_message or "")
    stolen = rig.submit(
        "relay.set",
        "relays",
        {"relay": "K4", "state": "closed"},
        approval_id=approval_id,
        who="claude-agent",
    )
    assert stolen.error_code == "APPROVAL_INVALID"


def test_approval_is_re_evaluated_at_use(rig: ExecRig) -> None:
    """INV-5: the approval satisfies only the approval step; interlocks still apply."""
    approval_id, params = approval_flow(rig)
    rig.approvals.approve(approval_id, ADMIN)
    rig.power_up()  # the PSU output is on now: K4 closed would short it
    result = rig.submit("relay.set", "relays", params, approval_id=approval_id)
    assert result.error_code == "INTERLOCK"
    assert rig.world.relay("relays", "K4") == "open"


def test_expired_approval(rig: ExecRig) -> None:
    approval_id, params = approval_flow(rig)
    rig.approvals.approve(approval_id, ADMIN)
    rig.clock.advance(timedelta(minutes=16))
    result = rig.submit("relay.set", "relays", params, approval_id=approval_id)
    assert result.error_code == "APPROVAL_INVALID" and "expired" in (result.error_message or "")


def test_approval_consumed_by_someone_else_first(
    rig: ExecRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    approval_id, params = approval_flow(rig)
    rig.approvals.approve(approval_id, ADMIN)
    monkeypatch.setattr(rig.approvals, "consume", lambda aid: False)
    result = rig.submit("relay.set", "relays", params, approval_id=approval_id)
    assert result.error_code == "APPROVAL_INVALID"
    assert rig.lock.holder is None  # the lock taken for this command was given back


# ---------------------------------------------------------------- INV-2 audit failures
def test_audit_failure_denies_and_latches(rig: ExecRig) -> None:
    """T-INV2-auditfail: no physical call, AUDIT_UNAVAILABLE, safe-state, LATCHED."""
    rig.power_up()
    before = len(rig.world.actuations("psu1"))
    rig.audit.close()
    result = rig.submit("psu.set", "psu1", {**PSU_SET, "voltage": 13.0})
    assert not result.ok and result.error_code == "AUDIT_UNAVAILABLE"
    wait_state(rig, SafetyState.LATCHED)
    assert rig.physically_safe()
    sets = [c for c in rig.world.actuations("psu1") if c.method == "set"]
    assert sets[-1].args["voltage"] == 12.0  # 13.0 never reached the device
    assert len([c for c in rig.world.actuations("psu1") if c.method != "output"]) <= before


def test_audit_failure_on_a_deny_record(rig: ExecRig) -> None:
    rig.audit.close()
    result = rig.submit("psu.set", "psu1", {**PSU_SET, "voltage": 30.0})
    assert result.error_code == "AUDIT_UNAVAILABLE"
    wait_state(rig, SafetyState.LATCHED)


def test_audit_failure_on_the_result_record_reports_the_truth(
    rig: ExecRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = rig.audit.append

    def flaky(kind: AuditKind, **kw: Any) -> Any:
        if kind is AuditKind.RESULT:
            raise AuditUnavailable("disk full")
        return original(kind, **kw)

    monkeypatch.setattr(rig.audit, "append", flaky)
    result = rig.submit("relay.set", "relays", {"relay": "K1", "state": "closed"})
    assert result.ok  # it did happen
    wait_state(rig, SafetyState.LATCHED)
    assert rig.world.relay("relays", "K1") == "open"  # and safe-state undid it


def test_audit_failure_while_requesting_an_approval(
    rig: ExecRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*a: Any, **k: Any) -> Any:
        raise AuditUnavailable("disk full")

    monkeypatch.setattr(rig.approvals, "request", broken)
    result = rig.submit("relay.set", "relays", {"relay": "K4", "state": "closed"})
    assert result.error_code == "AUDIT_UNAVAILABLE"


def test_audit_failure_while_resolving_an_approval(
    rig: ExecRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*a: Any, **k: Any) -> Any:
        raise AuditUnavailable("disk full")

    monkeypatch.setattr(rig.approvals, "resolve", broken)
    result = rig.submit(
        "relay.set", "relays", {"relay": "K4", "state": "closed"}, approval_id="apr_00000001"
    )
    assert result.error_code == "AUDIT_UNAVAILABLE"


# ---------------------------------------------------------------- driver errors (STA-4, EXE-6)
def test_driver_error_marks_keys_unknown(rig: ExecRig) -> None:
    rig.submit("psu.set", "psu1", PSU_SET)
    rig.world.set_fault("psu1", timeout=True)
    result = rig.submit("psu.set", "psu1", {**PSU_SET, "voltage": 11.0})
    assert result.outcome is Outcome.ALLOW and not result.ok
    assert result.error_code == "DRIVER_TIMEOUT"
    state = rig.state.get()
    assert state.lookup("psu1.ch1.voltage") == (False, None)
    assert state.lookup("psu1.ch1.current_limit") == (False, None)
    assert rig.executor.health("psu1").needs_reverify
    assert rig.records("result")[-1]["result"]["error_code"] == "DRIVER_TIMEOUT"


def test_unknown_state_blocks_max_step(rig: ExecRig) -> None:
    """INV-10: after the error the setpoint is unknown, so max_step can't be checked."""
    rig.power_up()
    rig.world.set_fault("psu1", timeout=True)
    rig.submit("psu.set", "psu1", {**PSU_SET, "voltage": 11.0})
    rig.world.clear_faults()
    result = rig.submit("psu.set", "psu1", {**PSU_SET, "voltage": 12.5})
    assert result.error_code == "UNKNOWN_STATE"
    off = rig.submit("psu.output", "psu1", {"channel": "ch1", "enabled": False})
    assert off.ok  # de-energizing is never blocked by unknown state


def test_failed_read_marks_measurements_unknown(rig: ExecRig) -> None:
    rig.submit("psu.measure", "psu1", {"channel": "ch1"})
    rig.world.set_fault("psu1", timeout=True)
    rig.submit("psu.measure", "psu1", {"channel": "ch1"})
    assert rig.state.get().lookup("psu1.ch1.voltage_meas") == (False, None)


def test_three_consecutive_timeouts_latch(rig: ExecRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """EXE-6: N consecutive timeouts are an unrecoverable fault.

    Only `measure` times out (as the sim's timeout knob would): the safe-state pass that the third
    timeout starts runs on its own thread at once, so a device-wide fault cleared after the call
    could still hit its `psu.output` step (a race, Phase 8)."""

    def timed_out(channel: str, *, timeout: float) -> object:
        raise driver_error(ExecCode.DRIVER_TIMEOUT, "psu1", "measure timed out (sim fault).")

    monkeypatch.setattr(rig.built.drivers["psu1"], "measure", timed_out)
    for _ in range(2):
        rig.submit("psu.measure", "psu1", {"channel": "ch1"})
        assert rig.safety.state is SafetyState.NORMAL
    rig.submit("psu.measure", "psu1", {"channel": "ch1"})
    wait_state(rig, SafetyState.LATCHED)
    assert rig.safety.gate.trigger == "driver_fault"


def test_a_success_resets_the_timeout_count(rig: ExecRig) -> None:
    for _ in range(2):
        rig.world.set_fault("psu1", timeout=True)
        rig.submit("psu.measure", "psu1", {"channel": "ch1"})
        rig.world.clear_faults()
        assert rig.submit("psu.measure", "psu1", {"channel": "ch1"}).ok
    assert rig.executor.health("psu1").timeouts == 0
    assert rig.safety.state is SafetyState.NORMAL


def test_device_fault_latches_at_once(rig: ExecRig, monkeypatch: pytest.MonkeyPatch) -> None:
    relays = rig.built.drivers["relays"]
    real_get = relays.get
    monkeypatch.setattr(  # K1 reads back wrong; safe-state's own read-backs still work
        relays,
        "get",
        lambda relay, timeout: "open" if relay == "K1" else real_get(relay, timeout=timeout),
    )
    result = rig.submit("relay.set", "relays", {"relay": "K1", "state": "closed"})
    assert result.error_code == "DEVICE_FAULT"
    assert "read back open, expected closed" in (result.error_message or "")
    wait_state(rig, SafetyState.LATCHED)


# ---------------------------------------------------------------- INV-7 latch
def test_latched_bench_denies_actuation_but_allows_reads(rig: ExecRig) -> None:
    rig.safety.trigger("manual_agent", "e-stop").wait(5)
    assert rig.safety.state is SafetyState.LATCHED
    denied = rig.submit("relay.set", "relays", {"relay": "K1", "state": "closed"})
    assert denied.error_code == "LATCHED"
    assert rig.submit("psu.measure", "psu1", {"channel": "ch1"}).ok
    rig.safety.reset("lab-admin")
    assert rig.submit("relay.set", "relays", {"relay": "K1", "state": "closed"}).ok


# ---------------------------------------------------------------- INV-9 enablement
def test_first_actuation_programs_and_verifies_native_protection(rig: ExecRig) -> None:
    rig.submit("psu.set", "psu1", PSU_SET)
    truth = rig.world.psu_truth("psu1", "ch1")
    assert (truth.ovp, truth.ocp) == (15.0, 3.2)  # policy max + margins
    methods = [c.method for c in rig.world.calls if c.device == "psu1"]
    assert methods[:4] == ["identity", "set_protection", "get_protection", "set"]
    verified = [r for r in rig.records("system") if r["event"] == "device_verified"]
    assert verified[0]["details"]["identity"] == "BenchWarden,SimPSU,SIM0001,0.1"
    rig.submit("psu.output", "psu1", {"channel": "ch1", "enabled": True})
    assert [c.method for c in rig.world.calls if c.device == "psu1"].count("identity") == 1


def test_ovp_read_back_mismatch_disables_the_device(rig: ExecRig) -> None:
    """T-INV9-ovp-mismatch."""
    rig.world.set_fault("psu1", ovp_readback_mismatch=1.0)
    result = rig.submit("psu.set", "psu1", PSU_SET)
    assert result.error_code == "DEVICE_DISABLED"
    assert rig.world.psu_truth("psu1", "ch1").voltage_set == 0.0
    assert "OVP read back as 16 V" in rig.executor.disabled_devices()["psu1"]
    disabled = [r for r in rig.records("system") if r["event"] == "device_disabled"]
    assert disabled and disabled[0]["details"]["device"] == "psu1"
    # Reads are not allowed on a disabled device unless allow_reads_when_disabled is set.
    assert rig.submit("psu.measure", "psu1", {"channel": "ch1"}).error_code == "DEVICE_DISABLED"


def test_protection_that_is_switched_off_disables_the_device(rig: ExecRig) -> None:
    """T-INV9-ovp-off: the right OVP level is not enough, the protection must be on (ADR-0039)."""
    rig.world.set_fault("psu1", protection_off=True)
    result = rig.submit("psu.set", "psu1", PSU_SET)
    assert result.error_code == "DEVICE_DISABLED"
    truth = rig.world.psu_truth("psu1", "ch1")
    assert (truth.voltage_set, truth.output) == (0.0, False)
    assert "switched off on the instrument" in rig.executor.disabled_devices()["psu1"]
    assert rig.submit("psu.output", "psu1", {"channel": "ch1", "enabled": True}).error_code == (
        "DEVICE_DISABLED"
    )


def test_wrong_identity_disables_the_device(rig: ExecRig) -> None:
    rig.world.set_fault("psu1", wrong_identity=True)
    assert rig.submit("psu.set", "psu1", PSU_SET).error_code == "DEVICE_DISABLED"
    assert "identity check failed" in rig.executor.disabled_devices()["psu1"]


def test_an_unanswered_identity_query_disables(rig: ExecRig) -> None:
    rig.world.set_fault("psu1", timeout=True)
    assert rig.submit("psu.set", "psu1", PSU_SET).error_code == "DEVICE_DISABLED"
    assert "identity query failed" in rig.executor.disabled_devices()["psu1"]


def test_a_check_that_cannot_run_disables(rig: ExecRig, monkeypatch: pytest.MonkeyPatch) -> None:
    from benchwarden.errors import ExecutionError

    def stuck(*a: Any, **k: Any) -> Any:
        raise ExecutionError(ExecCode.DEVICE_FAULT, "psu1: a previous call has not returned")

    monkeypatch.setattr(rig.workers["psu1"], "call", stuck)
    assert rig.submit("psu.set", "psu1", PSU_SET).error_code == "DEVICE_DISABLED"
    assert "could not run" in rig.executor.disabled_devices()["psu1"]


def test_re_verification_after_a_driver_error(rig: ExecRig) -> None:
    """T-INV9-reverify."""
    rig.submit("psu.set", "psu1", PSU_SET)
    rig.world.set_fault("psu1", timeout=True)
    rig.submit("psu.set", "psu1", PSU_SET)
    rig.world.clear_faults()
    rig.world.clear_calls()
    assert rig.submit("psu.set", "psu1", PSU_SET).ok
    assert [c.method for c in rig.world.calls][:3] == [
        "identity",
        "set_protection",
        "get_protection",
    ]


def test_re_verification_every_interval_while_energized(rig: ExecRig) -> None:
    rig.power_up()
    rig.world.clear_calls()
    rig.clock.advance(timedelta(minutes=10))
    rig.submit("psu.set", "psu1", PSU_SET)
    assert "set_protection" in [c.method for c in rig.world.calls]


def test_no_periodic_re_verification_while_safe(rig: ExecRig) -> None:
    rig.submit("psu.set", "psu1", PSU_SET)
    rig.world.clear_calls()
    rig.clock.advance(timedelta(minutes=10))
    rig.submit("psu.set", "psu1", PSU_SET)
    assert "set_protection" not in [c.method for c in rig.world.calls]


def test_no_device_check_for_commands_that_would_be_denied(rig: ExecRig) -> None:
    rig.submit("psu.set", "psu1", {**PSU_SET, "voltage": 30.0})
    assert not [c for c in rig.world.calls if c.device == "psu1"]


def test_admin_reset_re_enables_checked_devices(rig: ExecRig) -> None:
    rig.world.set_fault("psu1", wrong_identity=True)
    rig.submit("psu.set", "psu1", PSU_SET)
    rig.world.clear_faults()
    rig.executor.reenable()
    assert rig.submit("psu.set", "psu1", PSU_SET).ok


def test_a_device_whose_driver_failed_to_build(tmp_path: Path) -> None:
    r = ExecRig(tmp_path, disabled={"can0": "can0: cannot open CAN bus."})
    try:
        r.safety.boot()
        r.workers.pop("can0").shutdown()
        result = r.submit("can.send", "can0", {"id": 0x200, "data": "01"})
        assert result.error_code == "DEVICE_DISABLED"
        r.executor.reenable()
        assert "can0" in r.executor.disabled_devices()
    finally:
        r.close()


def test_allowed_command_without_a_worker(rig: ExecRig) -> None:
    rig.workers.pop("can0").shutdown()
    result = rig.submit("can.send", "can0", {"id": 0x200, "data": "01"})
    assert result.error_code == "DEVICE_DISABLED" and "no working driver" in (
        result.error_message or ""
    )


# ---------------------------------------------------------------- rate limits, check, misc
def test_rate_tokens_are_spent_only_by_applied_commands(rig: ExecRig) -> None:
    for _ in range(10):  # serial.write: 10 per 10 s
        assert rig.submit("serial.write", "dut_console", {"data": "x"}).ok
    assert rig.submit("serial.write", "dut_console", {"data": "x"}).error_code == "RATE_LIMITED"
    rig.clock.advance(1.0)
    check = rig.executor.check(Command("serial.write", "dut_console", {"data": "x"}), rig.ctx())
    assert check.ok  # one token refilled; checking does not take it
    assert rig.submit("serial.write", "dut_console", {"data": "x"}).ok


def test_check_mode_is_audited_and_touches_nothing(rig: ExecRig) -> None:
    result = rig.executor.check(Command("psu.set", "psu1", PSU_SET), rig.ctx())
    assert result.ok and result.audit_seq is not None
    assert rig.records("check")[-1]["command"]["op"] == "psu.set"
    assert rig.world.calls == []
    denied = rig.executor.check(Command("psu.set", "psu1", {**PSU_SET, "voltage": 40}), rig.ctx())
    assert denied.error_code == "LIMIT_EXCEEDED"


def test_check_with_the_audit_down(rig: ExecRig) -> None:
    rig.audit.close()
    result = rig.executor.check(Command("psu.set", "psu1", PSU_SET), rig.ctx())
    assert result.error_code == "AUDIT_UNAVAILABLE"


def test_unknown_op_and_invalid_params(rig: ExecRig) -> None:
    assert rig.submit("psu.explode", "psu1", {}).error_code == "UNKNOWN_OPERATION"
    bad = rig.submit("psu.set", "psu1", {"channel": "ch1", "voltage": "lots"})
    assert bad.error_code == "INVALID_PARAMS"


@pytest.mark.parametrize("op", ["run.start", "wait"])
def test_ops_handled_elsewhere(rig: ExecRig, op: str) -> None:
    result = rig.submit(op, "bench" if op == "run.start" else None, {})
    assert result.error_code == "NOT_ALLOWED"


def test_shutdown_refuses_new_commands(rig: ExecRig) -> None:
    rig.executor.close()
    result = rig.submit("psu.measure", "psu1", {"channel": "ch1"})
    assert result.error_code == "SAFING_IN_PROGRESS" and "shutting down" in (
        result.error_message or ""
    )


def test_mode_override_observe_blocks_actuation(rig: ExecRig) -> None:
    rig.mode = "observe"
    assert rig.submit("relay.set", "relays", {"relay": "K1", "state": "closed"}).error_code == (
        "MODE_FORBIDS"
    )


# ---------------------------------------------------------------- epoch fence (ADR-0017)
def test_a_command_decided_before_safe_state_never_runs_after_it(rig: ExecRig) -> None:
    rig.power_up()
    psu = rig.workers["psu1"]
    gate = threading.Event()
    started = threading.Event()

    def block(d: Any) -> None:
        started.set()
        gate.wait(2.0)

    psu.submit(rig.issuer.issue("psu1", TicketKind.NORMAL, "block"), block, timeout=5.0)
    assert started.wait(1.0)
    results: list[Any] = []
    t = threading.Thread(
        target=lambda: results.append(
            rig.submit("psu.output", "psu1", {"channel": "ch1", "enabled": True})
        )
    )
    t.start()
    time.sleep(0.05)  # the command is decided and queued behind the blocker
    handle = rig.safety.trigger("manual_admin", "stop")
    gate.set()
    t.join(5)
    assert handle.wait(5) is not None
    [result] = results
    assert result.error_code == "CANCELLED"
    assert rig.physically_safe()
    assert rig.state.get().lookup("psu1.ch1.output") == (True, False)  # safe-state's truth


# ---------------------------------------------------------------- the other ops
def test_can_send_periodic_and_read(rig: ExecRig) -> None:
    sniff = can.Bus(interface="virtual", channel=rig.world.can_channels["can0"])
    try:
        assert rig.submit("can.send", "can0", {"id": 0x7E0, "data": "02 10 01"}).ok
        msg = sniff.recv(1.0)
        assert msg is not None and bytes(msg.data) == b"\x02\x10\x01"
        started = rig.submit(
            "can.periodic_start", "can0", {"id": 0x200, "data": "01", "period_ms": 50}
        )
        assert started.ok and started.data["task_id"] == "can0-p1"
        assert rig.state.get().lookup("can0.periodic_tasks") == (True, 1)
        stopped = rig.submit("can.periodic_stop", "can0", {"task_id": "can0-p1"})
        assert stopped.ok and stopped.data["stopped"] is True
        assert rig.state.get().lookup("can0.periodic_tasks") == (True, 0)
        timed = rig.submit(
            "can.periodic_start",
            "can0",
            {"id": 0x201, "data": "02", "period_ms": 20, "duration": "100ms"},
        )
        assert timed.ok
        rig.submit("can.periodic_stop", "can0", {"task_id": timed.data["task_id"]})

        def burst() -> None:
            time.sleep(0.05)
            for _ in range(3):
                sniff.send(can.Message(arbitration_id=0x100, data=[1, 1]))

        threading.Thread(target=burst).start()
        read = rig.submit(
            "can.read",
            "can0",
            {"duration_ms": 300, "max_frames": 2, "ids": [0x100, {"from": 0x7E8, "to": 0x7EF}]},
        )
        assert read.ok
        assert read.data["count_total"] == 3 and len(read.data["frames"]) == 2
        assert read.data["frames"][0]["data_hex"] == "01 01"
        assert rig.records("result")[-1]["result"]["data_summary"]["frames"] == 2
    finally:
        sniff.shutdown()


def test_serial_write_and_read(rig: ExecRig) -> None:
    assert rig.submit("serial.write", "dut_console", {"data": "help"}).ok
    assert rig.world.console("dut_console").written == [b"help\n"]
    rig.world.console_write("dut_console", "APP RUNNING")
    read = rig.submit("serial.read", "dut_console", {"duration_ms": 200, "pattern": "RUNNING"})
    assert read.ok and read.data["matched"] and "APP RUNNING" in read.data["device_text"]


def action_rig(tmp_path: Path) -> ExecRig:
    actions = {
        "hello": Action.model_validate(
            {"argv": ["{python}", "-c", "print('hello')"], "allowed_executables": ["{python}"]}
        ),
        "boom": Action.model_validate(
            {
                "argv": ["{python}", "-c", "import sys;sys.exit(4)"],
                "allowed_executables": ["{python}"],
            }
        ),
    }
    bench = sim_bench().model_copy(update={"actions": {**sim_bench().actions, **actions}})
    data = sim_policy_data()
    data["devices"]["actions"]["action.run"]["actions"].update(
        {"hello": {"allow": True}, "boom": {"allow": True}}
    )
    r = ExecRig(tmp_path, bench=bench, policy=policy_from(data))
    r.safety.boot()
    return r


@pytest.mark.slow
def test_action_run(tmp_path: Path) -> None:
    r = action_rig(tmp_path)
    try:
        ok = r.submit("action.run", "actions", {"name": "hello"})
        assert (
            ok.ok
            and ok.data["status"] == "completed"
            and ok.data["device_text"].splitlines() == ["hello"]
        )
        assert r.state.get().lookup("actions.running") == (True, 0)
        boom = r.submit("action.run", "actions", {"name": "boom"})
        assert not boom.ok and boom.error_code == "ACTION_FAILED"
        assert boom.data["exit_code"] == 4
        assert r.records("result")[-1]["result"]["error_code"] == "ACTION_FAILED"
    finally:
        r.close()


def test_long_result_text_is_summarized(rig: ExecRig) -> None:
    from benchwarden.core.executor import _summary

    assert _summary({"device_text": "x" * 1000, "n": 1}) == {"device_text": "x" * 256, "n": 1}


def test_unsupported_job(rig: ExecRig) -> None:
    from benchwarden.core.executor import SubmitContext

    job, _ = rig.executor._job(
        Command("relay.set_safe", "relays", {}), SubmitContext(rig.principal()), 0
    )
    from benchwarden.errors import ExecutionError

    with pytest.raises(ExecutionError) as err:
        job(object())
    assert err.value.code is ExecCode.INTERNAL_ERROR
    assert ReasonCode.NOT_ALLOWED.value == "NOT_ALLOWED"


# ---------------------------------------------------------------- remaining branches
def test_result_to_dict(rig: ExecRig) -> None:
    data = rig.submit("psu.set", "psu1", {**PSU_SET, "voltage": 99.0}).to_dict()
    assert data["ok"] is False and data["decision"] == "deny"
    assert data["reasons"][0]["code"] == "LIMIT_EXCEEDED"
    assert set(data) == {
        "ok",
        "decision",
        "reasons",
        "approval_id",
        "audit_seq",
        "data",
        "error_code",
        "error_message",
        "would_need_approval",
    }


def test_actuation_without_a_session_is_refused(rig: ExecRig) -> None:
    result = rig.submit("relay.set", "relays", {"relay": "K1", "state": "closed"}, session="")
    assert result.error_code == "NOT_ALLOWED" and "session or a run" in (result.error_message or "")
    assert rig.lock.holder is None
    assert rig.submit("psu.measure", "psu1", {"channel": "ch1"}, session="").ok  # reads are fine


def test_run_commands_hold_the_lock_as_the_run(rig: ExecRig) -> None:
    from benchwarden.core.policy import RunContext

    run = RunContext("run_00000001", unattended=False, plan_approved=True)
    result = rig.submit("relay.set", "relays", {"relay": "K1", "state": "closed"}, run=run)
    assert result.ok and rig.lock.holder == "run:run_00000001"


def test_audit_failure_on_an_executor_deny(rig: ExecRig, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rig.lock, "acquire", lambda holder: False)
    rig.audit.close()
    result = rig.submit("relay.set", "relays", {"relay": "K1", "state": "closed"})
    assert result.error_code == "AUDIT_UNAVAILABLE"


def test_audit_failure_on_a_failed_result(rig: ExecRig, monkeypatch: pytest.MonkeyPatch) -> None:
    original = rig.audit.append

    def flaky(kind: AuditKind, **kw: Any) -> Any:
        if kind is AuditKind.RESULT:
            raise AuditUnavailable("disk full")
        return original(kind, **kw)

    rig.world.set_fault("dut_console", timeout=True)
    monkeypatch.setattr(rig.audit, "append", flaky)
    result = rig.submit("serial.write", "dut_console", {"data": "x"})
    assert result.error_code == "DRIVER_TIMEOUT"
    wait_state(rig, SafetyState.LATCHED)


def test_failed_reads_without_state_keys(rig: ExecRig) -> None:
    rig.world.set_fault("can0", bus_error=True)
    result = rig.submit("can.read", "can0", {"duration_ms": 50})
    assert result.error_code == "DRIVER_IO_ERROR"


def test_relay_without_read_back(rig: ExecRig, monkeypatch: pytest.MonkeyPatch) -> None:
    from benchwarden.drivers.base import RelayCapabilities

    monkeypatch.setattr(
        type(rig.built.drivers["relays"]),
        "capabilities",
        property(lambda self: RelayCapabilities(relays=("K1", "K2", "K3", "K4"))),
    )
    result = rig.submit("relay.set", "relays", {"relay": "K1", "state": "closed"})
    assert result.ok and result.data == {}
    assert rig.state.get().entry("relays.K1").commanded == "closed"


def test_device_check_without_a_worker(rig: ExecRig) -> None:
    rig.workers.pop("psu1").shutdown()
    result = rig.submit("psu.set", "psu1", PSU_SET)
    assert result.error_code == "DEVICE_DISABLED"
    assert rig.executor.disabled_devices()["psu1"] == "psu1 has no working driver"


def test_device_check_with_a_missing_profile(rig: ExecRig) -> None:
    from benchwarden.config.loader import load_profiles

    rig.executor._profiles = load_profiles(Path("/nonexistent"))
    object.__setattr__(rig.bench.devices["psu1"], "profile", "gone")
    try:
        assert rig.submit("psu.set", "psu1", PSU_SET).error_code == "DEVICE_DISABLED"
        assert rig.executor.disabled_devices()["psu1"] == "profile gone was not found"
    finally:
        object.__setattr__(rig.bench.devices["psu1"], "profile", "sim_psu_30v5a")


def psu_variant(tmp_path: Path, **changes: Any) -> ExecRig:
    bench = sim_bench()
    psu = bench.devices["psu1"].model_copy(update=changes)
    r = ExecRig(
        tmp_path, bench=bench.model_copy(update={"devices": {**bench.devices, "psu1": psu}})
    )
    r.safety.boot()
    r.world.clear_calls()
    return r


def test_protection_without_an_identity_pin(tmp_path: Path) -> None:
    r = psu_variant(tmp_path, expect_identity=None)
    try:
        assert r.submit("psu.set", "psu1", PSU_SET).ok
        assert [c.method for c in r.world.calls][:2] == ["set_protection", "get_protection"]
    finally:
        r.close()


def test_identity_pin_without_native_protection(tmp_path: Path) -> None:
    from benchwarden.config.bench import NativeProtection

    r = psu_variant(tmp_path, native_protection=NativeProtection(mode="unsupported"))
    try:
        assert r.submit("psu.set", "psu1", PSU_SET).ok
        assert [c.method for c in r.world.calls][:2] == ["identity", "set"]
    finally:
        r.close()


def test_no_checks_without_pin_or_protection(tmp_path: Path) -> None:
    from benchwarden.config.bench import NativeProtection

    r = psu_variant(
        tmp_path, expect_identity=None, native_protection=NativeProtection(mode="unsupported")
    )
    try:
        assert r.submit("psu.set", "psu1", PSU_SET).ok
        # no identity or protection checks; `read_back` is the setpoint check of psu.set (INV-4)
        assert [c.method for c in r.world.calls] == ["set", "read_back"]
    finally:
        r.close()


def test_protection_targets_without_a_policy_max(tmp_path: Path) -> None:
    data = sim_policy_data()
    data["devices"]["psu1"]["psu.set"]["limits"] = {"voltage": {"min": 0.0}}
    r = ExecRig(tmp_path, policy=policy_from(data))
    try:
        r.safety.boot()
        r.submit("psu.set", "psu1", PSU_SET)
        truth = r.world.psu_truth("psu1", "ch1")
        assert (truth.ovp, truth.ocp) == (30.5, 5.2)  # the ratings plus the margins
    finally:
        r.close()


def test_three_consecutive_io_errors_latch(rig: ExecRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """EXE-6 (ADR-0022): a lost connection (DRIVER_IO_ERROR) counts like a timeout."""

    def unplugged(channel: str, *, timeout: float) -> object:
        raise driver_error(ExecCode.DRIVER_IO_ERROR, "psu1", "the instrument is not connected.")

    monkeypatch.setattr(rig.built.drivers["psu1"], "measure", unplugged)
    for _ in range(2):
        rig.submit("psu.measure", "psu1", {"channel": "ch1"})
        assert rig.safety.state is SafetyState.NORMAL
    rig.submit("psu.measure", "psu1", {"channel": "ch1"})
    wait_state(rig, SafetyState.LATCHED)
    assert rig.safety.gate.trigger == "driver_fault"


def test_protocol_errors_do_not_count_toward_a_fault(
    rig: ExecRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    def rejected(channel: str, *, timeout: float) -> object:
        raise driver_error(ExecCode.DRIVER_PROTOCOL_ERROR, "psu1", "-113,Undefined header.")

    monkeypatch.setattr(rig.built.drivers["psu1"], "measure", rejected)
    for _ in range(4):
        rig.submit("psu.measure", "psu1", {"channel": "ch1"})
    assert rig.safety.state is SafetyState.NORMAL

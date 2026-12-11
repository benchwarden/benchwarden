"""BenchRuntime end to end on the sim bench: boot, services, triggers, latch, admin (Phase 5).

INV-6 triggers covered here: boot, shutdown, lease expiry (energized / not), manual admin,
manual agent, session end; driver fault, audit and monitor are covered in tests/unit/core.
Run end and run deadline follow with runs in Phase 7.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from benchwarden.clock import SystemClock
from benchwarden.core.audit import audit_files, verify
from benchwarden.core.policy.context import SafetyState
from benchwarden.errors import AuditUnavailable, ReasonCode
from benchwarden.services.admin import AdminService
from benchwarden.services.bench import BenchRuntime, ServiceError, StartupError
from tests.integration.conftest import make_project, start

AGENT = "stdio-agent"
OTHER = "claude-agent"
ADMIN = "lab-admin"


def records(rt: BenchRuntime) -> list[dict[str, Any]]:
    rt.audit.flush()
    out: list[dict[str, Any]] = []
    for _, path in audit_files(rt.data_dir / "audit"):
        out += [json.loads(x) for x in path.read_bytes().split(b"\n") if x]
    return out


def physically_safe(rt: BenchRuntime) -> bool:
    assert rt.world is not None
    truth = rt.world.psu_truth("psu1", "ch1")
    return not truth.output and rt.world.relays["relays"]["K1"] == "open"


def power_up(rt: BenchRuntime, who: str = AGENT) -> None:
    assert rt.relay_set(who, "relays", "K1", "closed").ok
    assert rt.psu_set(who, "psu1", "ch1", 12.0, 2.0).ok
    assert rt.psu_output(who, "psu1", "ch1", True).ok


def wait_for(predicate: Any, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert predicate()


# ---------------------------------------------------------------- boot (EXE-4, INV-6 boot)
def test_safe_on_boot_runs_before_any_command(project: Path, tmp_path: Path) -> None:
    rt = start(project, tmp_path / "d", energized=True)
    try:
        assert rt.boot_outcome.confirmed and physically_safe(rt)
        assert rt.safety.state is SafetyState.NORMAL
        kinds = [(r["kind"], r["event"]) for r in records(rt)][:3]
        assert kinds == [("genesis", None), ("system", "start"), ("safe_state", "triggered")]
    finally:
        rt.shutdown()


def test_services_drive_the_bench(runtime: BenchRuntime) -> None:
    power_up(runtime)
    assert runtime.world is not None
    assert runtime.world.psu_truth("psu1", "ch1").output
    measured = runtime.psu_measure(AGENT, "psu1", "ch1")
    assert measured.ok and measured.data["voltage"] == 12.0
    denied = runtime.psu_set(AGENT, "psu1", "ch1", 24.0, 2.0)
    assert denied.error_code == "LIMIT_EXCEEDED"
    assert runtime.world.psu_truth("psu1", "ch1").voltage_set == 12.0
    check = runtime.policy_check(
        AGENT, "psu.set", "psu1", {"channel": "ch1", "voltage": 13.0, "current_limit": 2.0}
    )
    assert check.ok
    assert runtime.can_send(AGENT, "can0", id=0x200, data="01 02").ok
    assert runtime.can_read(AGENT, "can0", duration_ms=50).ok
    assert runtime.serial_write(AGENT, "dut_console", "help").ok
    assert runtime.serial_read(AGENT, "dut_console", duration_ms=50).ok
    status = runtime.status()
    assert status["safety_state"] == "NORMAL" and status["energized"] is True
    assert status["lock_holder"].startswith("session:ses_")
    assert status["sessions"][0]["principal"] == AGENT
    assert status["state"]["psu1.ch1.output"]["value"] is True
    described = runtime.describe()
    psu = next(d for d in described["devices"] if d["id"] == "psu1")
    assert psu["profile_verified"] is True and psu["native_protection"] == "required"
    assert described["interlocks"][0]["id"] == "no-short-while-powered"


def test_unknown_principal(runtime: BenchRuntime) -> None:
    with pytest.raises(ServiceError, match="not a principal") as err:
        runtime.relay_set("mallory", "relays", "K1", "closed")
    assert err.value.code is ReasonCode.ROLE_FORBIDS


# ---------------------------------------------------------------- leases (SES-4, INV-6 lease)
def test_lease_expiry_while_holding_an_energized_bench(runtime: BenchRuntime) -> None:
    power_up(runtime)
    runtime.clock.advance(timedelta(seconds=120))  # type: ignore[attr-defined]
    runtime.watchdog.check_once()
    wait_for(lambda: runtime.safety.state is SafetyState.LATCHED)
    assert physically_safe(runtime)
    assert runtime.safety.gate.trigger == "lease_expired_energized"
    assert runtime.lock.holder is None
    events = [(r["kind"], r["event"]) for r in records(runtime)]
    assert ("lease", "expired") in events and ("lock", "released") in events
    assert runtime.relay_set(AGENT, "relays", "K1", "closed").error_code == "LATCHED"


def test_lease_expiry_on_a_safe_bench_only_releases(runtime: BenchRuntime) -> None:
    assert runtime.psu_set(AGENT, "psu1", "ch1", 5.0, 1.0).ok  # takes the lock, not energized
    assert runtime.lock.holder is not None
    runtime.clock.advance(timedelta(seconds=120))  # type: ignore[attr-defined]
    runtime.watchdog.check_once()
    assert runtime.lock.holder is None
    assert runtime.safety.state is SafetyState.NORMAL
    assert runtime.relay_set(OTHER, "relays", "K1", "closed").ok  # the bench is free again


def test_heartbeat_renews_the_lease(runtime: BenchRuntime) -> None:
    power_up(runtime)
    for _ in range(3):
        runtime.clock.advance(timedelta(seconds=100))  # type: ignore[attr-defined]
        assert runtime.session_heartbeat(AGENT)["lease_expires_in_s"] == 120.0
        runtime.watchdog.check_once()
    assert runtime.safety.state is SafetyState.NORMAL


# ---------------------------------------------------------------- manual triggers
def test_e_stop_by_an_agent_latches(runtime: BenchRuntime) -> None:
    """INV-6 manual-agent (ADR-0011: any principal; latching by default)."""
    power_up(runtime)
    outcome = runtime.bench_safe_state(OTHER, "smoke from the DUT")
    assert outcome["confirmed"] and outcome["safety_state"] == "LATCHED"
    assert physically_safe(runtime)
    with pytest.raises(ServiceError):
        AdminService(runtime).reset(AGENT)  # agents cannot reset a latch


def test_manual_admin_safe_state_does_not_latch(runtime: BenchRuntime) -> None:
    power_up(runtime)
    outcome = AdminService(runtime).safe_state(ADMIN, "end of the day")
    assert outcome["confirmed"] and outcome["safety_state"] == "NORMAL"
    assert physically_safe(runtime)
    triggered = [r for r in records(runtime) if r["event"] == "triggered"][-1]
    assert triggered["principal"] == ADMIN and triggered["details"]["trigger"] == "manual_admin"


def test_session_release_with_safe_state(runtime: BenchRuntime) -> None:
    """INV-6 session-end and SES-7: non-latching, and the lock is released."""
    power_up(runtime)
    released = runtime.session_release(AGENT, safe_state=True)
    assert released["released_lock"] is True
    assert released["safe_state"]["triggers"] == ["session_end"]
    assert runtime.safety.state is SafetyState.NORMAL and physically_safe(runtime)
    assert runtime.sessions.get(AGENT) is None


def test_session_release_without_safe_state(runtime: BenchRuntime) -> None:
    power_up(runtime)
    result = runtime.session_release(AGENT)
    assert (result["released_lock"], result["safe_state"]) == (True, None)
    assert [w["code"] for w in result["warnings"]] == ["energized_without_holder"]
    assert runtime.world is not None and runtime.world.psu_truth("psu1", "ch1").output


# ---------------------------------------------------------------- shutdown (INV-6, EXE-5 core)
def test_shutdown_runs_safe_state_and_flushes(project: Path, tmp_path: Path) -> None:
    rt = start(project, tmp_path / "d")
    power_up(rt)
    outcome = rt.shutdown()
    assert outcome is not None and outcome.triggers == ("shutdown",) and outcome.confirmed
    assert physically_safe(rt)
    assert rt.shutdown() is None  # idempotent
    report = verify(tmp_path / "d" / "audit")
    assert report.ok
    last = json.loads(audit_files(tmp_path / "d" / "audit")[-1][1].read_bytes().splitlines()[-1])
    assert (last["kind"], last["event"]) == ("system", "stop")


def test_shutdown_refuses_new_commands(project: Path, tmp_path: Path) -> None:
    rt = start(project, tmp_path / "d")
    calls: list[str] = []
    rt.add_abort_hook(calls.append)
    rt.add_abort_hook(lambda reason: 1 / 0)
    rt.executor.close()
    assert rt.psu_measure(AGENT, "psu1", "ch1").error_code == "SAFING_IN_PROGRESS"
    rt.shutdown("SIGTERM")
    assert calls == ["SIGTERM"]


# ---------------------------------------------------------------- INV-7 restart
def test_a_latch_survives_a_restart(project: Path, tmp_path: Path) -> None:
    """T-INV7-restart: latched -> restart -> LATCHED after safe-on-boot; reset clears it."""
    data = tmp_path / "d"
    rt = start(project, data)
    power_up(rt)
    rt.bench_safe_state(AGENT, "e-stop")
    rt.shutdown()
    rt = start(project, data, energized=True)
    try:
        assert rt.boot_outcome.confirmed and physically_safe(rt)  # safe-on-boot still ran
        assert rt.safety.state is SafetyState.LATCHED
        assert rt.relay_set(AGENT, "relays", "K1", "closed").error_code == "LATCHED"
        assert rt.psu_measure(AGENT, "psu1", "ch1").ok  # reads stay available
        AdminService(rt).reset(ADMIN)
        assert rt.relay_set(AGENT, "relays", "K1", "closed").ok
    finally:
        rt.shutdown()
    rt = start(project, data)
    try:
        assert rt.safety.state is SafetyState.NORMAL
    finally:
        rt.shutdown()
    assert verify(data / "audit").ok


# ---------------------------------------------------------------- admin (EXE-9, INV-5)
def test_approval_round_trip_through_the_services(runtime: BenchRuntime) -> None:
    admin = AdminService(runtime)
    first = runtime.relay_set(AGENT, "relays", "K4", "closed")
    assert first.error_code == "APPROVAL_REQUIRED" and first.approval_id
    status = runtime.approval_status(AGENT, first.approval_id)
    assert status["status"] == "pending" and status["kind"] == "command"
    with pytest.raises(ServiceError):
        runtime.approval_status(OTHER, first.approval_id)
    assert runtime.approval_status(ADMIN, first.approval_id)["status"] == "pending"
    with pytest.raises(ServiceError, match="not a human admin"):
        admin.approve(AGENT, first.approval_id)
    [listed] = admin.list_approvals(ADMIN, status="pending")
    assert listed["approval_id"] == first.approval_id
    admin.approve(ADMIN, first.approval_id, "fixture checked")
    done = runtime.relay_set(AGENT, "relays", "K4", "closed", approval_id=first.approval_id)
    assert done.ok


def test_admin_deny(runtime: BenchRuntime) -> None:
    first = runtime.relay_set(AGENT, "relays", "K4", "closed")
    assert first.approval_id is not None
    AdminService(runtime).deny(ADMIN, first.approval_id, "no")
    again = runtime.relay_set(AGENT, "relays", "K4", "closed", approval_id=first.approval_id)
    assert again.error_code == "APPROVAL_INVALID"


def test_mode_change_is_audited_and_persists(project: Path, tmp_path: Path) -> None:
    data = tmp_path / "d"
    rt = start(project, data)
    try:
        result = AdminService(rt).mode_set(ADMIN, "observe")
        assert result == {"mode": "observe", "previous": "assisted"}
        assert rt.relay_set(AGENT, "relays", "K1", "closed").error_code == "MODE_FORBIDS"
        assert rt.psu_measure(AGENT, "psu1", "ch1").ok
        with pytest.raises(ServiceError, match="not a mode"):
            AdminService(rt).mode_set(ADMIN, "turbo")
        change = [r for r in records(rt) if r["kind"] == "mode_change"][-1]
        assert change["principal"] == ADMIN and change["details"] == {
            "from": "assisted",
            "to": "observe",
        }
    finally:
        rt.shutdown()
    rt = start(project, data)
    try:
        assert rt.mode == "observe"  # a restart never widens permissions
        rt._set_mode(None)
        assert rt.mode == "assisted"
    finally:
        rt.shutdown()


def test_force_lock_release(runtime: BenchRuntime) -> None:
    power_up(runtime)
    assert runtime.relay_set(OTHER, "relays", "K2", "closed").error_code == "LOCKED_BY_OTHER"
    released = AdminService(runtime).lock_release(ADMIN)
    assert released["released"] and released["previous_holder"].startswith("session:")
    assert runtime.relay_set(OTHER, "relays", "K2", "closed").ok  # OTHER holds it now
    assert AdminService(runtime).lock_release(ADMIN)["released"] is True
    assert AdminService(runtime).lock_release(ADMIN)["released"] is False


def test_abort_of_an_unknown_run(runtime: BenchRuntime) -> None:
    from benchwarden.services.runs import RunError

    with pytest.raises(RunError, match="no run"):
        AdminService(runtime).abort_run(ADMIN, "run_00000001")


def test_reset_re_enables_a_disabled_device(runtime: BenchRuntime) -> None:
    assert runtime.world is not None
    runtime.world.set_fault("psu1", wrong_identity=True)
    assert runtime.psu_set(AGENT, "psu1", "ch1", 12.0, 2.0).error_code == "DEVICE_DISABLED"
    runtime.world.clear_faults()
    runtime.bench_safe_state(AGENT, "investigate")
    AdminService(runtime).reset(ADMIN)
    assert runtime.psu_set(AGENT, "psu1", "ch1", 12.0, 2.0).ok


# ---------------------------------------------------------------- AUD-3 (P5 part)
def test_the_runtime_produces_every_record_kind(runtime: BenchRuntime) -> None:
    """AUD-3: every record kind of ARCHITECTURE §9 is produced by its component."""
    admin = AdminService(runtime)
    first = runtime.relay_set(AGENT, "relays", "K4", "closed")  # before power-up (interlock)
    assert first.approval_id
    power_up(runtime)
    runtime.policy_check(AGENT, "psu.measure", "psu1", {"channel": "ch1"})
    admin.approve(ADMIN, first.approval_id)
    admin.mode_set(ADMIN, "assisted")
    runtime.bench_safe_state(AGENT, "x")
    admin.reset(ADMIN)
    path = runtime.policy_path
    path.write_text(path.read_text().replace("max: 14.5}", "max: 14.0}"))
    assert admin.policy_reload(ADMIN)["changed"]
    plan = (
        "kind: Plan\nversion: 1\nname: kinds\ncases:\n  - id: c\n    steps:\n"
        "      - relay.set: {device: relays, relay: K2, state: open}\n"
    )
    started = runtime.runs.start(AGENT, plan_yaml=plan, unattended=False)
    if started["status"] == "pending_approval":
        admin.approve(ADMIN, started["approval_id"])
    runtime.runs.run_now(started["run_id"])
    kinds = {r["kind"] for r in records(runtime)}
    assert kinds == {
        "genesis",
        "system",
        "decision",
        "result",
        "check",
        "approval",
        "safe_state",
        "lease",
        "lock",
        "mode_change",
        "policy_change",
        "run",
        "admin",
    }


# ---------------------------------------------------------------- startup and audit failures
def test_invalid_configuration_does_not_start(tmp_path: Path) -> None:
    project = make_project(tmp_path, lambda b, p: (b.replace("kind: Bench", "kind: Bunch"), p))
    with pytest.raises(StartupError, match="configuration is invalid") as err:
        BenchRuntime.start(project / "bench.yaml", project / "policy.yaml", tmp_path / "d")
    assert err.value.hint and "validate" in err.value.hint


def test_unusable_data_dir(project: Path, tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x")
    with pytest.raises(StartupError, match="unusable"):
        BenchRuntime.start(project / "bench.yaml", project / "policy.yaml", blocker / "d")


def test_audit_failure_on_the_session_touch(runtime: BenchRuntime) -> None:
    runtime.audit.close()
    result = runtime.psu_measure(AGENT, "psu1", "ch1")
    assert result.error_code == "AUDIT_UNAVAILABLE"
    wait_for(lambda: runtime.safety.state is SafetyState.LATCHED)
    hb = runtime.session_heartbeat(AGENT)
    assert hb["error_code"] == "AUDIT_UNAVAILABLE"
    assert runtime.policy_check(AGENT, "psu.measure", "psu1", {"channel": "ch1"}).error_code == (
        "AUDIT_UNAVAILABLE"
    )


def test_lock_audit_failure_after_expiry(
    runtime: BenchRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    power_up(runtime)
    original = runtime.audit.append

    def flaky(kind: Any, **kw: Any) -> Any:
        if str(kind) == "lock":
            raise AuditUnavailable("disk full")
        return original(kind, **kw)

    monkeypatch.setattr(runtime.audit, "append", flaky)
    runtime.clock.advance(timedelta(seconds=120))  # type: ignore[attr-defined]
    runtime.watchdog.check_once()
    wait_for(lambda: runtime.safety.state is SafetyState.LATCHED)


def test_a_start_record_failure_is_logged(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import benchwarden.core.audit as audit_mod

    original = audit_mod.AuditWriter.append

    def flaky(self: Any, kind: Any, **kw: Any) -> Any:
        if kw.get("event") in ("start", "stop"):
            raise AuditUnavailable("disk full")
        return original(self, kind, **kw)

    monkeypatch.setattr(audit_mod.AuditWriter, "append", flaky)
    rt = start(project, tmp_path / "d")
    assert rt.safety.state is SafetyState.NORMAL
    rt.shutdown()


# ---------------------------------------------------------------- actions through the services
def action_project(tmp_path: Path) -> Path:
    def edit(bench: str, policy: str) -> tuple[str, str]:
        bench = bench.replace(
            "actions:\n  flash_ecu:",
            'actions:\n  hello:\n    argv: ["{python}", "-c", "print(\'hi\')"]\n'
            '    allowed_executables: ["{python}"]\n  flash_ecu:',
        )
        policy = policy.replace(
            "        flash_ecu: {allow: true, approval: always}",
            "        flash_ecu: {allow: true, approval: always}\n        hello: {allow: true}",
        )
        return bench, policy

    return make_project(tmp_path, edit)


@pytest.mark.slow
def test_action_run_and_status(tmp_path: Path) -> None:
    rt = start(action_project(tmp_path), tmp_path / "d")
    try:
        result = rt.action_run(AGENT, "hello", wait_s=10)
        assert result.ok and result.data["device_text"].splitlines() == ["hi"]  # \r\n on Windows
        status = rt.action_status(AGENT, result.data["action_id"])
        assert status["status"] == "completed" and status["exit_code"] == 0
    finally:
        rt.shutdown()


# ---------------------------------------------------------------- SES-3 / NFR-PERF-3 timing
@pytest.mark.slow
def test_lease_expiry_reaches_safe_state_with_a_blocked_event_loop(tmp_path: Path) -> None:
    """SES-3 + NFR-PERF-3: safe-state starts <= 1 s after the TTL and completes <= 2 s,
    although the asyncio event loop is blocked the whole time."""
    project = make_project(
        tmp_path, lambda b, p: (b, p.replace("lease_ttl: 120s", "lease_ttl: 1s"))
    )
    rt = start(project, tmp_path / "d", clock=SystemClock(), threads=True, sleep=time.sleep)
    try:
        power_up(rt)
        expires = time.monotonic() + 1.0
        seen: dict[str, float] = {}

        def watch() -> None:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and "done" not in seen:
                state = rt.safety.state
                if state is SafetyState.SAFING and "start" not in seen:
                    seen["start"] = time.monotonic()
                if state is SafetyState.LATCHED:
                    seen.setdefault("start", time.monotonic())
                    seen["done"] = time.monotonic()
                time.sleep(0.005)

        watcher = threading.Thread(target=watch)
        watcher.start()

        async def hog() -> None:
            time.sleep(3.0)  # the event loop is blocked: nothing async can run

        asyncio.run(hog())
        watcher.join()
        assert "start" in seen and "done" in seen, seen
        assert seen["start"] - expires <= 1.0
        assert seen["done"] - seen["start"] <= 2.0
        assert physically_safe(rt)
    finally:
        rt.shutdown()


# ---------------------------------------------------------------- review findings (ADR-0017)
def test_an_in_flight_call_of_a_released_session_takes_no_lock(runtime: BenchRuntime) -> None:
    """Finding 4: touch, then a concurrent session_release, then the call is decided."""
    from benchwarden.core.commands import Command
    from benchwarden.core.executor import SubmitContext

    session = runtime.sessions.touch(AGENT)
    runtime.sessions.release(AGENT)
    ctx = SubmitContext(runtime.principal(AGENT), session_id=session.id)
    k1 = Command("relay.set", "relays", {"relay": "K1", "state": "closed"})
    result = runtime.executor.submit(k1, ctx)
    assert result.error_code == "NOT_ALLOWED"
    assert runtime.lock.holder is None
    assert runtime.world is not None and runtime.world.relay("relays", "K1") == "open"
    assert runtime.relay_set(AGENT, "relays", "K1", "closed").ok  # a new session works


def test_a_failing_audit_flush_triggers_safe_state(project: Path, tmp_path: Path) -> None:
    """Finding 13 (AUD-5): the background flusher failing latches the bench."""
    rt = start(project, tmp_path / "d", threads=True)
    try:
        power_up(rt)

        def broken() -> None:
            raise AuditUnavailable("disk gone")

        rt.audit.tick = broken  # type: ignore[method-assign]
        deadline = time.monotonic() + 5
        while rt.safety.state is not SafetyState.LATCHED and time.monotonic() < deadline:
            time.sleep(0.02)
        assert rt.safety.state is SafetyState.LATCHED
        assert rt.safety.gate.trigger == "audit_unavailable"
    finally:
        rt.shutdown()


def test_a_mode_that_cannot_be_saved_is_not_used(
    runtime: BenchRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    from benchwarden.errors import StoreError

    def broken(*a: Any) -> None:
        raise StoreError("database is locked")

    monkeypatch.setattr(runtime.store, "set_runtime", broken)
    with pytest.raises(StoreError):
        AdminService(runtime).mode_set(ADMIN, "autonomous")
    assert runtime.mode == "assisted"


def test_a_force_release_that_cannot_be_audited_releases_nothing(
    runtime: BenchRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    power_up(runtime)
    holder = runtime.lock.holder

    def broken(*a: Any, **kw: Any) -> None:
        raise AuditUnavailable("disk full")

    monkeypatch.setattr(runtime.audit, "append", broken)
    with pytest.raises(AuditUnavailable):
        AdminService(runtime).lock_release(ADMIN)
    monkeypatch.undo()
    assert runtime.lock.holder == holder


def test_releasing_a_powered_bench_is_flagged(runtime: BenchRuntime) -> None:
    """Decision 4 (ADR-0017 addendum): allowed, but the result and the status say so."""
    power_up(runtime)
    result = runtime.session_release(AGENT, safe_state=False)
    assert result["released_lock"]
    assert [w["code"] for w in result["warnings"]] == ["energized_without_holder"]
    assert [w["code"] for w in runtime.status()["warnings"]] == ["energized_without_holder"]
    runtime.psu_output(AGENT, "psu1", "ch1", False)
    runtime.relay_set(AGENT, "relays", "K1", "open")
    runtime.session_release(AGENT)
    assert runtime.status()["warnings"] == []


def test_webhook_events(runtime: BenchRuntime) -> None:
    """APR-6: approval requests, safe-state passes and latches are posted; nothing blocks."""
    from benchwarden.services.notify import Notifier

    sent: list[dict[str, Any]] = []
    events = ["approval_requested", "safe_state", "latched", "safe_state_failed"]
    runtime.notifier = Notifier(
        "http://hook", events, bench="b", send=lambda u, b, t: sent.append(json.loads(b))
    )
    approval = runtime.relay_set(AGENT, "relays", "K4", "closed").approval_id
    runtime.relay_set(AGENT, "relays", "K4", "closed")  # the same pending one: no second event
    runtime.bench_safe_state(AGENT, "e-stop")
    AdminService(runtime).reset(ADMIN)
    assert runtime.notifier.flush(5)
    kinds = [e["event"] for e in sent]
    assert kinds == ["approval_requested", "safe_state", "latched"]
    assert sent[0]["data"]["approval_id"] == approval
    assert sent[2]["data"]["trigger"] == "manual_agent"


def test_a_policy_reload_reprograms_protection_without_the_monitor(runtime: BenchRuntime) -> None:
    """INV-9 (second Phase 8 audit, finding 5): the reload itself re-verifies, so OVP follows a
    lowered maximum even with `monitor.enabled: false` and no further PSU command."""
    power_up(runtime)
    assert runtime.world is not None
    assert runtime.world.psu_truth("psu1", "ch1").ovp == 15.0
    path = runtime.policy_path
    path.write_text(path.read_text().replace("max: 14.5}", "max: 13.0}"))
    assert AdminService(runtime).policy_reload(ADMIN)["changed"]
    assert runtime.world.psu_truth("psu1", "ch1").ovp == 13.5
    assert runtime.safety.state is SafetyState.NORMAL  # 12 V is still within 13.5 V


def test_a_hung_audit_disk_fails_closed_within_the_io_timeout(
    runtime: BenchRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-0024: an fsync that never returns is an audit failure (deny, safe-state, latch), not a
    call that hangs while the lease, the outputs and the lock stay as they are."""
    power_up(runtime)
    runtime.audit._io_timeout = 0.3
    release = threading.Event()
    real_fsync = os.fsync

    def hung_fsync(fd: int) -> None:
        release.wait(10)
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", hung_fsync)
    try:
        start_s = time.monotonic()
        result = runtime.psu_output(AGENT, "psu1", "ch1", True)
        assert time.monotonic() - start_s < 3.0
        assert result.error_code == "AUDIT_UNAVAILABLE"
        # while the disk is still hung: the outputs go off (the steps don't wait for the disk);
        # the latch is persisted after the steps, so the state stays SAFING until the disk
        # answers, and SAFING refuses every actuation (fail closed)
        wait_for(lambda: not runtime.world.psu_truth("psu1", "ch1").output)
        wait_for(lambda: runtime.world.relay("relays", "K1") == "open")
        assert runtime.safety.state in (SafetyState.SAFING, SafetyState.LATCHED)
        assert not runtime.psu_output(AGENT, "psu1", "ch1", True).ok
        assert not runtime.world.psu_truth("psu1", "ch1").output
    finally:
        release.set()
    wait_for(lambda: runtime.safety.state is SafetyState.LATCHED)

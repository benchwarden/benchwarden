"""MeasurementMonitor: violations trigger safe-state + latch (EXE-7, T-INV6-monitor)."""

from __future__ import annotations

import time
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from benchwarden.config.bench import NativeProtection
from benchwarden.config.policy import MonitorConfig
from benchwarden.core.monitor import MeasurementMonitor
from benchwarden.core.policy.context import SafetyState
from benchwarden.errors import AuditUnavailable, ExecCode, ExecutionError
from tests.rig import ExecRig
from tests.sim_project import sim_bench


def make(rig: ExecRig, config: MonitorConfig | None = None) -> MeasurementMonitor:
    cfg = config or rig.policy.monitor
    return MeasurementMonitor(
        bench=rig.bench,
        compiled=lambda: rig.compiled,
        config=lambda: cfg,
        profiles=rig.profiles,
        workers=rig.workers,
        issuer=rig.issuer,
        state=rig.state,
        safety=rig.safety,
        executor=rig.executor,
        clock=rig.clock,
    )


@pytest.fixture
def rig(tmp_path: Path) -> Iterator[ExecRig]:
    r = ExecRig(tmp_path)
    r.safety.boot()
    yield r
    r.close()


def wait_state(rig: ExecRig, state: SafetyState) -> None:
    deadline = time.monotonic() + 5
    while rig.safety.state is not state and time.monotonic() < deadline:
        time.sleep(0.01)
    assert rig.safety.state is state


def front_panel(rig: ExecRig, volts: float) -> None:
    with rig.world.lock:
        rig.world.psu_channel("psu1", "ch1").voltage = volts
        rig.world.check_protection()


def test_nothing_happens_while_the_bench_is_safe(rig: ExecRig) -> None:
    rig.world.clear_calls()
    assert make(rig).check_once() == []
    assert rig.world.calls == []


def test_a_normal_reading_updates_the_measured_state(rig: ExecRig) -> None:
    rig.power_up()
    rig.world.tick()
    assert make(rig).check_once() == []
    assert rig.state.get().lookup("psu1.ch1.voltage_meas") == (True, 12.0)
    assert rig.safety.state is SafetyState.NORMAL


def test_front_panel_change_to_20_v_latches(rig: ExecRig) -> None:
    """EXE-7: the instrument's own OVP (15 V) trips; the monitor sees the trip and latches."""
    rig.power_up()
    front_panel(rig, 20.0)
    violations = make(rig).check_once()
    assert violations == ["psu1.ch1 reports a protection trip"]
    wait_state(rig, SafetyState.LATCHED)
    assert rig.safety.gate.trigger == "monitor_violation"


def test_over_voltage_without_native_protection(tmp_path: Path) -> None:
    bench = sim_bench()
    psu = bench.devices["psu1"].model_copy(
        update={"native_protection": NativeProtection(mode="unsupported")}
    )
    r = ExecRig(
        tmp_path, bench=bench.model_copy(update={"devices": {**bench.devices, "psu1": psu}})
    )
    try:
        r.safety.boot()
        r.power_up()
        with r.world.lock:  # no OVP was programmed: raise the instrument default out of the way
            r.world.psu_channel("psu1", "ch1").ovp = None
        front_panel(r, 20.0)
        violations = make(r).check_once()
        assert violations == ["psu1.ch1 measures 20 V, above 14.8 V"]
        wait_state(r, SafetyState.LATCHED)
    finally:
        r.close()


def test_disabled_monitor_does_nothing(rig: ExecRig) -> None:
    rig.power_up()
    front_panel(rig, 20.0)
    off = MonitorConfig(enabled=False)
    assert make(rig, off).check_once() == []
    assert rig.safety.state is SafetyState.NORMAL


def test_a_psu_that_stops_answering_while_energized_latches(rig: ExecRig) -> None:
    """A failed read asks for re-verification (§8.6); a device that can't be verified while
    energized is disabled and the bench latches (ADR-0017 addendum)."""
    rig.power_up()
    rig.world.set_fault("psu1", timeout=True)
    make(rig).check_once()
    # It can't be switched off either, so the safe state is not confirmed.
    wait_state(rig, SafetyState.SAFE_STATE_FAILED)
    assert "psu1" in rig.executor.disabled_devices()


def test_driverless_devices_are_skipped(rig: ExecRig) -> None:
    rig.power_up()
    rig.workers.pop("psu1").shutdown()
    assert make(rig).check_once() == []


def test_a_disabled_but_energized_device_is_still_watched(rig: ExecRig) -> None:
    """Finding 3: disabling a device does not stop watching it."""
    rig.power_up()
    rig.executor.health("psu1").disabled = "identity check failed (test)"
    front_panel(rig, 20.0)
    assert make(rig).check_once() == ["psu1.ch1 reports a protection trip"]
    wait_state(rig, SafetyState.LATCHED)


def test_failed_reads_make_readings_unknown_and_count_toward_a_fault(
    rig: ExecRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding 12 (EXE-6, STA-4): reads keep failing while the device still verifies."""
    rig.power_up()
    rig.world.tick()
    monitor = make(rig)
    assert monitor.check_once() == []
    drv = type(rig.built.drivers["psu1"])
    real = drv.measure

    def timed_out(self: Any, channel: str, *, timeout: float) -> Any:
        raise ExecutionError(ExecCode.DRIVER_TIMEOUT, "psu1: measure timed out.")

    monkeypatch.setattr(drv, "measure", timed_out)
    monitor.check_once()
    assert rig.state.get().entry("psu1.ch1.voltage_meas").unknown
    assert rig.safety.state is SafetyState.NORMAL  # one failure is not a fault yet
    assert rig.executor.health("psu1").verified  # re-verified after the error, and it passed
    monitor.check_once()
    monitor.check_once()
    wait_state(rig, SafetyState.LATCHED)
    assert rig.safety.gate.trigger == "driver_fault"
    monkeypatch.setattr(drv, "measure", real)


def test_a_good_read_resets_the_failure_count(
    rig: ExecRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig.power_up()
    monitor = make(rig)
    drv = type(rig.built.drivers["psu1"])
    real = drv.measure

    def timed_out(self: Any, channel: str, *, timeout: float) -> Any:
        raise ExecutionError(ExecCode.DRIVER_TIMEOUT, "psu1: measure timed out.")

    monkeypatch.setattr(drv, "measure", timed_out)
    monitor.check_once()
    monitor.check_once()
    assert rig.executor.health("psu1").timeouts == 2
    monkeypatch.setattr(drv, "measure", real)
    monitor.check_once()
    assert rig.executor.health("psu1").timeouts == 0
    assert rig.safety.state is SafetyState.NORMAL


def test_a_device_fault_on_a_read_latches_at_once(
    rig: ExecRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig.power_up()

    def broken(*a: Any, **kw: Any) -> Any:
        raise ExecutionError(ExecCode.DEVICE_FAULT, "psu1: hardware fault.")

    monkeypatch.setattr(rig.workers["psu1"], "call", broken)
    make(rig).check_once()
    wait_state(rig, SafetyState.LATCHED)


def test_periodic_re_verification_while_energized(rig: ExecRig) -> None:
    rig.power_up()
    rig.clock.advance(timedelta(minutes=10))
    rig.world.set_fault("psu1", ovp_readback_mismatch=1.0)
    violations = make(rig).check_once()
    assert violations == ["psu1: protection re-verification failed"]
    wait_state(rig, SafetyState.LATCHED)
    assert "psu1" in rig.executor.disabled_devices()


def test_protection_switched_off_while_energized_latches(rig: ExecRig) -> None:
    """T-INV9-ovp-off while energized: the periodic check goes to safe state."""
    rig.power_up()
    rig.clock.advance(timedelta(minutes=10))
    rig.world.set_fault("psu1", protection_off=True)
    assert make(rig).check_once() == ["psu1: protection re-verification failed"]
    wait_state(rig, SafetyState.LATCHED)
    assert rig.world.psu_truth("psu1", "ch1").output is False


def test_re_verification_audit_failure(rig: ExecRig, monkeypatch: pytest.MonkeyPatch) -> None:
    rig.power_up()

    def broken() -> Any:
        raise AuditUnavailable("disk full")

    monkeypatch.setattr(rig.executor, "reverify_due", broken)
    make(rig).check_once()
    wait_state(rig, SafetyState.LATCHED)
    assert rig.safety.gate.trigger == "audit_unavailable"


def test_policy_without_a_voltage_max_uses_the_rating(tmp_path: Path) -> None:
    from tests.sim_project import policy_from, sim_policy_data

    data = sim_policy_data()
    data["devices"]["psu1"]["psu.set"]["limits"] = {"current_limit": {"max": 3.0}}
    r = ExecRig(tmp_path, policy=policy_from(data))
    try:
        r.safety.boot()
        assert make(r)._voltage_limit("psu1", r.bench.devices["psu1"]) == 30.0  # type: ignore[arg-type]
    finally:
        r.close()


@pytest.mark.slow
def test_monitor_thread(rig: ExecRig) -> None:
    rig.power_up()
    monitor = make(rig, MonitorConfig(interval="100ms"))  # type: ignore[arg-type]
    monitor.start()
    monitor.start()  # idempotent
    try:
        front_panel(rig, 20.0)
        wait_state(rig, SafetyState.LATCHED)
    finally:
        monitor.stop()
        monitor.stop()

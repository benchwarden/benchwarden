"""dmm.measure through the executor (ADR-0025): the choke point, the audit, read-only physics,
behaviour while latched or safing, failures, and the sim board's physical truth."""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from benchwarden.config.bench import Bench
from benchwarden.config.loader import load_file
from benchwarden.config.policy import Policy
from benchwarden.core.audit import audit_files
from benchwarden.core.commands import Command
from benchwarden.core.policy import Outcome, SafetyState
from benchwarden.drivers.base import DmmReading
from benchwarden.errors import ExecCode
from tests.rig import ExecRig

ROOT = Path(__file__).resolve().parents[3]
SNB = ROOT / "examples" / "sensor-node-bench"
TP3 = {"point": "TP_3V3", "quantity": "dc_voltage"}


@pytest.fixture
def rig(tmp_path: Path) -> Iterator[ExecRig]:
    r = ExecRig(
        tmp_path,
        bench=load_file(SNB / "bench.yaml", Bench).model,
        policy=load_file(SNB / "policy.yaml", Policy).model,
    )
    r.safety.boot()
    r.world.clear_calls()
    yield r
    r.close()


def power_up(rig: ExecRig, voltage: float = 12.0) -> None:
    params = {"channel": "ch1", "voltage": voltage, "current_limit": 0.25}
    assert rig.submit("psu.set", "psu1", params).ok
    assert rig.submit("psu.output", "psu1", {"channel": "ch1", "enabled": True}).ok
    rig.world.tick()


def disk_records(rig: ExecRig) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for _, path in audit_files(rig.data_dir / "audit"):
        out += [json.loads(x) for x in path.read_bytes().split(b"\n") if x]
    return out


def wait_state(rig: ExecRig, state: SafetyState, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while rig.safety.state is not state and time.monotonic() < deadline:
        time.sleep(0.01)
    assert rig.safety.state is state


def test_measure_returns_point_quantity_value_unit(rig: ExecRig) -> None:
    power_up(rig)
    result = rig.submit("dmm.measure", "dmm1", TP3)
    assert result.ok and result.outcome is Outcome.ALLOW
    assert set(result.data) == {"point", "quantity", "value", "unit"}
    assert (result.data["point"], result.data["quantity"], result.data["unit"]) == (
        "TP_3V3",
        "dc_voltage",
        "V",
    )
    truth = rig.world.sensor_node("snb").test_point_voltage("TP_3V3")
    assert result.data["value"] == round(truth, 4)  # same clock millisecond: same noise
    assert abs(result.data["value"] - 3.17) <= 0.005


def test_measure_is_audited_like_a_read(rig: ExecRig) -> None:
    result = rig.submit("dmm.measure", "dmm1", TP3)
    assert result.ok and result.audit_seq is not None
    records = rig.records()
    decision = [r for r in records if r["kind"] == "decision"][-1]
    assert decision["command"]["op"] == "dmm.measure"
    assert decision["command"]["device"] == "dmm1"
    assert decision["command"]["params"] == TP3
    assert decision["decision"]["outcome"] == "allow"
    res = [r for r in records if r["kind"] == "result"][-1]
    assert res["result"]["ok"] is True
    assert res["result"]["data_summary"] == {
        "point": "TP_3V3",
        "quantity": "dc_voltage",
        "value": 0.0,
        "unit": "V",
    }


def test_decision_record_precedes_the_physical_read(rig: ExecRig) -> None:
    """INV-1/INV-2: the meter is reached only after an allow decision was written."""
    seen: list[list[dict[str, Any]]] = []
    original = rig.world.before

    def spy(device: str, method: str, args: Any, *, actuation: bool) -> None:
        if device == "dmm1":
            rig.audit.flush()
            seen.append(disk_records(rig))
        original(device, method, args, actuation=actuation)

    rig.world.before = spy  # type: ignore[method-assign]
    command = Command("dmm.measure", "dmm1", TP3)
    assert rig.executor.submit(command, rig.ctx()).ok
    [on_disk] = seen
    allow = [r for r in on_disk if r["kind"] == "decision" and r["decision"]["outcome"] == "allow"]
    assert allow[-1]["command"]["request_hash"] == command.request_hash()


def test_a_read_never_actuates_and_needs_no_lock(rig: ExecRig) -> None:
    power_up(rig)
    before = rig.world.actuations()
    holder = rig.lock.holder
    for point in ("TP_VIN", "TP_5V0", "TP_3V3"):
        result = rig.submit(
            "dmm.measure", "dmm1", {"point": point, "quantity": "dc_voltage"}, who="claude-agent"
        )
        assert result.ok
    assert rig.world.actuations() == before
    assert rig.lock.holder == holder  # another principal read while the lock is held
    calls = [c for c in rig.world.calls if c.device == "dmm1"]
    assert [c.method for c in calls] == ["measure"] * 3
    assert not any(c.actuation for c in calls)


def test_denied_point_never_reaches_the_meter(rig: ExecRig) -> None:
    result = rig.submit("dmm.measure", "dmm1", {"point": "TP_CLK", "quantity": "dc_voltage"})
    assert not result.ok and result.outcome is Outcome.DENY
    assert result.error_code == "UNKNOWN_DEVICE"
    assert [c for c in rig.world.calls if c.device == "dmm1"] == []
    decision = [r for r in rig.records() if r["kind"] == "decision"][-1]
    assert decision["decision"]["outcome"] == "deny"


def test_no_state_keys_are_kept(rig: ExecRig) -> None:
    before = rig.state.get().snapshot()
    power_up(rig)
    after_power = rig.state.get().snapshot()
    assert rig.submit("dmm.measure", "dmm1", TP3).ok
    assert rig.state.get().snapshot() == after_power
    assert not any(k.startswith("dmm1") for k in before)


def test_reads_allowed_while_latched(rig: ExecRig) -> None:
    rig.safety.trigger("manual_agent", "e-stop").wait(5)
    assert rig.safety.state is SafetyState.LATCHED
    result = rig.submit("dmm.measure", "dmm1", {"point": "TP_VIN", "quantity": "dc_voltage"})
    assert result.ok and result.data["value"] == 0.0  # the safe state turned the PSU off


def test_read_during_safing_is_allowed_by_policy_but_fenced(rig: ExecRig) -> None:
    """A read submitted while SAFING passes the gates (reads do, POLICY_SPEC §7.1) and runs on
    the meter's own worker, so it never waits for the pass."""
    power_up(rig)
    rig.world.set_fault("psu1", hang=True)  # the pass hangs on psu.output
    handle = rig.safety.trigger("manual_admin", "stop")
    wait_state(rig, SafetyState.SAFING)
    try:
        result = rig.submit("dmm.measure", "dmm1", TP3)
        assert result.outcome is Outcome.ALLOW
    finally:
        rig.world.release_hang()
        handle.wait(5)


def test_driver_error_is_reported_and_counts_toward_a_fault(rig: ExecRig) -> None:
    rig.world.set_fault("dmm1", timeout=True)
    result = rig.submit("dmm.measure", "dmm1", TP3)
    assert not result.ok and result.outcome is Outcome.ALLOW
    assert result.error_code == ExecCode.DRIVER_TIMEOUT.value
    assert rig.executor.health("dmm1").timeouts == 1
    rig.world.clear_faults()
    assert rig.submit("dmm.measure", "dmm1", TP3).ok
    assert rig.executor.health("dmm1").timeouts == 0


def test_three_failed_reads_latch(rig: ExecRig) -> None:
    rig.world.set_fault("dmm1", timeout=True)
    for _ in range(3):
        rig.submit("dmm.measure", "dmm1", TP3)
    wait_state(rig, SafetyState.LATCHED)
    assert rig.safety.gate.trigger == "driver_fault"


def test_non_finite_reading_is_a_protocol_error(
    rig: ExecRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(point: str, quantity: str, *, timeout: float) -> DmmReading:
        return DmmReading(float("nan"), "V")

    monkeypatch.setattr(rig.built.drivers["dmm1"], "measure", broken)
    result = rig.submit("dmm.measure", "dmm1", TP3)
    assert result.error_code == ExecCode.DRIVER_PROTOCOL_ERROR.value
    assert "not a finite number" in (result.error_message or "")


def test_wrong_unit_from_a_driver_is_a_protocol_error(
    rig: ExecRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    def millivolts(point: str, quantity: str, *, timeout: float) -> DmmReading:
        return DmmReading(3170.0, "mV")

    monkeypatch.setattr(rig.built.drivers["dmm1"], "measure", millivolts)
    result = rig.submit("dmm.measure", "dmm1", TP3)
    assert result.error_code == ExecCode.DRIVER_PROTOCOL_ERROR.value


@pytest.mark.parametrize("value", ["3.17", True, None])
def test_a_reading_that_is_not_a_number_is_a_protocol_error(
    rig: ExecRig, monkeypatch: pytest.MonkeyPatch, value: Any
) -> None:
    def odd(point: str, quantity: str, *, timeout: float) -> DmmReading:
        return DmmReading(value, "V")

    monkeypatch.setattr(rig.built.drivers["dmm1"], "measure", odd)
    result = rig.submit("dmm.measure", "dmm1", TP3)
    assert result.error_code == ExecCode.DRIVER_PROTOCOL_ERROR.value
    assert "not a number" in (result.error_message or "")

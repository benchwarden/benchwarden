"""sim.psu and sim.relay: setpoints, read-back, load, OVP/OCP, identity, fault knobs (DRV-3/4)."""

from __future__ import annotations

import threading

import pytest

from benchwarden.drivers.base import PowerSupply, RelayBoard
from benchwarden.drivers.sim.psu import IDENTITY, WRONG_IDENTITY
from benchwarden.errors import ExecCode, ExecutionError

from .conftest import TO, Sim


def test_sim_drivers_conform_to_the_protocols(sim: Sim) -> None:
    assert isinstance(sim.psu, PowerSupply)
    assert isinstance(sim.relays, RelayBoard)
    caps = sim.psu.capabilities
    assert (caps.channels, caps.ovp, caps.ocp, caps.trip_query) == (("ch1",), True, True, True)
    assert sim.relays.capabilities.relays == ("K1", "K2", "K3", "K4")
    assert sim.psu.device_id == "psu1" and sim.relays.device_id == "relays"


def test_identity(sim: Sim) -> None:
    assert sim.psu.identity(timeout=TO) == IDENTITY == "BenchWarden,SimPSU,SIM0001,0.1"
    sim.world.set_fault("psu1", wrong_identity=True)
    assert sim.psu.identity(timeout=TO) == WRONG_IDENTITY


def test_power_up_state(sim: Sim) -> None:
    truth = sim.world.psu_truth("psu1", "ch1")
    assert (truth.output, truth.voltage_set, truth.current_limit) == (False, 0.0, 0.0)
    assert truth.ovp == 33.0 and truth.ocp == 5.5  # instrument defaults: 110 % of the rating
    assert all(sim.world.relay("relays", r) == "open" for r in ("K1", "K2", "K3", "K4"))


def test_setpoints_and_read_back(sim: Sim) -> None:
    sim.psu.set("ch1", 12.0, 2.0, timeout=TO)
    rb = sim.psu.read_back("ch1", timeout=TO)
    assert (rb.voltage, rb.current_limit, rb.output) == (12.0, 2.0, False)
    assert sim.psu.measure("ch1", timeout=TO).voltage == 0.0  # output off
    sim.psu.output("ch1", True, timeout=TO)
    m = sim.psu.measure("ch1", timeout=TO)
    assert (m.voltage, m.current) == (12.0, 0.0)  # relay K1 open: no load


def test_setpoints_beyond_the_rating_are_refused(sim: Sim) -> None:
    with pytest.raises(ExecutionError) as err:
        sim.psu.set("ch1", 31.0, 1.0, timeout=TO)
    assert err.value.code is ExecCode.DRIVER_PROTOCOL_ERROR
    assert "-222,Data out of range" in err.value.message
    with pytest.raises(ExecutionError):
        sim.psu.set("ch1", 12.0, 5.5, timeout=TO)
    with pytest.raises(ExecutionError):
        sim.psu.set("ch1", -1.0, 1.0, timeout=TO)
    assert sim.world.psu_truth("psu1", "ch1").voltage_set == 0.0


def test_unknown_channel(sim: Sim) -> None:
    with pytest.raises(ExecutionError, match="no channel 'ch9'"):
        sim.psu.read_back("ch9", timeout=TO)


def test_ovp_trip_turns_the_output_off(sim: Sim) -> None:
    sim.psu.set_protection("ch1", ovp=15.0, ocp=None, timeout=TO)
    sim.psu.set("ch1", 14.0, 1.0, timeout=TO)
    sim.psu.output("ch1", True, timeout=TO)
    assert not sim.psu.protection_tripped("ch1", timeout=TO)
    sim.psu.set("ch1", 15.5, 1.0, timeout=TO)
    truth = sim.world.psu_truth("psu1", "ch1")
    assert (truth.output, truth.tripped, truth.trip_reason) == (False, True, "ovp")
    assert sim.psu.protection_tripped("ch1", timeout=TO)
    # Re-enabling clears the trip, but the condition still holds: it trips again at once.
    sim.psu.output("ch1", True, timeout=TO)
    assert sim.world.psu_truth("psu1", "ch1").tripped
    sim.psu.set("ch1", 12.0, 1.0, timeout=TO)
    sim.psu.output("ch1", True, timeout=TO)
    assert sim.world.psu_truth("psu1", "ch1").output
    assert not sim.psu.protection_tripped("ch1", timeout=TO)


def test_protection_programming_and_read_back(sim: Sim) -> None:
    sim.psu.set_protection("ch1", ovp=15.0, ocp=2.2, timeout=TO)
    p = sim.psu.get_protection("ch1", timeout=TO)
    assert (p.ovp, p.ocp) == (15.0, 2.2)
    sim.psu.set_protection("ch1", ovp=None, ocp=1.0, timeout=TO)  # None leaves OVP alone
    assert sim.psu.get_protection("ch1", timeout=TO).ovp == 15.0
    with pytest.raises(ExecutionError, match="Data out of range"):
        sim.psu.set_protection("ch1", ovp=40.0, ocp=None, timeout=TO)
    with pytest.raises(ExecutionError, match="Data out of range"):
        sim.psu.set_protection("ch1", ovp=None, ocp=7.0, timeout=TO)


def test_ovp_read_back_mismatch_knob(sim: Sim) -> None:
    sim.psu.set_protection("ch1", ovp=15.0, ocp=None, timeout=TO)
    sim.world.set_fault("psu1", ovp_readback_mismatch=0.7)
    assert sim.psu.get_protection("ch1", timeout=TO).ovp == 15.7
    assert sim.world.psu_truth("psu1", "ch1").ovp == 15.0  # the instrument itself is fine


def test_protection_off_knob(sim: Sim) -> None:
    """The level is stored and read back, but nothing trips: the hazard of ADR-0039."""
    sim.psu.set_protection("ch1", ovp=15.0, ocp=None, timeout=TO)
    p = sim.psu.get_protection("ch1", timeout=TO)
    assert (p.ovp_enabled, p.ocp_enabled) == (True, True)
    sim.world.set_fault("psu1", protection_off=True)
    p = sim.psu.get_protection("ch1", timeout=TO)
    assert (p.ovp, p.ovp_enabled, p.ocp_enabled) == (15.0, False, False)
    sim.psu.set("ch1", 20.0, 1.0, timeout=TO)
    sim.psu.output("ch1", True, timeout=TO)
    assert sim.world.psu_truth("psu1", "ch1").output is True
    sim.world.clear_faults()
    sim.world.check_protection()
    assert sim.world.psu_truth("psu1", "ch1").trip_reason == "ovp"


def test_ocp_unsupported_on_a_profile_without_ocp(sim: Sim) -> None:
    sim.world.psus["psu1"].has_ocp = False
    from benchwarden.drivers.sim.psu import SimPsu

    psu = SimPsu("psu1", sim.world)
    assert not psu.capabilities.ocp
    with pytest.raises(ExecutionError, match="OCP is not supported"):
        psu.set_protection("ch1", ovp=None, ocp=1.0, timeout=TO)


def test_relay_set_and_read_back(sim: Sim) -> None:
    sim.relays.set("K1", "closed", timeout=TO)
    assert sim.relays.get("K1", timeout=TO) == "closed"
    assert sim.world.relay("relays", "K1") == "closed"
    sim.relays.set("K1", "open", timeout=TO)
    assert sim.relays.get("K1", timeout=TO) == "open"
    with pytest.raises(ExecutionError, match="no relay 'K9'"):
        sim.relays.set("K9", "closed", timeout=TO)
    with pytest.raises(ExecutionError, match="bad state"):
        sim.relays.set("K1", "half", timeout=TO)  # type: ignore[arg-type]
    with pytest.raises(ExecutionError, match="identity is not supported"):
        sim.relays.identity(timeout=TO)


def test_call_log_records_every_physical_call(sim: Sim) -> None:
    sim.relays.set("K1", "closed", timeout=TO)
    sim.psu.measure("ch1", timeout=TO)
    sim.psu.set("ch1", 12.0, 1.0, timeout=TO)
    calls = sim.world.calls
    assert [(c.device, c.method, c.actuation) for c in calls] == [
        ("relays", "set", True),
        ("psu1", "measure", False),
        ("psu1", "set", True),
    ]
    assert calls[2].args == {"channel": "ch1", "voltage": 12.0, "current_limit": 1.0}
    assert calls[0].t_mono == 100.0
    assert [c.method for c in sim.world.actuations("psu1")] == ["set"]
    sim.world.clear_calls()
    assert sim.world.calls == []


def test_timeout_knob(sim: Sim) -> None:
    sim.world.set_fault("psu1", timeout=True)
    with pytest.raises(ExecutionError) as err:
        sim.psu.output("ch1", True, timeout=TO)
    assert err.value.code is ExecCode.DRIVER_TIMEOUT
    assert not sim.world.psu_truth("psu1", "ch1").output  # nothing happened
    sim.world.clear_faults("psu1")
    sim.psu.output("ch1", True, timeout=TO)


def test_hang_knob_blocks_until_released(sim: Sim) -> None:
    sim.world.set_fault("relays", hang=True)
    done = threading.Event()

    def call() -> None:
        sim.relays.set("K1", "closed", timeout=TO)
        done.set()

    worker = threading.Thread(target=call)
    worker.start()
    assert not done.wait(0.1)
    sim.psu.measure("ch1", timeout=TO)  # other devices are not blocked
    sim.world.release_hang()
    assert done.wait(1.0)
    worker.join()
    assert sim.world.relay("relays", "K1") == "closed"
    assert not sim.world.faults("relays").hang


def test_unknown_fault_knob(sim: Sim) -> None:
    with pytest.raises(ValueError, match="unknown fault knobs"):
        sim.world.set_fault("psu1", explode=True)


def test_clear_all_faults(sim: Sim) -> None:
    sim.world.set_fault("psu1", wrong_identity=True)
    sim.world.clear_faults()
    assert sim.psu.identity(timeout=TO) == IDENTITY

"""sim.ecu: power, boot, heartbeat, diagnostics, currents, firmware and faults (DRV-3, DRV-4)."""

from __future__ import annotations

import time

import can
import pytest

from benchwarden.drivers.sim.ecu import EcuState, parse_version

from .conftest import TO, Sim, Ticker, drain


def heartbeats(msgs: list[can.Message]) -> list[can.Message]:
    return [m for m in msgs if m.arbitration_id == 0x100]


def test_boots_after_the_boot_delay_and_logs_to_the_console(sim: Sim) -> None:
    ecu = sim.world.ecu("ecu")
    sim.power_up(12.0)
    assert ecu.state is EcuState.BOOTING
    assert sim.psu.measure("ch1", timeout=TO).current == 0.12  # idle current while booting
    sim.advance(0.19)
    assert ecu.state is EcuState.BOOTING
    sim.advance(0.01)
    assert ecu.state is EcuState.RUNNING
    assert sim.psu.measure("ch1", timeout=TO).current == 0.35
    text = sim.world.console("dut_console").buffer.decode()
    assert text.splitlines() == [
        "SimECU bootloader",
        "BOOT fw=4.2.0",
        "INIT CAN 500k OK",
        "APP RUNNING",
    ]
    assert (ecu.power_ons, ecu.boots) == (1, 1)


def test_heartbeat_every_100_ms_with_counter_and_state(sim: Sim) -> None:
    sniff = sim.sniffer()
    sim.power_up()
    sim.advance(0.2)  # booted: first heartbeat now
    sim.advance(1.0)
    frames = heartbeats(drain(sniff))
    sniff.shutdown()
    assert len(frames) == 11
    assert [m.data[0] for m in frames] == list(range(11))
    assert {m.data[1] for m in frames} == {1}


@pytest.mark.parametrize(
    ("voltage", "relay_closed"), [(12.0, False), (8.9, True), (16.1, True), (0.0, True)]
)
def test_no_boot_without_proper_kl30(sim: Sim, voltage: float, relay_closed: bool) -> None:
    if relay_closed:
        sim.relays.set("K1", "closed", timeout=TO)
    sim.psu.set("ch1", voltage, 2.0, timeout=TO)
    sim.psu.output("ch1", True, timeout=TO)
    sim.advance(0.5)
    assert sim.world.ecu("ecu").state is EcuState.OFF
    assert sim.world.console("dut_console").buffer == b""


def test_power_loss_resets_and_a_new_power_on_boots_again(sim: Sim) -> None:
    ecu = sim.world.ecu("ecu")
    sim.power_up()
    sim.advance(0.3)
    sim.relays.set("K1", "open", timeout=TO)
    sim.advance(0.01)
    assert ecu.state is EcuState.OFF
    assert sim.psu.measure("ch1", timeout=TO).current == 0.0
    sim.relays.set("K1", "closed", timeout=TO)
    sim.advance(0.3)
    assert ecu.state is EcuState.RUNNING
    assert (ecu.power_ons, ecu.boots) == (2, 2)


def test_voltage_leaving_the_range_resets(sim: Sim) -> None:
    ecu = sim.world.ecu("ecu")
    sim.power_up(12.0)
    sim.advance(0.3)
    sim.psu.set("ch1", 17.0, 2.0, timeout=TO)
    sim.advance(0.01)
    assert ecu.state is EcuState.OFF


def test_brownout_fails_every_third_marginal_power_on(sim: Sim) -> None:
    """The deterministic fault the demo's flaky case relies on (brownout_fail_every: 3)."""
    ecu = sim.world.ecu("ecu")
    outcomes = []
    for _ in range(6):
        sim.power_up(9.0)
        sim.advance(0.3)
        outcomes.append(ecu.state)
        sim.power_down()
    assert outcomes == [EcuState.RUNNING, EcuState.RUNNING, EcuState.FAILED] * 2
    assert ecu.marginal_power_ons == 6
    assert "BROWNOUT RESET" in sim.world.console("dut_console").buffer.decode()


def test_power_ons_above_the_threshold_never_brown_out(sim: Sim) -> None:
    ecu = sim.world.ecu("ecu")
    for _ in range(6):
        sim.power_up(12.0)
        sim.advance(0.3)
        assert ecu.state is EcuState.RUNNING
        sim.power_down()
    assert ecu.marginal_power_ons == 0


def test_failed_ecu_stays_silent_at_idle_current(sim: Sim) -> None:
    ecu = sim.world.ecu("ecu")
    ecu.faults.no_boot = True
    sniff = sim.sniffer()
    sim.power_up()
    sim.advance(1.0)
    assert ecu.state is EcuState.FAILED
    assert heartbeats(drain(sniff)) == []
    sniff.shutdown()
    assert sim.psu.measure("ch1", timeout=TO).current == 0.12
    assert "BROWNOUT" not in sim.world.console("dut_console").buffer.decode()


def run_power_cycles(sim: Sim, n: int) -> list[EcuState]:
    out = []
    for _ in range(n):
        sim.power_up(9.0)
        sim.advance(0.3)
        out.append(sim.world.ecu("ecu").state)
        sim.power_down()
    return out


def test_brownout_fail_rate_is_seeded(sim: Sim, tmp_path: object) -> None:
    ecu = sim.world.ecu("ecu")
    ecu.faults.brownout_fail_every = 0
    ecu.faults.brownout_fail_rate = 0.5
    ecu.reseed()
    first = run_power_cycles(sim, 12)
    ecu.reseed(7)  # the bench's seed
    second = run_power_cycles(sim, 12)
    assert first == second
    assert EcuState.FAILED in first and EcuState.RUNNING in first


def test_stuck_heartbeat(sim: Sim) -> None:
    sim.world.ecu("ecu").faults.stuck_heartbeat = True
    sniff = sim.sniffer()
    sim.power_up()
    sim.advance(0.5)
    frames = heartbeats(drain(sniff))
    sniff.shutdown()
    assert len(frames) >= 3
    assert {m.data[0] for m in frames} == {0}


def test_overcurrent_puts_the_psu_in_constant_current_mode(sim: Sim) -> None:
    sim.world.ecu("ecu").faults.overcurrent = True
    sim.power_up(12.0, current=1.0)
    sim.advance(0.2)
    m = sim.psu.measure("ch1", timeout=TO)
    assert m.current == 1.0
    assert m.voltage == pytest.approx(10.0, abs=1e-3)  # 12 V * 1.0 / 1.2


def test_overcurrent_trips_ocp(sim: Sim) -> None:
    sim.world.ecu("ecu").faults.overcurrent = True
    sim.psu.set_protection("ch1", ovp=None, ocp=2.2, timeout=TO)
    sim.power_up(12.0, current=2.0)
    sim.advance(0.2)  # running: demands 2.4 A > OCP 2.2 A
    truth = sim.world.psu_truth("psu1", "ch1")
    assert (truth.output, truth.tripped, truth.trip_reason) == (False, True, "ocp")
    sim.advance(0.01)
    assert sim.world.ecu("ecu").state is EcuState.OFF


def test_firmware_file_is_read_at_boot(sim: Sim) -> None:
    fw = sim.data_dir / "sim" / "ecu_firmware.txt"
    fw.parent.mkdir(parents=True)
    fw.write_text("4.2.1\n")
    sim.power_up()
    sim.advance(0.3)
    assert sim.world.ecu("ecu").firmware == "4.2.1"
    assert "BOOT fw=4.2.1" in sim.world.console("dut_console").buffer.decode()


def test_empty_firmware_file_means_the_default(sim: Sim) -> None:
    fw = sim.data_dir / "sim" / "ecu_firmware.txt"
    fw.parent.mkdir(parents=True)
    fw.write_text("  \n")
    sim.power_up()
    sim.advance(0.3)
    assert sim.world.ecu("ecu").firmware == "4.2.0"


def diag(sim: Sim, request: list[int]) -> bytes:
    sniff = sim.sniffer()
    sim.can0.send(_frame(0x7E0, bytes(request)), timeout=TO)
    sim.advance(0.01)
    responses = [m for m in drain(sniff) if m.arbitration_id == 0x7E8]
    sniff.shutdown()
    assert len(responses) == 1
    return bytes(responses[0].data)


def _frame(can_id: int, data: bytes) -> object:
    from benchwarden.drivers.base import CanFrame

    return CanFrame(can_id, data)


@pytest.mark.parametrize(
    ("request_", "response"),
    [
        ([0x02, 0x10, 0x03], [0x02, 0x50, 0x03]),
        ([0x02, 0x3E, 0x00], [0x02, 0x7E, 0x00]),
        ([0x03, 0x22, 0xF1, 0x89], [0x06, 0x62, 0xF1, 0x89, 4, 2, 0]),
        ([0x02, 0x27, 0x01], [0x03, 0x7F, 0x27, 0x11]),
        ([0x03, 0x22, 0xF1, 0x90], [0x03, 0x7F, 0x22, 0x11]),
    ],
)
def test_diagnostics(sim: Sim, request_: list[int], response: list[int]) -> None:
    sim.power_up()
    sim.advance(0.3)
    got = diag(sim, request_)
    assert got == bytes(response).ljust(8, b"\xaa")


def test_no_diagnostics_while_off(sim: Sim) -> None:
    sniff = sim.sniffer()
    sim.can0.send(_frame(0x7E0, bytes([0x02, 0x10, 0x01])), timeout=TO)
    sim.advance(0.05)
    assert [m for m in drain(sniff) if m.arbitration_id == 0x7E8] == []
    sniff.shutdown()


def test_other_frames_are_ignored(sim: Sim) -> None:
    sim.power_up()
    sim.advance(0.3)
    sniff = sim.sniffer()
    sim.can0.send(_frame(0x7E0, b"\x01"), timeout=TO)  # too short
    sim.can0.send(_frame(0x123, b"\x02\x10\x01"), timeout=TO)  # not a diag id
    sim.advance(0.01)
    assert [m for m in drain(sniff) if m.arbitration_id == 0x7E8] == []
    sniff.shutdown()


def test_a_long_clock_jump_does_not_flood_the_bus(sim: Sim) -> None:
    sniff = sim.sniffer()
    sim.power_up()
    sim.advance(0.3)
    drain(sniff)
    sim.clock.advance(3600.0)
    sim.world.tick()
    frames = heartbeats(drain(sniff))
    sniff.shutdown()
    assert len(frames) == 1000
    sim.advance(0.1)


@pytest.mark.parametrize(
    ("text", "version"),
    [("4.2.1", (4, 2, 1)), ("fw 10.0", (10, 0, 0)), ("x", (0, 0, 0)), ("999.1.1", (255, 1, 1))],
)
def test_parse_version(text: str, version: tuple[int, int, int]) -> None:
    assert parse_version(text) == version


def test_ecu_without_can_or_console(sim: Sim) -> None:
    from benchwarden.config.bench import SimEcuConfig
    from benchwarden.drivers.sim.ecu import SimEcu

    cfg = SimEcuConfig.model_validate(
        {"can": "nowhere", "power": {"psu": "psu1", "channel": "ch1", "relay": "relays.K2"}}
    )
    ecu = SimEcu("ecu2", cfg, sim.world)
    sim.world.ecus["ecu2"] = ecu
    sim.relays.set("K2", "closed", timeout=TO)
    sim.power_up()
    sim.advance(0.5)
    assert ecu.state is EcuState.RUNNING
    assert sim.psu.measure("ch1", timeout=TO).current == pytest.approx(0.70)  # two ECUs
    ecu.close()
    ecu.close()


@pytest.mark.slow
def test_real_time_ticking(sim: Sim) -> None:
    from benchwarden.clock import SystemClock
    from benchwarden.config.loader import load_profiles
    from benchwarden.drivers.sim.world import SimWorld
    from tests.sim_project import SIM, sim_bench

    world = SimWorld.from_bench(
        sim_bench(), load_profiles(SIM), SystemClock(), can_channels={"can0": sim.channel + "rt"}
    )
    from benchwarden.drivers.sim.psu import SimPsu
    from benchwarden.drivers.sim.relay import SimRelayBoard

    world.start(period_s=0.005)
    world.start()  # idempotent
    try:
        SimRelayBoard("relays", world).set("K1", "closed", timeout=TO)
        psu = SimPsu("psu1", world)
        psu.set("ch1", 12.0, 2.0, timeout=TO)
        psu.output("ch1", True, timeout=TO)
        deadline = time.monotonic() + 0.5
        while world.ecu("ecu").state is not EcuState.RUNNING and time.monotonic() < deadline:
            time.sleep(0.01)
        assert world.ecu("ecu").state is EcuState.RUNNING
    finally:
        world.close()
        world.close()


def test_with_ticker_driver_receives_heartbeats(sim: Sim) -> None:
    sim.power_up()
    with Ticker(sim):
        got = sim.can0.receive(0.3, 50, [0x100], timeout=TO)
    assert got.count_total >= 3
    assert all(f.id == 0x100 for f in got.frames)

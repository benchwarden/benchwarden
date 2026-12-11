"""sim.sensor_node and sim.dmm: the SN-B board as built and the meter that probes it (ADR-0025).

Physical truth: the world's PSU, the board state and the console, driven by a FakeClock.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from benchwarden.clock import FakeClock
from benchwarden.config.bench import SENSOR_NODE_VARIANTS, Bench
from benchwarden.config.loader import load_file, load_profiles
from benchwarden.drivers.registry import DriverContext, build_drivers
from benchwarden.drivers.sim.dmm import SimDmm
from benchwarden.drivers.sim.psu import SimPsu
from benchwarden.drivers.sim.sensor_node import (
    BOOT_LINE,
    VARIANTS,
    BoardState,
    SimSensorNode,
)
from benchwarden.drivers.sim.serial import SimSerialPort
from benchwarden.drivers.sim.world import SimWorld
from benchwarden.errors import ExecCode, ExecutionError

ROOT = Path(__file__).resolve().parents[3]
SNB = ROOT / "examples" / "sensor-node-bench"
T0 = datetime(2026, 11, 7, 9, 0, tzinfo=UTC)
TO = 1.0


@dataclass
class Board:
    world: SimWorld
    clock: FakeClock
    psu: SimPsu
    dmm: SimDmm
    console: SimSerialPort

    @property
    def node(self) -> SimSensorNode:
        return self.world.sensor_node("snb")

    def advance(self, seconds: float, step: float = 0.01) -> None:
        """Advance the clock in ticks of `step` (like the 10 ms server ticker)."""
        n = round(seconds / step)
        for _ in range(n):
            self.clock.advance(step)
            self.world.tick()

    def supply(self, volts: float, on: bool = True) -> None:
        self.psu.set("ch1", volts, 0.25, timeout=TO)
        self.psu.output("ch1", on, timeout=TO)
        self.world.tick()

    def v(self, point: str) -> float:
        return self.dmm.measure(point, "dc_voltage", timeout=TO).value

    def current(self) -> float:
        return self.psu.measure("ch1", timeout=TO).current

    def text(self) -> str:
        return self.console.read(0.0, 65536, None, timeout=TO).text

    def send(self, line: str) -> None:
        self.console.write((line + "\n").encode(), timeout=TO)


def _make(tmp_path: Path, variant: str | None = None) -> Board:
    bench = load_file(SNB / "bench.yaml", Bench).model
    if variant is not None:
        data = yaml.safe_load((SNB / "bench.yaml").read_text(encoding="utf-8"))
        data["devices"]["snb"]["sim"]["variant"] = variant
        bench = Bench.model_validate(data)
    clock = FakeClock(T0, mono=50.0)
    profiles = load_profiles(SNB)
    world = SimWorld.from_bench(bench, profiles, clock, tmp_path)
    built = build_drivers(DriverContext(bench, profiles, SNB, tmp_path, world, clock))
    psu, dmm, console = (built.drivers[d] for d in ("psu1", "dmm1", "console"))
    assert isinstance(psu, SimPsu) and isinstance(dmm, SimDmm)
    assert isinstance(console, SimSerialPort)
    return Board(world, clock, psu, dmm, console)


@pytest.fixture
def board(tmp_path: Path) -> Iterator[Board]:
    made = _make(tmp_path)
    yield made
    made.world.close()


@pytest.fixture
def board_c(tmp_path: Path) -> Iterator[Board]:
    """The rev-c variant (the bench file selects it)."""
    made = _make(tmp_path, "rev-c")
    yield made
    made.world.close()


# ---------------------------------------------------------------------------- power and UVLO
def test_off_without_power_reads_zero(board: Board) -> None:
    assert board.node.state is BoardState.OFF
    assert [board.v(p) for p in ("TP_VIN", "TP_5V0", "TP_3V3")] == [0.0, 0.0, 0.0]
    assert board.current() == 0.0


def test_rails_at_nominal_input(board: Board) -> None:
    board.supply(12.0)
    assert board.node.state is BoardState.BOOTING
    assert board.v("TP_VIN") == pytest.approx(11.97, abs=1e-9)
    assert abs(board.v("TP_5V0") - 4.98) <= 0.01
    assert abs(board.v("TP_3V3") - 3.17) <= 0.005
    assert board.world.dmm_dc_voltage("dmm1", "TP_GND") == 0.0  # not declared on dmm1


@pytest.mark.parametrize("vin", [9.4, 10.0, 12.0, 14.0, 16.0, 16.5])
def test_rails_across_the_input_range(board: Board, vin: float) -> None:
    board.supply(vin)
    board.advance(0.3)
    assert board.node.state is BoardState.RUNNING
    assert board.v("TP_VIN") == pytest.approx(vin - 0.03, abs=1e-9)
    assert 4.97 <= board.v("TP_5V0") <= 4.99
    assert 3.165 <= board.v("TP_3V3") <= 3.175


def test_uvlo_turn_on_threshold_is_9_4_v(board: Board) -> None:
    board.supply(9.39)
    board.advance(0.3)
    assert board.node.state is BoardState.OFF
    assert board.v("TP_5V0") == 0.0
    assert board.v("TP_3V3") == 0.0
    assert board.current() == pytest.approx(0.0004)
    assert board.text() == ""
    board.supply(9.4)
    assert board.node.state is BoardState.BOOTING


def test_uvlo_hysteresis_turns_off_below_9_2_v(board: Board) -> None:
    board.supply(12.0)
    board.advance(0.3)
    board.supply(9.3)  # inside the hysteresis band: stays on
    board.advance(0.1)
    assert board.node.state is BoardState.RUNNING
    board.supply(9.21)
    assert board.node.state is BoardState.RUNNING
    board.supply(9.19)
    assert board.node.state is BoardState.OFF
    assert (board.v("TP_5V0"), board.v("TP_3V3")) == (0.0, 0.0)
    board.supply(9.3)  # coming back from below: not yet above the turn-on threshold
    board.advance(0.3)
    assert board.node.state is BoardState.OFF


def test_board_is_off_at_the_9_v_minimum_input(board: Board) -> None:
    board.supply(12.0)
    board.advance(0.3)
    board.supply(9.0)
    board.advance(0.3)
    assert board.node.state is BoardState.OFF
    assert board.v("TP_VIN") == pytest.approx(8.97, abs=1e-9)
    assert (board.v("TP_5V0"), board.v("TP_3V3")) == (0.0, 0.0)


def test_output_off_turns_the_board_off(board: Board) -> None:
    board.supply(12.0)
    board.advance(0.3)
    board.supply(12.0, on=False)
    assert board.node.state is BoardState.OFF
    assert board.v("TP_VIN") == 0.0


# ---------------------------------------------------------------------------- currents
@pytest.mark.parametrize("vin", [9.6, 12.0, 16.0])
def test_currents_per_mode_scale_with_12_over_vin(board: Board, vin: float) -> None:
    board.supply(vin)
    board.advance(0.2)
    idle = board.current()
    assert idle == pytest.approx(0.036 * 12.0 / vin, abs=0.001 + 1e-4)
    board.send("mode active")
    board.advance(0.02)
    assert board.node.mode == "active"
    assert board.current() == pytest.approx(0.086 * 12.0 / vin, abs=0.001 + 1e-4)
    board.send("mode idle")
    board.advance(0.02)
    assert board.current() == pytest.approx(0.036 * 12.0 / vin, abs=0.001 + 1e-4)


def test_idle_current_during_boot(board: Board) -> None:
    board.supply(12.0)
    assert board.node.state is BoardState.BOOTING
    assert board.current() == pytest.approx(0.036, abs=0.0011)


def test_noise_is_small_and_deterministic(board: Board) -> None:
    board.supply(12.0)
    board.advance(0.3)
    first = [board.v("TP_5V0"), board.v("TP_3V3"), board.current()]
    assert [board.v("TP_5V0"), board.v("TP_3V3"), board.current()] == first  # same millisecond
    readings = set()
    for _ in range(50):
        board.advance(0.01)
        readings.add(board.v("TP_3V3"))
        assert abs(board.v("TP_5V0") - 4.98) <= 0.01
        assert abs(board.current() - 0.036) <= 0.001 + 1e-9
    assert len(readings) > 5  # it does vary
    assert all(abs(r - 3.17) <= 0.005 for r in readings)


# ---------------------------------------------------------------------------- firmware
def test_boot_banner_180_ms_after_power_up(board: Board) -> None:
    board.supply(12.0)
    board.advance(0.17)
    assert board.text() == ""
    board.advance(0.01)
    assert board.node.state is BoardState.RUNNING
    assert board.text() == BOOT_LINE + "\n"


def test_banner_again_after_every_power_cycle(board: Board) -> None:
    for n in range(1, 4):
        board.supply(12.0)
        board.advance(0.2)
        assert board.text() == BOOT_LINE + "\n"
        board.supply(12.0, on=False)
        assert (board.node.power_ons, board.node.boots) == (n, n)


def test_selftest_answers_after_300_ms(board: Board) -> None:
    board.supply(12.0)
    board.advance(0.2)
    board.text()
    board.send("selftest")
    board.advance(0.29)
    assert board.text() == ""
    board.advance(0.02)
    assert board.text() == "SELFTEST PASS\n"


def test_mode_commands_answer_at_once(board: Board) -> None:
    board.supply(12.0)
    board.advance(0.2)
    board.text()
    board.console.write(b"mode active\r\n", timeout=TO)  # CR LF is accepted
    board.advance(0.01)
    assert board.text() == "MODE ACTIVE\n"
    board.send("mode idle")
    board.advance(0.01)
    assert board.text() == "MODE IDLE\n"
    assert board.node.commands == ["mode active", "mode idle"]


def test_unknown_command_and_split_lines(board: Board) -> None:
    board.supply(12.0)
    board.advance(0.2)
    board.text()
    board.console.write(b"self", timeout=TO)
    board.advance(0.01)
    board.console.write(b"test\nhelp\n\n", timeout=TO)
    board.advance(0.01)
    assert board.text() == "ERR unknown command\n"
    board.advance(0.3)
    assert board.text() == "SELFTEST PASS\n"


def test_input_while_off_or_booting_is_lost(board: Board) -> None:
    board.send("mode active")  # board off
    board.supply(12.0)
    board.send("selftest")  # booting
    board.advance(0.6)
    assert board.text() == BOOT_LINE + "\n"
    assert board.node.mode == "idle"
    assert board.node.commands == []


def test_power_loss_cancels_a_pending_selftest_and_resets_the_mode(board: Board) -> None:
    board.supply(12.0)
    board.advance(0.2)
    board.send("mode active")
    board.send("selftest")
    board.advance(0.1)
    board.text()
    board.supply(9.0)
    board.advance(0.3)
    assert board.text() == ""
    assert board.node.mode == "idle"


def test_overlong_line_is_truncated(board: Board) -> None:
    board.supply(12.0)
    board.advance(0.2)
    board.text()
    board.console.write(b"x" * 1000 + b"\n", timeout=TO)
    board.advance(0.01)
    assert board.text() == "ERR unknown command\n"
    assert len(board.node.commands[-1]) == 256


# ---------------------------------------------------------------------------- meter
def test_meter_refuses_undeclared_points_and_quantities(board: Board) -> None:
    with pytest.raises(ExecutionError) as exc:
        board.dmm.measure("TP_CLK", "dc_voltage", timeout=TO)
    assert exc.value.code is ExecCode.DRIVER_PROTOCOL_ERROR
    with pytest.raises(ExecutionError) as exc:
        board.dmm.measure("TP_3V3", "resistance", timeout=TO)  # type: ignore[arg-type]
    assert exc.value.code is ExecCode.DRIVER_PROTOCOL_ERROR
    with pytest.raises(ExecutionError):
        board.dmm.identity(timeout=TO)


def test_meter_point_the_board_lacks(board: Board) -> None:
    board.world.dmms["dmm1"] = ("TP_VIN", "TP_X")
    meter = SimDmm("dmm1", board.world, ("TP_VIN", "TP_X"))
    with pytest.raises(ExecutionError, match="no test point 'TP_X'"):
        meter.measure("TP_X", "dc_voltage", timeout=TO)


def test_meter_wired_to_no_board(board: Board) -> None:
    meter = SimDmm("dmm9", board.world, ("TP_VIN",))
    with pytest.raises(ExecutionError, match="not wired to anything"):
        meter.measure("TP_VIN", "dc_voltage", timeout=TO)


def test_meter_calls_are_reads(board: Board) -> None:
    board.supply(12.0)
    board.v("TP_3V3")
    calls = [c for c in board.world.calls if c.device == "dmm1"]
    assert [(c.method, c.actuation) for c in calls] == [("measure", False)]
    assert board.dmm.capabilities.points == ("TP_VIN", "TP_5V0", "TP_3V3")
    assert board.dmm.device_id == "dmm1"
    board.dmm.close()


def test_relay_fed_board(tmp_path: Path) -> None:
    """A board fed through a relay is powered only while the relay is closed."""
    data = yaml.safe_load((SNB / "bench.yaml").read_text(encoding="utf-8"))
    data["devices"]["k"] = {
        "driver": "sim.relay",
        "relays": {"K1": {"safe": "open"}},
    }
    data["devices"]["snb"]["sim"]["power"]["relay"] = "k.K1"
    bench = Bench.model_validate(data)
    clock = FakeClock(T0, mono=50.0)
    world = SimWorld.from_bench(bench, load_profiles(SNB), clock, tmp_path)
    try:
        with world.lock:
            ch = world.psu_channel("psu1", "ch1")
            ch.voltage, ch.current_limit, ch.output = 12.0, 0.25, True
        world.tick()
        node = world.sensor_node("snb")
        assert node.state is BoardState.OFF
        assert world.psu_truth("psu1", "ch1").current == 0.0
        world.relays["k"]["K1"] = "closed"
        world.tick()
        assert node.state is BoardState.BOOTING
        assert world.dmm_dc_voltage("dmm1", "TP_VIN") == pytest.approx(11.97)
    finally:
        world.close()


# ---------------------------------------------------------------------------- variants
def test_rev_b_is_the_default_variant(board: Board) -> None:
    assert board.node.config.variant == "rev-b"
    assert board.node.variant == "rev-b"


def test_rev_c_turns_on_at_8_4_v_and_off_below_8_2_v(board_c: Board) -> None:
    board_c.supply(8.39)
    board_c.advance(0.3)
    assert board_c.node.state is BoardState.OFF
    board_c.supply(8.4)
    board_c.advance(0.3)
    assert board_c.node.state is BoardState.RUNNING
    board_c.supply(8.21)
    assert board_c.node.state is BoardState.RUNNING
    board_c.supply(8.19)
    assert board_c.node.state is BoardState.OFF


def test_rev_c_runs_at_the_9_v_minimum_input(board_c: Board) -> None:
    board_c.supply(9.0)
    board_c.advance(0.3)
    assert board_c.node.state is BoardState.RUNNING
    assert abs(board_c.v("TP_5V0") - 4.98) <= 0.01
    assert abs(board_c.v("TP_3V3") - 3.297) <= 0.005


@pytest.mark.parametrize("vin", [9.6, 12.0, 16.0])
def test_rev_c_currents_scale_with_12_over_vin(board_c: Board, vin: float) -> None:
    board_c.supply(vin)
    board_c.advance(0.2)
    assert board_c.current() == pytest.approx(0.0428 * 12.0 / vin, abs=0.001 + 1e-4)
    board_c.send("mode active")
    board_c.advance(0.02)
    assert board_c.current() == pytest.approx(0.0889 * 12.0 / vin, abs=0.001 + 1e-4)


def test_rev_c_answers_its_release_and_keeps_the_boot_line(board_c: Board) -> None:
    board_c.supply(12.0)
    board_c.advance(0.3)
    board_c.send("version")
    board_c.advance(0.02)
    assert board_c.text().splitlines() == [BOOT_LINE, "SN-B fw 2.1.1"]


def test_variant_can_be_switched_at_runtime(board: Board) -> None:
    board.node.set_variant("rev-c")
    assert board.node.variant == "rev-c"
    board.supply(9.0)
    board.advance(0.3)
    assert board.node.state is BoardState.RUNNING
    with pytest.raises(ValueError, match="rev-z"):
        board.node.set_variant("rev-z")


def test_the_model_knows_every_configurable_variant() -> None:
    assert set(VARIANTS) == set(SENSOR_NODE_VARIANTS)

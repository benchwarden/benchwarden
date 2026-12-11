"""Simulated SN-B sensor node as built, revision B or C (sim.sensor_node, ADR-0025).

The example board of `examples/sensor-node-bench`: a 5 V buck converter, a 3.3 V LDO and a
microcontroller with a debug UART. The model is the board *as assembled*, including its two
assembly faults; the example validation has to find them from measurements alone, so the values
live here and nowhere in the bench files an agent reads.

Behaviour (driven by `SimWorld.tick()` with the world lock held):
- **Power.** The board is fed by one PSU channel (optionally through a relay). Input
  undervoltage lockout: it turns on when the input reaches 9.4 V and off below 9.2 V (0.2 V of
  hysteresis). Off: both rails 0 V, 0.4 mA input current, no UART.
- **Rails.** TP_5V0 4.98 V (± 0.01 V noise) and TP_3V3 3.17 V (± 0.005 V noise) while on.
  TP_VIN is the PSU voltage minus 0.03 V of cable drop. TP_GND is 0 V.
- **Current.** Idle 36 mA, active 86 mA at 12 V (± 1 mA noise), scaled by 12 / Vin (a buck
  converter draws less at a higher input).
- **Firmware.** Prints `SN-B boot ok` 180 ms after the input rises above the turn-on threshold,
  after every power cycle, and starts in idle mode. Commands on the UART (one per line):
  `selftest` -> `SELFTEST PASS` after 300 ms; `mode active` / `mode idle` -> `MODE ACTIVE` /
  `MODE IDLE` at once (and the current draw changes); anything else -> `ERR unknown command`.
  Bytes that arrive while the firmware is not running are lost, as on the real UART.
- **Noise** is small and deterministic: a function of the seed, the quantity and the clock's
  millisecond, so a FakeClock test always reads the same value and two reads in the same
  millisecond agree.
- TP_CLK (16 MHz) is not offered: the bench has no frequency counter.
- **Variants.** The values above are revision B (`variant: rev-b`, the default). Revision C
  (`variant: rev-c`) differs in five values: it turns on at 8.4 V and off below 8.2 V; TP_3V3
  is 3.297 V; it draws 42.8 mA idle and 88.9 mA active at 12 V (same 12 / Vin scaling and
  noise); `version` answers `SN-B fw 2.1.1`. The boot line and everything else are unchanged.
  The bench file sets the starting variant; `set_variant` switches it while the bench runs
  (the board validator does this for a revision's `simulator.json`, services/bench.py).
- **Emulated firmware** (`firmware:` in the wiring, ADR-0029): the microcontroller is an
  emulator running the real SN-B firmware instead of the modelled one. Power-on starts the
  process, power-off kills it; the board is "booting" until the emulator's UART is connected and
  "running" from then on. Console bytes are relayed to the firmware and its output to the
  console; the model only follows `mode` commands for the current draw and answers nothing.
"""

from __future__ import annotations

import enum
import logging
import random
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from benchwarden.config.bench import SENSOR_NODE_TEST_POINTS, SimSensorNodeConfig
from benchwarden.drivers.base import driver_error
from benchwarden.errors import ExecCode

if TYPE_CHECKING:
    from benchwarden.drivers.sim.emulator import EmulatedFirmware
    from benchwarden.drivers.sim.world import SimWorld

log = logging.getLogger(__name__)

# Revision B values (the default variant); revision C is in VARIANTS.
UVLO_ON_V = 9.4
UVLO_OFF_V = 9.2
CABLE_DROP_V = 0.03
RAIL_5V0_V = 4.98
RAIL_5V0_NOISE_V = 0.01
RAIL_3V3_V = 3.17
RAIL_3V3_NOISE_V = 0.005
NOMINAL_INPUT_V = 12.0
IDLE_CURRENT_A = 0.036  # at 12 V
ACTIVE_CURRENT_A = 0.086  # at 12 V
CURRENT_NOISE_A = 0.001
OFF_CURRENT_A = 0.0004
BOOT_DELAY_S = 0.180
SELFTEST_DELAY_S = 0.300
BOOT_LINE = "SN-B boot ok"
FW_VERSION = "2.1.0"  # what the modelled firmware answers to `version` (the release)
MAX_LINE_BYTES = 256  # a longer line without a newline is dropped, as a small UART buffer would


@dataclass(frozen=True)
class Variant:
    """The values in which one board revision differs from another."""

    uvlo_on_v: float
    uvlo_off_v: float
    rail_3v3_v: float
    idle_current_a: float  # at 12 V
    active_current_a: float  # at 12 V
    fw_version: str


VARIANTS: dict[str, Variant] = {
    "rev-b": Variant(
        UVLO_ON_V, UVLO_OFF_V, RAIL_3V3_V, IDLE_CURRENT_A, ACTIVE_CURRENT_A, FW_VERSION
    ),
    "rev-c": Variant(8.4, 8.2, 3.297, 0.0428, 0.0889, "2.1.1"),
}


class BoardState(enum.Enum):
    OFF = "off"
    BOOTING = "booting"
    RUNNING = "running"


@dataclass
class _Uart:
    seen: int = 0  # how many `written` chunks of the console were consumed
    line: bytearray = field(default_factory=bytearray)
    pending: list[tuple[float, str]] = field(default_factory=list)  # (due, line) to print


class SimSensorNode:
    """The SN-B board model. Driven by SimWorld.tick() with the world lock held."""

    def __init__(self, device_id: str, config: SimSensorNodeConfig, world: SimWorld) -> None:
        self.device_id = device_id
        self.config = config
        self._world = world
        self.variant: str = config.variant
        self._v = VARIANTS[config.variant]
        self.state = BoardState.OFF
        self.mode = "idle"
        self._since = 0.0
        self._uart = _Uart()
        self.power_ons = 0
        self.boots = 0
        self.commands: list[str] = []  # every command line the firmware received (tests)
        self._firmware: EmulatedFirmware | None = None
        if config.firmware is not None:
            from benchwarden.drivers.sim.emulator import EmulatedFirmware

            serial = config.serial
            work = (
                world.data_dir / "sim" / device_id
                if world.data_dir is not None
                else Path(tempfile.mkdtemp(prefix=f"bw-emu-{device_id}-"))
            )

            def on_output(data: bytes) -> None:
                if serial is not None:
                    world.console_output(serial, data)

            self._firmware = EmulatedFirmware(
                device_id, config.firmware, world.bench_dir or Path.cwd(), work, on_output
            )

    @property
    def firmware(self) -> EmulatedFirmware | None:
        """The emulator running the board's firmware, if the wiring asks for one."""
        return self._firmware

    def set_variant(self, variant: str) -> None:
        """Behave as another board revision from now on (call with the world lock held). Raises
        ValueError for a variant the model does not know."""
        if variant not in VARIANTS:
            known = ", ".join(VARIANTS)
            raise ValueError(f"unknown sensor node variant {variant!r} (known: {known})")
        self.variant = variant
        self._v = VARIANTS[variant]

    def close(self) -> None:
        """Bench shutdown: stop the emulator (no-op for the modelled firmware)."""
        if self._firmware is not None:
            self._firmware.close()

    # ------------------------------------------------------------------ wiring
    def fed_by(self, psu: str, channel: str) -> bool:
        power = self.config.power
        if power.psu != psu or power.channel != channel:
            return False
        return power.relay is None or self._world.relay_closed(power.relay)

    def input_voltage(self) -> float:
        """The voltage at the PSU end of the input cable (0 when not connected)."""
        power = self.config.power
        if power.relay is not None and not self._world.relay_closed(power.relay):
            return 0.0
        voltage, _ = self._world.electrical(power.psu, power.channel)
        return voltage

    @property
    def on(self) -> bool:
        """The rails are up (booting or running)."""
        return self.state is not BoardState.OFF

    def draw(self, source_voltage: float) -> float:
        """The input current the board demands (A) from a source set to `source_voltage`.

        Uses the source setpoint, not the terminal voltage, so the PSU's load model never
        recurses into itself.
        """
        if source_voltage <= 0:
            return 0.0
        if not self.on:
            return OFF_CURRENT_A
        active = self.state is BoardState.RUNNING and self.mode == "active"
        base = self._v.active_current_a if active else self._v.idle_current_a
        current = base * NOMINAL_INPUT_V / source_voltage
        return max(0.0, current + self._noise("current", CURRENT_NOISE_A))

    # ------------------------------------------------------------------ test points
    def test_point_voltage(self, point: str) -> float:
        """The DC voltage at a test point right now (V). Raises for a point the board lacks."""
        if point == "TP_VIN":
            vin = self.input_voltage()
            return max(0.0, vin - CABLE_DROP_V) if vin > 0 else 0.0
        if point == "TP_5V0":
            return RAIL_5V0_V + self._noise("5v0", RAIL_5V0_NOISE_V) if self.on else 0.0
        if point == "TP_3V3":
            return self._v.rail_3v3_v + self._noise("3v3", RAIL_3V3_NOISE_V) if self.on else 0.0
        if point == "TP_GND":
            return 0.0
        raise driver_error(
            ExecCode.DRIVER_PROTOCOL_ERROR,
            self.config.dmm or self.device_id,
            f"the simulated board has no test point {point!r} (it offers "
            f"{', '.join(SENSOR_NODE_TEST_POINTS)}).",
        )

    def _noise(self, quantity: str, amplitude: float) -> float:
        millisecond = int(self._world.clock.monotonic() * 1000)
        rng = random.Random(f"{self.config.seed}:{quantity}:{millisecond}")  # noqa: S311 - sim noise
        return rng.uniform(-amplitude, amplitude)

    # ------------------------------------------------------------------ time
    def tick(self) -> None:
        now = self._world.clock.monotonic()
        vin = self.input_voltage()
        if self.state is BoardState.OFF and vin >= self._v.uvlo_on_v:
            self._power_on(now)
        elif self.state is not BoardState.OFF and vin < self._v.uvlo_off_v:
            log.info("sim board %s: off (input %.2f V)", self.device_id, vin)
            self._power_off()
        if self.state is BoardState.BOOTING and self._booted(now):
            self.state = BoardState.RUNNING
            self.boots += 1
            if self._firmware is None:
                self._print(BOOT_LINE)
        if self.state is BoardState.RUNNING:
            self._receive(now)
            self._flush(now)
        else:
            self._drop_input()

    def _booted(self, now: float) -> bool:
        if self._firmware is not None:
            return self._firmware.connected  # the emulator's UART is up: the firmware runs
        return now - self._since >= BOOT_DELAY_S - 1e-9

    def _power_on(self, now: float) -> None:
        self.power_ons += 1
        self.state = BoardState.BOOTING
        self.mode = "idle"
        self._since = now
        self._drop_input()
        if self._firmware is not None:
            self._firmware.start()

    def _power_off(self) -> None:
        self.state = BoardState.OFF
        self.mode = "idle"
        self._uart.pending.clear()
        if self._firmware is not None:
            self._firmware.stop()

    # ------------------------------------------------------------------ UART
    def _written(self) -> list[bytes]:
        serial = self.config.serial
        if serial is None or serial not in self._world.consoles:
            return []
        return self._world.consoles[serial].written

    def _drop_input(self) -> None:
        self._uart.seen = len(self._written())
        self._uart.line.clear()

    def _receive(self, now: float) -> None:
        written = self._written()
        uart = self._uart
        for chunk in written[uart.seen :]:
            if self._firmware is not None:
                self._firmware.write(chunk)
            for byte in chunk:
                if byte == 0x0A:  # newline ends a command
                    self._command(bytes(uart.line).decode("utf-8", errors="replace"), now)
                    uart.line.clear()
                elif len(uart.line) < MAX_LINE_BYTES:
                    uart.line.append(byte)
        uart.seen = len(written)

    def _command(self, raw: str, now: float) -> None:
        text = raw.strip()
        if not text:
            return
        self.commands.append(text)
        if self._firmware is not None:  # the firmware answers; the model follows the mode only
            if text == "mode active":
                self.mode = "active"
            elif text == "mode idle":
                self.mode = "idle"
            return
        if text == "selftest":
            self._uart.pending.append((now + SELFTEST_DELAY_S, "SELFTEST PASS"))
        elif text == "mode active":
            self.mode = "active"
            self._print("MODE ACTIVE")
        elif text == "mode idle":
            self.mode = "idle"
            self._print("MODE IDLE")
        elif text == "version":
            self._print(f"SN-B fw {self._v.fw_version}")
        else:
            self._print("ERR unknown command")

    def _flush(self, now: float) -> None:
        due = [line for at, line in self._uart.pending if at <= now + 1e-9]
        self._uart.pending = [(at, line) for at, line in self._uart.pending if at > now + 1e-9]
        for line in due:
            self._print(line)

    def _print(self, line: str) -> None:
        if self.config.serial is not None:
            self._world.console_write(self.config.serial, line)

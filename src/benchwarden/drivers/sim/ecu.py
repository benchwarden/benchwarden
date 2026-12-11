"""Simulated ECU: boot, heartbeat, diagnostics, load current and fault injection (sim.ecu).

Behaviour (ARCHITECTURE §11, POLICY_SPEC §3.2):
- **Power.** KL30 is powered when the feeding PSU output is on, the relay is closed and the
  terminal voltage is inside `operating_voltage`. Losing power at any time resets the ECU.
- **Power-on.** Prints `SimECU bootloader`, draws the idle current and boots after
  `boot_delay`: prints `BOOT fw=<version>`, `INIT CAN 500k OK`, `APP RUNNING`, then draws the run
  current and sends the heartbeat. The version is read at boot from
  `<data_dir>/sim/ecu_firmware.txt` (default `4.2.0`).
- **Heartbeat** `heartbeat_id` every `heartbeat_period`: byte0 = counter (mod 256), byte1 =
  state (1 = running).
- **Faults.** Below `brownout_below_v` a power-on is marginal: every `brownout_fail_every`-th
  marginal power-on fails (deterministic), or each fails with `brownout_fail_rate` (seeded RNG).
  A failed boot prints `BROWNOUT RESET` and the ECU stays silent at idle current until the next
  power cycle. `no_boot`: never boots. `stuck_heartbeat`: the counter never advances.
  `overcurrent`: when running, the ECU demands 1.2 x the PSU current limit.
- **Diagnostics** (a minimal UDS subset, single frames, padded with 0xAA) on
  `diag_request_id` -> `diag_response_id`, only while running:
  `10 xx` -> `50 xx`; `3E 00` -> `7E 00`; `22 F1 89` -> `62 F1 89 <major> <minor> <patch>`;
  anything else -> `7F <sid> 11` (service not supported).
"""

from __future__ import annotations

import enum
import logging
import random
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

import can

from benchwarden.config.bench import SimEcuConfig, SimEcuFaults

if TYPE_CHECKING:
    from benchwarden.drivers.sim.world import SimWorld

log = logging.getLogger(__name__)

DEFAULT_FIRMWARE = "4.2.0"
FIRMWARE_FILE = ("sim", "ecu_firmware.txt")
MAX_CATCH_UP_FRAMES = 1000  # heartbeats sent at most per tick after a long clock jump
_PAD = 0xAA


class EcuState(enum.Enum):
    OFF = "off"
    BOOTING = "booting"
    RUNNING = "running"
    FAILED = "failed"  # a boot failed; silent until power is removed


def parse_version(text: str) -> tuple[int, int, int]:
    """'4.2.1' -> (4, 2, 1); missing or non-numeric parts are 0 (each capped at 255)."""
    parts = re.findall(r"\d+", text)[:3]
    nums = [min(int(p), 255) for p in parts] + [0, 0, 0]
    return nums[0], nums[1], nums[2]


@dataclass
class EcuFaults:
    """The ECU's fault knobs: a mutable copy of `sim.faults`, so tests can change them live."""

    seed: int = 0
    brownout_below_v: float | None = None
    brownout_fail_every: int = 0
    brownout_fail_rate: float = 0.0
    no_boot: bool = False
    stuck_heartbeat: bool = False
    overcurrent: bool = False

    @classmethod
    def from_config(cls, faults: SimEcuFaults) -> EcuFaults:
        return cls(**faults.model_dump())


class SimEcu:
    """The ECU model. Driven by SimWorld.tick() with the world lock held."""

    def __init__(self, device_id: str, config: SimEcuConfig, world: SimWorld) -> None:
        self.device_id = device_id
        self.config = config
        self.faults = EcuFaults.from_config(config.faults)
        self._world = world
        self._rng = random.Random(self.faults.seed)  # noqa: S311 - seeded fault injection, not crypto
        self.state = EcuState.OFF
        self._since = 0.0
        self._boot_fails = False
        self._failure = ""
        self.power_ons = 0
        self.marginal_power_ons = 0
        self.boots = 0
        self.counter = 0
        self.heartbeats_sent = 0
        self.firmware = DEFAULT_FIRMWARE
        self._next_hb = 0.0
        channel = world.can_channels.get(config.can)
        self._bus: can.BusABC | None = (
            can.Bus(interface="virtual", channel=channel, receive_own_messages=False)
            if channel
            else None
        )

    def reseed(self, seed: int | None = None) -> None:
        """Restart the brown-out RNG (from `faults.seed` unless a seed is given)."""
        self._rng = random.Random(self.faults.seed if seed is None else seed)  # noqa: S311

    # ------------------------------------------------------------------ wiring
    def fed_by(self, psu: str, channel: str) -> bool:
        power = self.config.power
        if power.psu != psu or power.channel != channel:
            return False
        return self._world.relay_closed(power.relay)

    def draw(self, current_limit: float) -> float:
        """The current this ECU demands now (A)."""
        if self.state is EcuState.OFF:
            return 0.0
        if self.state is EcuState.RUNNING:
            if self.faults.overcurrent:
                return max(self.config.run_current_a, 1.2 * current_limit)
            return self.config.run_current_a
        return self.config.idle_current_a

    def supply_voltage(self) -> float:
        power = self.config.power
        if not self._world.relay_closed(power.relay):
            return 0.0
        voltage, _ = self._world.electrical(power.psu, power.channel)
        return voltage

    def powered(self) -> bool:
        rng = self.config.operating_voltage
        return rng.min <= self.supply_voltage() <= rng.max

    # ------------------------------------------------------------------ time
    def tick(self) -> None:
        now = self._world.clock.monotonic()
        powered = self.powered()
        if not powered:
            if self.state is not EcuState.OFF:
                log.info("sim ecu %s: power lost (%s)", self.device_id, self.state.value)
            self.state = EcuState.OFF
            self._drain_bus()
            return
        if self.state is EcuState.OFF:
            self._power_on(now)
        if self.state is EcuState.BOOTING and now - self._since >= self.config.boot_delay.seconds:
            self._finish_boot(now)
        if self.state is EcuState.RUNNING:
            self._heartbeat(now)
            self._serve_diagnostics()
        else:
            self._drain_bus()

    def _power_on(self, now: float) -> None:
        self.power_ons += 1
        self.state = EcuState.BOOTING
        self._since = now
        self._boot_fails = False
        self._failure = ""
        faults = self.faults
        if faults.no_boot:
            self._boot_fails, self._failure = True, "no_boot"
        threshold = faults.brownout_below_v
        if threshold is not None and self.supply_voltage() < threshold:
            self.marginal_power_ons += 1
            every = faults.brownout_fail_every
            by_count = every > 0 and self.marginal_power_ons % every == 0
            rate = faults.brownout_fail_rate
            by_chance = rate > 0 and self._rng.random() < rate
            if by_count or by_chance:
                self._boot_fails, self._failure = True, "brownout"
        self._console("SimECU bootloader")

    def _finish_boot(self, now: float) -> None:
        if self._boot_fails:
            self.state = EcuState.FAILED
            if self._failure == "brownout":
                self._console("BROWNOUT RESET")
            return
        self.firmware = self._read_firmware()
        self._console(f"BOOT fw={self.firmware}")
        self._console("INIT CAN 500k OK")
        self._console("APP RUNNING")
        self.state = EcuState.RUNNING
        self.boots += 1
        self._next_hb = self._since + self.config.boot_delay.seconds

    def _read_firmware(self) -> str:
        data_dir = self._world.data_dir
        if data_dir is None:
            return DEFAULT_FIRMWARE
        path = data_dir.joinpath(*FIRMWARE_FILE)
        try:
            text = path.read_text(encoding="utf-8").strip()
        except OSError:
            return DEFAULT_FIRMWARE
        return text or DEFAULT_FIRMWARE

    def _heartbeat(self, now: float) -> None:
        period = self.config.heartbeat_period.seconds
        sent = 0
        while self._next_hb <= now and sent < MAX_CATCH_UP_FRAMES:
            self._send(self.config.heartbeat_id, bytes([self.counter % 256, 1]))
            self.heartbeats_sent += 1
            if not self.faults.stuck_heartbeat:
                self.counter += 1
            self._next_hb += period if period > 0 else 1.0
            sent += 1
        if self._next_hb <= now:  # very long jump: skip ahead rather than flood the bus
            self._next_hb = now + period

    # ------------------------------------------------------------------ CAN
    def _send(self, can_id: int, data: bytes) -> None:
        if self._bus is None:
            return
        try:
            self._bus.send(can.Message(arbitration_id=can_id, data=data, is_extended_id=False))
        except can.CanError:
            log.warning("sim ecu %s: CAN send failed", self.device_id)

    def _drain_bus(self) -> None:
        if self._bus is None:
            return
        while self._bus.recv(timeout=0) is not None:
            pass

    def _serve_diagnostics(self) -> None:
        if self._bus is None:
            return
        while (msg := self._bus.recv(timeout=0)) is not None:
            if msg.arbitration_id != self.config.diag_request_id or len(msg.data) < 2:
                continue
            response = self.diag_response(bytes(msg.data))
            self._send(self.config.diag_response_id, response.ljust(8, bytes([_PAD])))

    def diag_response(self, request: bytes) -> bytes:
        """The single-frame UDS response to a single-frame request (unpadded)."""
        length = request[0] & 0x0F
        payload = request[1 : 1 + length]
        sid = payload[0] if payload else 0
        if sid == 0x10 and len(payload) >= 2:
            body = bytes([0x50, payload[1]])
        elif sid == 0x3E and len(payload) >= 2:
            body = bytes([0x7E, payload[1]])
        elif sid == 0x22 and payload[1:3] == b"\xf1\x89":
            body = bytes([0x62, 0xF1, 0x89, *parse_version(self.firmware)])
        else:
            body = bytes([0x7F, sid, 0x11])
        return bytes([len(body)]) + body

    def _console(self, line: str) -> None:
        if self.config.serial is not None:
            self._world.console_write(self.config.serial, line)

    def close(self) -> None:
        if self._bus is not None:
            self._bus.shutdown()
            self._bus = None

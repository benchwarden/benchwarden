"""SimWorld: shared in-process physical state of the simulated bench (DRV-3, DRV-4).

The world holds the *physical truth* tests assert on (TEST_PLAN §2): PSU setpoints, output and
protection state, relay contacts, the ECU state and its serial console, the SN-B board and the
voltages a meter reads at its test points. The sim drivers in this package change it; the ECU
and board models react to it.

- **Time.** Nothing happens on its own: `tick()` advances the ECUs (boot, heartbeat,
  diagnostics) and boards (boot, UART commands) to `clock.monotonic()`. Tests use a FakeClock
  and call `tick()`; the server calls `start()`, which ticks every 10 ms on a background thread.
- **Electrical model** per PSU channel: with the output on, the load is the sum of the ECUs fed
  through a closed relay and the boards (`sim.sensor_node`) fed by the channel. If the load is
  within the current limit, the channel delivers the set voltage; otherwise it is in
  constant-current mode (current = limit, voltage drops proportionally, an ohmic load). OVP
  trips when the output is on and the set voltage is above the OVP level; OCP trips when the
  load demands more than the OCP level. A trip turns the output off and sets the trip flag.
- **Physical call log** (`calls`): every driver call that reaches the world, with its monotonic
  time, so tests can order it against the audit (INV-1, INV-2).
- **Fault knobs** per device (`set_fault`): `hang` (calls block until `release_hang()`), `timeout`
  (calls raise DRIVER_TIMEOUT), `wrong_identity`, `ovp_readback_mismatch` (volts added to the OVP
  read-back), `protection_off` (OVP/OCP keep their levels but are switched off: nothing trips and
  the read-back says so) and `bus_error` (CAN calls raise DRIVER_IO_ERROR). The ECU's own faults
  (`no_boot`, brown-out, `stuck_heartbeat`, `overcurrent`) are in its config and can be changed at
  runtime through `ecu(<id>).faults`.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from benchwarden.clock import Clock
from benchwarden.drivers.base import RelayState, driver_error
from benchwarden.errors import ExecCode

if TYPE_CHECKING:
    from benchwarden.config.bench import Bench, SimEcuConfig, SimSensorNodeConfig
    from benchwarden.config.loader import ProfileSet
    from benchwarden.config.profile import DeviceProfile
    from benchwarden.drivers.sim.ecu import SimEcu
    from benchwarden.drivers.sim.sensor_node import SimSensorNode

log = logging.getLogger(__name__)

HANG_MAX_S = 30.0  # a hung call returns by itself after this long (keeps tests from deadlocking)
TICK_PERIOD_S = 0.01
_EPS = 1e-9


@dataclass(frozen=True, slots=True)
class PhysicalCall:
    t_mono: float
    device: str
    method: str
    args: Mapping[str, Any]
    actuation: bool


@dataclass
class DeviceFaults:
    hang: bool = False
    timeout: bool = False
    wrong_identity: bool = False
    ovp_readback_mismatch: float = 0.0
    protection_off: bool = False
    bus_error: bool = False


FAULT_KNOBS = tuple(f.name for f in fields(DeviceFaults))


@dataclass
class PsuChannelState:
    voltage: float = 0.0
    current_limit: float = 0.0
    output: bool = False
    ovp: float | None = None
    ocp: float | None = None
    tripped: bool = False
    trip_reason: str | None = None


@dataclass(frozen=True, slots=True)
class PsuTruth:
    """What a PSU channel is physically doing right now."""

    voltage_set: float
    current_limit: float
    output: bool
    voltage: float  # at the terminals
    current: float
    ovp: float | None
    ocp: float | None
    tripped: bool
    trip_reason: str | None


@dataclass
class SimPsuModel:
    device_id: str
    voltage_max: float
    current_max: float
    has_ocp: bool
    channels: dict[str, PsuChannelState] = field(default_factory=dict)


@dataclass
class SimConsole:
    buffer: bytearray = field(default_factory=bytearray)
    written: list[bytes] = field(default_factory=list)  # what the bench wrote to the DUT


class _CanHooks:
    def __init__(self, world: SimWorld, device_id: str) -> None:
        self._world = world
        self._device = device_id

    def before(self, method: str, args: Mapping[str, Any], *, actuation: bool) -> None:
        self._world.before(self._device, method, dict(args), actuation=actuation)
        if self._world.faults(self._device).bus_error:
            raise driver_error(ExecCode.DRIVER_IO_ERROR, self._device, f"{method}: bus error.")


class SimWorld:
    """The simulated bench. Thread-safe: all state is guarded by one re-entrant lock."""

    def __init__(
        self, clock: Clock, data_dir: Path | None = None, bench_dir: Path | None = None
    ) -> None:
        self.clock = clock
        self.data_dir = data_dir
        self.bench_dir = bench_dir  # where the bench file's relative paths (an image) resolve
        self.lock = threading.RLock()
        self.console_changed = threading.Condition(self.lock)
        self._calls: list[PhysicalCall] = []
        self._faults: dict[str, DeviceFaults] = {}
        self._hang_release = threading.Event()
        self.psus: dict[str, SimPsuModel] = {}
        self.relays: dict[str, dict[str, RelayState]] = {}
        self.consoles: dict[str, SimConsole] = {}
        self.can_channels: dict[str, str] = {}
        self.ecus: dict[str, SimEcu] = {}
        self.boards: dict[str, SimSensorNode] = {}
        self.dmms: dict[str, tuple[str, ...]] = {}  # meter id -> declared points
        self._ticker: threading.Thread | None = None
        self._stop = threading.Event()

    # ------------------------------------------------------------------ building
    def add_psu(self, device_id: str, profile: DeviceProfile, channels: list[str]) -> None:
        with self.lock:
            caps = profile.native_protection
            model = SimPsuModel(
                device_id,
                profile.ratings.voltage_max,
                profile.ratings.current_max,
                caps.ocp,
            )
            for ch in channels:
                # Instrument defaults: protection at 110 % of the rating until programmed.
                model.channels[ch] = PsuChannelState(
                    ovp=round(profile.ratings.voltage_max * 1.1, 4) if caps.ovp else None,
                    ocp=round(profile.ratings.current_max * 1.1, 4) if caps.ocp else None,
                )
            self.psus[device_id] = model

    def add_relay_board(self, device_id: str, relays: list[str]) -> None:
        with self.lock:
            self.relays[device_id] = dict.fromkeys(relays, "open")  # coils off at power-up

    def add_console(self, device_id: str) -> None:
        with self.lock:
            self.consoles[device_id] = SimConsole()

    def add_can_channel(self, device_id: str, channel: str) -> None:
        with self.lock:
            self.can_channels[device_id] = channel

    def add_ecu(self, device_id: str, config: SimEcuConfig) -> SimEcu:
        from benchwarden.drivers.sim.ecu import SimEcu

        with self.lock:
            ecu = SimEcu(device_id, config, self)
            self.ecus[device_id] = ecu
            return ecu

    def add_sensor_node(self, device_id: str, config: SimSensorNodeConfig) -> SimSensorNode:
        from benchwarden.drivers.sim.sensor_node import SimSensorNode

        with self.lock:
            board = SimSensorNode(device_id, config, self)
            self.boards[device_id] = board
            return board

    def add_dmm(self, device_id: str, points: list[str]) -> None:
        with self.lock:
            self.dmms[device_id] = tuple(points)

    @classmethod
    def from_bench(
        cls,
        bench: Bench,
        profiles: ProfileSet,
        clock: Clock,
        data_dir: Path | None = None,
        *,
        can_channels: Mapping[str, str] | None = None,
        bench_dir: Path | None = None,
    ) -> SimWorld:
        """Build the world for every sim.* device of a bench.

        `can_channels` overrides virtual CAN channel names per device (tests use unique names
        so parallel benches never hear each other). `bench_dir` is where the bench file's
        relative paths (a firmware image) resolve.
        """
        world = cls(clock, data_dir, bench_dir)
        ecus: list[tuple[str, SimEcuConfig]] = []
        boards: list[tuple[str, SimSensorNodeConfig]] = []
        for device_id, device in bench.devices.items():
            if device.driver == "sim.psu":
                profile = profiles.get(device.profile)
                if profile is None:
                    raise ValueError(f"profile {device.profile!r} of {device_id} was not found")
                world.add_psu(device_id, profile, list(device.channels))
            elif device.driver == "sim.relay":
                world.add_relay_board(device_id, list(device.relays))
            elif device.driver == "sim.serial":
                world.add_console(device_id)
            elif device.driver == "sim.can":
                channel = device.connection.channel if device.connection else None
                override = (can_channels or {}).get(device_id)
                world.add_can_channel(device_id, override or channel or f"bw-sim-{device_id}")
            elif device.driver == "sim.dmm":
                world.add_dmm(device_id, list(device.points))
            elif device.driver == "sim.ecu":
                ecus.append((device_id, device.sim))
            elif device.driver == "sim.sensor_node":
                boards.append((device_id, device.sim))
        for device_id, config in ecus:  # after the devices they are wired to
            world.add_ecu(device_id, config)
        for device_id, board_config in boards:
            world.add_sensor_node(device_id, board_config)
        return world

    # ------------------------------------------------------------------ calls and faults
    @property
    def calls(self) -> list[PhysicalCall]:
        with self.lock:
            return list(self._calls)

    def actuations(self, device: str | None = None) -> list[PhysicalCall]:
        return [c for c in self.calls if c.actuation and (device is None or c.device == device)]

    def clear_calls(self) -> None:
        with self.lock:
            self._calls.clear()

    def faults(self, device: str) -> DeviceFaults:
        with self.lock:
            return self._faults.setdefault(device, DeviceFaults())

    def set_fault(self, device: str, **knobs: Any) -> None:
        """Set fault knobs for a device, e.g. `set_fault("psu1", timeout=True)`."""
        unknown = set(knobs) - set(FAULT_KNOBS)
        if unknown:
            raise ValueError(f"unknown fault knobs {sorted(unknown)}; known: {FAULT_KNOBS}")
        with self.lock:
            self._faults[device] = replace(self.faults(device), **knobs)
            if knobs.get("hang"):
                self._hang_release.clear()

    def clear_faults(self, device: str | None = None) -> None:
        with self.lock:
            if device is None:
                self._faults.clear()
            else:
                self._faults.pop(device, None)
        self._hang_release.set()

    def release_hang(self) -> None:
        """Let every call blocked by the `hang` knob return (and clear the knob)."""
        with self.lock:
            for f in self._faults.values():
                f.hang = False
        self._hang_release.set()

    def before(self, device: str, method: str, args: Mapping[str, Any], *, actuation: bool) -> None:
        """Record a physical call and apply the device's `hang` / `timeout` knobs.

        Called by every sim driver method before it touches the world (not under the lock, so a
        hung call never blocks other devices).
        """
        with self.lock:
            self._calls.append(
                PhysicalCall(self.clock.monotonic(), device, method, dict(args), actuation)
            )
            faults = self.faults(device)
            hang, timeout = faults.hang, faults.timeout
        if hang:
            self._hang_release.wait(HANG_MAX_S)
        if timeout:
            raise driver_error(ExecCode.DRIVER_TIMEOUT, device, f"{method} timed out (sim fault).")

    def can_hooks(self, device_id: str) -> _CanHooks:
        return _CanHooks(self, device_id)

    # ------------------------------------------------------------------ physics
    def psu_channel(self, device: str, channel: str) -> PsuChannelState:
        """The mutable state of a PSU channel (lock held by the caller)."""
        try:
            return self.psus[device].channels[channel]
        except KeyError:
            raise driver_error(
                ExecCode.DRIVER_PROTOCOL_ERROR, device, f"no channel {channel!r}."
            ) from None

    def _demand(self, device: str, channel: str, state: PsuChannelState) -> float:
        total = 0.0
        for ecu in self.ecus.values():
            if ecu.fed_by(device, channel):
                total += ecu.draw(state.current_limit)
        for board in self.boards.values():
            if board.fed_by(device, channel):
                total += board.draw(state.voltage)
        return total

    def electrical(self, device: str, channel: str) -> tuple[float, float]:
        """(voltage, current) at the terminals of a PSU channel right now."""
        with self.lock:
            state = self.psu_channel(device, channel)
            if not state.output:
                return 0.0, 0.0
            load = self._demand(device, channel, state)
            if load <= state.current_limit + _EPS:
                return state.voltage, load
            return state.voltage * state.current_limit / load, state.current_limit

    def check_protection(self) -> None:
        """Trip any PSU channel whose OVP or OCP condition holds (lock taken here)."""
        with self.lock:
            for device, model in self.psus.items():
                for channel, state in model.channels.items():
                    if not state.output:
                        continue
                    reason = None
                    if self.faults(device).protection_off:
                        continue  # levels are set, but the instrument's protection is off
                    if state.ovp is not None and state.voltage > state.ovp + _EPS:
                        reason = "ovp"
                    elif (
                        state.ocp is not None
                        and self._demand(device, channel, state) > state.ocp + _EPS
                    ):
                        reason = "ocp"
                    if reason:
                        state.output = False
                        state.tripped = True
                        state.trip_reason = reason
                        log.info("sim %s.%s: %s trip", device, channel, reason)

    def psu_truth(self, device: str, channel: str) -> PsuTruth:
        with self.lock:
            state = self.psu_channel(device, channel)
            voltage, current = self.electrical(device, channel)
            return PsuTruth(
                state.voltage,
                state.current_limit,
                state.output,
                voltage,
                current,
                state.ovp,
                state.ocp,
                state.tripped,
                state.trip_reason,
            )

    def relay(self, device: str, relay: str) -> RelayState:
        with self.lock:
            return self.relays[device][relay]

    def relay_closed(self, ref: str) -> bool:
        """`relays.K1` -> is that contact closed?"""
        device, _, relay = ref.partition(".")
        with self.lock:
            return self.relays.get(device, {}).get(relay) == "closed"

    def ecu(self, device_id: str) -> SimEcu:
        return self.ecus[device_id]

    def sensor_node(self, device_id: str) -> SimSensorNode:
        return self.boards[device_id]

    def dmm_dc_voltage(self, dmm: str, point: str) -> float:
        """The DC voltage a meter's probe sees at `point` (V): asked of the board it probes."""
        with self.lock:
            for board in self.boards.values():
                if board.config.dmm == dmm:
                    return board.test_point_voltage(point)
        raise driver_error(
            ExecCode.DRIVER_PROTOCOL_ERROR,
            dmm,
            f"test point {point!r} is not wired to anything in the simulator.",
        )

    # ------------------------------------------------------------------ console
    def console_write(self, device: str, text: str) -> None:
        """The DUT prints a line on its console (no-op if the console doesn't exist)."""
        with self.lock:
            console = self.consoles.get(device)
            if console is None:
                return
            console.buffer.extend((text + "\n").encode("utf-8"))
            self.console_changed.notify_all()

    def console_output(self, device: str, data: bytes) -> None:
        """Raw bytes the DUT's firmware sent on its console (emulated firmware, ADR-0029)."""
        with self.lock:
            console = self.consoles.get(device)
            if console is None:
                return
            console.buffer.extend(data)
            self.console_changed.notify_all()

    def console(self, device: str) -> SimConsole:
        with self.lock:
            return self.consoles[device]

    # ------------------------------------------------------------------ time
    def tick(self) -> None:
        """Advance every ECU and board to the clock's current time, then apply protection."""
        with self.lock:
            for ecu in self.ecus.values():
                ecu.tick()
            for board in self.boards.values():
                board.tick()
            self.check_protection()

    def start(self, period_s: float = TICK_PERIOD_S) -> None:
        """Tick on a background thread (real-time use). Idempotent."""
        if self._ticker is not None:
            return
        self._stop.clear()
        self._ticker = threading.Thread(
            target=self._tick_loop, args=(period_s,), name="sim-world", daemon=True
        )
        self._ticker.start()

    def _tick_loop(self, period_s: float) -> None:
        while not self._stop.wait(period_s):
            try:
                self.tick()
            except Exception:
                log.exception("sim world tick failed")

    def close(self) -> None:
        """Stop ticking and close the ECUs' CAN connections. Idempotent."""
        self._stop.set()
        if self._ticker is not None:
            self._ticker.join(timeout=1.0)
            self._ticker = None
        self._hang_release.set()
        for board in list(self.boards.values()):  # outside the lock: joins the UART relay thread
            board.close()
        with self.lock:
            for ecu in self.ecus.values():
                ecu.close()

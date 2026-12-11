"""Driver name to implementation registry (sim.psu, scpi.psu, can, ...).

`build_drivers()` turns a validated bench into one driver per device (plus the `actions` runner).
A device whose driver can't be built (missing extra, unreachable instrument) is reported in
`failures` instead of aborting the whole bench, so the caller can disable just that device
(ARCHITECTURE §8.5) and `doctor` can explain it. `sim.ecu` and `sim.sensor_node` are world
devices and get no driver.

Building a driver opens its connection but sends nothing that changes physical state.
"""

from __future__ import annotations

import importlib.util
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from benchwarden.clock import Clock, SystemClock
from benchwarden.config.bench import Bench
from benchwarden.config.loader import ProfileSet
from benchwarden.drivers.actions import DeclaredActions
from benchwarden.drivers.base import Driver, driver_error
from benchwarden.drivers.sim.world import SimWorld
from benchwarden.errors import ExecCode, ExecutionError

WORLD_DRIVERS = frozenset({"sim.ecu", "sim.sensor_node"})
SIM_DRIVERS = frozenset({"sim.psu", "sim.relay", "sim.can", "sim.serial", "sim.dmm"})

# driver -> (python module it needs, the pip extra that provides it)
_REQUIREMENTS: Mapping[str, tuple[str, str]] = {
    "scpi.psu": ("pyvisa", "visa"),
    "serial": ("serial", "serial"),
    "modbus.relay": ("pymodbus", "modbus"),
    "can": ("can", "core"),
    "sim.can": ("can", "core"),
}


@dataclass(frozen=True)
class DriverContext:
    """What a factory needs to build a driver."""

    bench: Bench
    profiles: ProfileSet
    bench_dir: Path
    data_dir: Path
    world: SimWorld | None = None
    clock: Clock = field(default_factory=SystemClock)
    visa_backend: str | None = None  # overrides the bench's backend (tests: "<file>@sim")


Factory = Callable[[str, Any, DriverContext], Driver]


def driver_unavailable(driver: str) -> str | None:
    """Why a driver can't be used in this installation (a missing extra), or None."""
    need = _REQUIREMENTS.get(driver)
    if need is None:
        return None
    module, extra = need
    if importlib.util.find_spec(module) is None:
        return (
            f"the {driver} driver needs the '{module}' package (pip install benchwarden[{extra}])"
        )
    return None


def _world(device_id: str, ctx: DriverContext) -> SimWorld:
    if ctx.world is None:
        raise driver_error(ExecCode.INTERNAL_ERROR, device_id, "a sim driver needs a SimWorld.")
    return ctx.world


def _sim_psu(device_id: str, device: Any, ctx: DriverContext) -> Driver:
    from benchwarden.drivers.sim.psu import SimPsu

    return SimPsu(device_id, _world(device_id, ctx))


def _sim_relay(device_id: str, device: Any, ctx: DriverContext) -> Driver:
    from benchwarden.drivers.sim.relay import SimRelayBoard

    return SimRelayBoard(device_id, _world(device_id, ctx))


def _sim_can(device_id: str, device: Any, ctx: DriverContext) -> Driver:
    from benchwarden.drivers.sim.can import make_sim_can

    return make_sim_can(device_id, _world(device_id, ctx))


def _sim_serial(device_id: str, device: Any, ctx: DriverContext) -> Driver:
    from benchwarden.drivers.sim.serial import SimSerialPort

    return SimSerialPort(device_id, _world(device_id, ctx))


def _sim_dmm(device_id: str, device: Any, ctx: DriverContext) -> Driver:
    from benchwarden.drivers.sim.dmm import SimDmm

    return SimDmm(device_id, _world(device_id, ctx), tuple(device.points))


def _scpi_psu(device_id: str, device: Any, ctx: DriverContext) -> Driver:
    from benchwarden.drivers.scpi_psu import ScpiPsu, VisaTransport

    profile = ctx.profiles.get(device.profile)
    if profile is None:
        raise driver_error(
            ExecCode.INTERNAL_ERROR, device_id, f"profile {device.profile!r} was not found."
        )
    conn = device.connection
    transport = VisaTransport.open(
        device_id,
        conn.resource,
        backend=ctx.visa_backend or conn.backend,
        timeout_s=conn.timeout.seconds,
    )
    return ScpiPsu(device_id, profile, transport, list(device.channels))


def _can(device_id: str, device: Any, ctx: DriverContext) -> Driver:
    from benchwarden.drivers.can_bus import CanBusDriver

    return CanBusDriver.open(device_id, device.connection)


def _serial(device_id: str, device: Any, ctx: DriverContext) -> Driver:
    from benchwarden.drivers.serial_port import SerialPortDriver

    return SerialPortDriver.open(device_id, device.connection)


def _modbus_relay(device_id: str, device: Any, ctx: DriverContext) -> Driver:
    from benchwarden.drivers.modbus_relay import ModbusRelayBoard

    return ModbusRelayBoard.open(device_id, device.connection, dict(device.relays))


REGISTRY: Mapping[str, Factory] = {
    "sim.psu": _sim_psu,
    "sim.relay": _sim_relay,
    "sim.can": _sim_can,
    "sim.serial": _sim_serial,
    "sim.dmm": _sim_dmm,
    "scpi.psu": _scpi_psu,
    "can": _can,
    "serial": _serial,
    "modbus.relay": _modbus_relay,
}


def build_driver(device_id: str, ctx: DriverContext) -> Driver:
    """Build (and connect) one device's driver. Raises ExecutionError if it can't."""
    device = ctx.bench.devices[device_id]
    reason = driver_unavailable(device.driver)
    if reason is not None:
        raise driver_error(ExecCode.DRIVER_IO_ERROR, device_id, reason + ".")
    factory = REGISTRY.get(device.driver)
    if factory is None:
        raise driver_error(
            ExecCode.INTERNAL_ERROR, device_id, f"no driver is registered for {device.driver!r}."
        )
    return factory(device_id, device, ctx)


@dataclass
class BuiltDrivers:
    drivers: dict[str, Driver]
    failures: dict[str, ExecutionError]

    def close(self) -> None:
        for driver in self.drivers.values():
            driver.close()


def build_drivers(ctx: DriverContext) -> BuiltDrivers:
    """A driver for every bench device (except world devices) plus `actions`."""
    built = BuiltDrivers({}, {})
    for device_id, device in ctx.bench.devices.items():
        if device.driver in WORLD_DRIVERS:
            continue
        try:
            built.drivers[device_id] = build_driver(device_id, ctx)
        except ExecutionError as exc:
            built.failures[device_id] = exc
    built.drivers["actions"] = DeclaredActions(
        ctx.bench.actions, bench_dir=ctx.bench_dir, data_dir=ctx.data_dir, clock=ctx.clock
    )
    return built


def needs_world(bench: Bench) -> bool:
    return any(d.driver in SIM_DRIVERS | WORLD_DRIVERS for d in bench.devices.values())

"""Simulated programmable power supply (sim.psu).

Answers `*IDN?` with `BenchWarden,SimPSU,SIM0001,0.1` (or `BenchWarden,OtherPSU,SIM9999,0.1` with
the `wrong_identity` knob). Setpoints above the profile ratings are refused like a real instrument
(`-222,Data out of range` -> DRIVER_PROTOCOL_ERROR). Enabling the output clears a protection trip,
then protection is re-checked at once. The OVP read-back adds the `ovp_readback_mismatch` knob.
"""

from __future__ import annotations

from typing import Any

from benchwarden.drivers.base import (
    Measurement,
    Protection,
    PsuCapabilities,
    PsuReadback,
    driver_error,
    unsupported,
)
from benchwarden.drivers.sim.world import SimWorld
from benchwarden.errors import ExecCode

IDENTITY = "BenchWarden,SimPSU,SIM0001,0.1"
WRONG_IDENTITY = "BenchWarden,OtherPSU,SIM9999,0.1"
_PROTECTION_HEADROOM = 1.2  # protection levels may be set up to 120 % of the rating


class SimPsu:
    """A PowerSupply backed by a SimWorld PSU model."""

    def __init__(self, device_id: str, world: SimWorld) -> None:
        self._id = device_id
        self._world = world
        model = world.psus[device_id]
        self._model = model
        self._caps = PsuCapabilities(
            channels=tuple(model.channels),
            identity=True,
            readback=True,
            ovp=any(ch.ovp is not None for ch in model.channels.values()),
            ocp=model.has_ocp,
            trip_query=True,
        )

    @property
    def device_id(self) -> str:
        return self._id

    @property
    def capabilities(self) -> PsuCapabilities:
        return self._caps

    def _before(self, method: str, actuation: bool, **args: Any) -> None:
        self._world.before(self._id, method, args, actuation=actuation)

    def _out_of_range(self, what: str, value: float, limit: float) -> None:
        if value < 0 or value > limit + 1e-9:
            raise driver_error(
                ExecCode.DRIVER_PROTOCOL_ERROR,
                self._id,
                f"-222,Data out of range: {what} {value:g} (instrument maximum {limit:g}).",
            )

    def identity(self, *, timeout: float) -> str:
        self._before("identity", False)
        return WRONG_IDENTITY if self._world.faults(self._id).wrong_identity else IDENTITY

    def set(self, channel: str, voltage: float, current_limit: float, *, timeout: float) -> None:
        self._before("set", True, channel=channel, voltage=voltage, current_limit=current_limit)
        with self._world.lock:
            state = self._world.psu_channel(self._id, channel)
            self._out_of_range("voltage", voltage, self._model.voltage_max)
            self._out_of_range("current", current_limit, self._model.current_max)
            state.voltage = voltage
            state.current_limit = current_limit
            self._world.check_protection()

    def output(self, channel: str, enabled: bool, *, timeout: float) -> None:
        self._before("output", True, channel=channel, enabled=enabled)
        with self._world.lock:
            state = self._world.psu_channel(self._id, channel)
            state.output = enabled
            if enabled:
                state.tripped = False
                state.trip_reason = None
            self._world.check_protection()

    def read_back(self, channel: str, *, timeout: float) -> PsuReadback:
        self._before("read_back", False, channel=channel)
        with self._world.lock:
            state = self._world.psu_channel(self._id, channel)
            return PsuReadback(state.voltage, state.current_limit, state.output)

    def measure(self, channel: str, *, timeout: float) -> Measurement:
        self._before("measure", False, channel=channel)
        voltage, current = self._world.electrical(self._id, channel)
        return Measurement(round(voltage, 4), round(current, 4))

    def set_protection(
        self, channel: str, *, ovp: float | None, ocp: float | None, timeout: float
    ) -> None:
        self._before("set_protection", True, channel=channel, ovp=ovp, ocp=ocp)
        if ocp is not None and not self._model.has_ocp:
            raise unsupported(self._id, "OCP")
        with self._world.lock:
            state = self._world.psu_channel(self._id, channel)
            if ovp is not None:
                self._out_of_range("OVP", ovp, self._model.voltage_max * _PROTECTION_HEADROOM)
                state.ovp = ovp
            if ocp is not None:
                self._out_of_range("OCP", ocp, self._model.current_max * _PROTECTION_HEADROOM)
                state.ocp = ocp
            self._world.check_protection()

    def get_protection(self, channel: str, *, timeout: float) -> Protection:
        self._before("get_protection", False, channel=channel)
        faults = self._world.faults(self._id)
        with self._world.lock:
            state = self._world.psu_channel(self._id, channel)
            ovp = None if state.ovp is None else round(state.ovp + faults.ovp_readback_mismatch, 4)
            on = not faults.protection_off
            return Protection(ovp, state.ocp, ovp_enabled=on, ocp_enabled=on)

    def protection_tripped(self, channel: str, *, timeout: float) -> bool | None:
        self._before("protection_tripped", False, channel=channel)
        with self._world.lock:
            return self._world.psu_channel(self._id, channel).tripped

    def close(self) -> None:
        """Nothing to release: the world outlives its drivers."""

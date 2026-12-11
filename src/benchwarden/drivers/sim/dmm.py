"""Simulated multimeter with a scanner (sim.dmm, ADR-0025).

`measure(point, "dc_voltage")` reads the DC voltage of a declared test point from the SimWorld:
the simulated board wired to this meter (`sim.sensor_node` with `dmm: <this id>`) answers it.
A point no board offers is a protocol error, never a made-up value. The reading is rounded to
0.1 mV, as a 5½-digit meter would show it. The meter never drives a point (high-impedance input),
so a call is recorded as a read, not an actuation.
"""

from __future__ import annotations

from benchwarden.drivers.base import (
    DmmCapabilities,
    DmmQuantity,
    DmmReading,
    driver_error,
    unsupported,
)
from benchwarden.drivers.sim.world import SimWorld
from benchwarden.errors import ExecCode

_UNITS = {"dc_voltage": "V"}


class SimDmm:
    """A Multimeter backed by the SimWorld."""

    def __init__(self, device_id: str, world: SimWorld, points: tuple[str, ...]) -> None:
        self._id = device_id
        self._world = world
        self._caps = DmmCapabilities(points=points)

    @property
    def device_id(self) -> str:
        return self._id

    @property
    def capabilities(self) -> DmmCapabilities:
        return self._caps

    def identity(self, *, timeout: float) -> str:
        raise unsupported(self._id, "identity")

    def measure(self, point: str, quantity: DmmQuantity, *, timeout: float) -> DmmReading:
        self._world.before(
            self._id, "measure", {"point": point, "quantity": quantity}, actuation=False
        )
        unit = _UNITS.get(quantity)
        if unit is None:
            raise unsupported(self._id, f"quantity {quantity!r}")
        if point not in self._caps.points:
            raise driver_error(
                ExecCode.DRIVER_PROTOCOL_ERROR, self._id, f"no scanner channel for {point!r}."
            )
        value = self._world.dmm_dc_voltage(self._id, point)
        return DmmReading(round(value, 4), unit)

    def close(self) -> None:
        """Nothing to release: the world outlives its drivers."""

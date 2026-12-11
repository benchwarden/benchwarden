"""Simulated relay board (sim.relay): N relays with read-back; all open at power-up."""

from __future__ import annotations

from benchwarden.drivers.base import RelayCapabilities, RelayState, driver_error, unsupported
from benchwarden.drivers.sim.world import SimWorld
from benchwarden.errors import ExecCode


class SimRelayBoard:
    """A RelayBoard backed by a SimWorld relay board."""

    def __init__(self, device_id: str, world: SimWorld) -> None:
        self._id = device_id
        self._world = world
        self._caps = RelayCapabilities(
            relays=tuple(world.relays[device_id]), identity=False, readback=True
        )

    @property
    def device_id(self) -> str:
        return self._id

    @property
    def capabilities(self) -> RelayCapabilities:
        return self._caps

    def identity(self, *, timeout: float) -> str:
        raise unsupported(self._id, "identity")

    def _check(self, relay: str) -> None:
        if relay not in self._caps.relays:
            raise driver_error(ExecCode.DRIVER_PROTOCOL_ERROR, self._id, f"no relay {relay!r}.")

    def set(self, relay: str, state: RelayState, *, timeout: float) -> None:
        self._world.before(self._id, "set", {"relay": relay, "state": state}, actuation=True)
        self._check(relay)
        if state not in ("open", "closed"):
            raise driver_error(ExecCode.DRIVER_PROTOCOL_ERROR, self._id, f"bad state {state!r}.")
        with self._world.lock:
            self._world.relays[self._id][relay] = state
            self._world.check_protection()

    def get(self, relay: str, *, timeout: float) -> RelayState | None:
        self._world.before(self._id, "get", {"relay": relay}, actuation=False)
        self._check(relay)
        return self._world.relay(self._id, relay)

    def close(self) -> None:
        """Nothing to release."""

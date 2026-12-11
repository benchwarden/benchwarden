"""Simulated CAN bus (sim.can): the generic CAN driver on python-can's virtual interface.

The sim ECU joins the same virtual channel. World hooks record every call in the physical call
log and apply the `bus_error` / `hang` / `timeout` knobs.
"""

from __future__ import annotations

import can

from benchwarden.drivers.can_bus import CanBusDriver
from benchwarden.drivers.sim.world import SimWorld


def make_sim_can(device_id: str, world: SimWorld) -> CanBusDriver:
    """A CanBusDriver on the device's virtual channel, hooked into the world."""
    channel = world.can_channels[device_id]
    bus = can.Bus(interface="virtual", channel=channel, receive_own_messages=False)
    # Read windows are real time (the wire is real even when the world runs on a fake clock).
    return CanBusDriver(device_id, bus, fd=True, hooks=world.can_hooks(device_id))

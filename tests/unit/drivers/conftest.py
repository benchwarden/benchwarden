"""Simulator fixtures: the reference sim bench with a FakeClock and a private CAN channel."""

from __future__ import annotations

import shutil
import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import can
import pytest

from benchwarden.clock import FakeClock
from benchwarden.config.loader import load_profiles
from benchwarden.drivers.can_bus import CanBusDriver
from benchwarden.drivers.sim.can import make_sim_can
from benchwarden.drivers.sim.psu import SimPsu
from benchwarden.drivers.sim.relay import SimRelayBoard
from benchwarden.drivers.sim.serial import SimSerialPort
from benchwarden.drivers.sim.world import SimWorld
from tests.sim_project import SIM, sim_bench

T0 = datetime(2026, 10, 2, 12, 0, tzinfo=UTC)
VISA_FILE = Path(__file__).resolve().parents[2] / "fixtures" / "visa" / "generic_psu.yaml"
TO = 1.0  # driver call timeout used in tests


@dataclass
class Sim:
    world: SimWorld
    clock: FakeClock
    data_dir: Path
    channel: str
    psu: SimPsu
    relays: SimRelayBoard
    serial: SimSerialPort
    can0: CanBusDriver

    def advance(self, seconds: float, step: float = 0.01) -> None:
        """Move the fake clock forward in small steps, ticking the world each time."""
        remaining = seconds
        while remaining > 1e-12:
            dt = min(step, remaining)
            self.clock.advance(dt)
            self.world.tick()
            remaining -= dt

    def power_up(self, voltage: float = 12.0, current: float = 2.0) -> None:
        self.relays.set("K1", "closed", timeout=TO)
        self.psu.set("ch1", voltage, current, timeout=TO)
        self.psu.output("ch1", True, timeout=TO)
        self.world.tick()

    def power_down(self) -> None:
        self.psu.output("ch1", False, timeout=TO)
        self.world.tick()

    def sniffer(self) -> can.BusABC:
        """A raw virtual bus on the sim channel (frames queue until read)."""
        return can.Bus(interface="virtual", channel=self.channel, receive_own_messages=False)


def drain(bus: can.BusABC) -> list[can.Message]:
    out = []
    while (msg := bus.recv(timeout=0)) is not None:
        out.append(msg)
    return out


@pytest.fixture
def sim(tmp_path: Path) -> Iterator[Sim]:
    clock = FakeClock(T0, mono=100.0)
    data_dir = tmp_path / ".benchwarden"
    channel = f"bw-test-{uuid.uuid4().hex[:8]}"
    world = SimWorld.from_bench(
        sim_bench(), load_profiles(SIM), clock, data_dir, can_channels={"can0": channel}
    )
    can0 = make_sim_can("can0", world)
    s = Sim(
        world,
        clock,
        data_dir,
        channel,
        SimPsu("psu1", world),
        SimRelayBoard("relays", world),
        SimSerialPort("dut_console", world),
        can0,
    )
    yield s
    can0.close()
    world.close()


class Ticker:
    """Advances a FakeClock and ticks the world from a thread (for real-time receives)."""

    def __init__(self, sim: Sim, step: float = 0.01, real_period: float = 0.002) -> None:
        self._sim = sim
        self._step = step
        self._period = real_period
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        # The fake clock follows the real time that passed (x step/period), not the number of
        # waits: Windows timers wake every ~15.6 ms, not every 2 ms.
        rate = self._step / self._period
        last = time.monotonic()
        while not self._stop.wait(self._period):
            now = time.monotonic()
            self._sim.clock.advance(min(now - last, 0.1) * rate)
            last = now
            self._sim.world.tick()

    def __enter__(self) -> Ticker:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._thread.join()


@pytest.fixture
def backend(tmp_path: Path) -> str:
    """A pyvisa-sim backend on a private copy of tests/fixtures/visa/generic_psu.yaml.

    pyvisa-sim keeps one device per definition file, so a shared file would leak instrument
    state (and unread replies) between tests.
    """
    path = tmp_path / "generic_psu.yaml"
    shutil.copy(VISA_FILE, path)
    return f"{path}@sim"

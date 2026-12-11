"""Driver registry: every bench driver name builds, failures are per device."""

from __future__ import annotations

import importlib.util
import uuid
from pathlib import Path
from typing import Any

import pytest

from benchwarden.clock import FakeClock
from benchwarden.config.bench import DEVICE_TYPE_BY_DRIVER, Bench
from benchwarden.config.loader import load_file, load_profiles
from benchwarden.drivers.base import CanBus, PowerSupply, RelayBoard, SerialPort
from benchwarden.drivers.registry import (
    REGISTRY,
    WORLD_DRIVERS,
    DriverContext,
    build_driver,
    build_drivers,
    driver_unavailable,
    needs_world,
)
from benchwarden.drivers.sim.world import SimWorld
from benchwarden.errors import ExecCode, ExecutionError
from tests.sim_project import ROOT, SIM, sim_bench

from .conftest import T0, TO


def test_every_bench_driver_has_a_factory() -> None:
    assert set(REGISTRY) | WORLD_DRIVERS == set(DEVICE_TYPE_BY_DRIVER)


def test_sim_bench_builds_every_device(tmp_path: Path) -> None:
    bench = sim_bench()
    clock = FakeClock(T0)
    world = SimWorld.from_bench(
        bench,
        load_profiles(SIM),
        clock,
        tmp_path,
        can_channels={"can0": f"bw-reg-{uuid.uuid4().hex[:6]}"},
    )
    assert needs_world(bench)
    ctx = DriverContext(bench, load_profiles(SIM), SIM, tmp_path, world, clock)
    built = build_drivers(ctx)
    try:
        assert built.failures == {}
        assert set(built.drivers) == {"psu1", "relays", "can0", "dut_console", "actions"}
        assert isinstance(built.drivers["psu1"], PowerSupply)
        assert isinstance(built.drivers["relays"], RelayBoard)
        assert isinstance(built.drivers["can0"], CanBus)
        assert isinstance(built.drivers["dut_console"], SerialPort)
        assert world.actuations() == []  # building touches nothing physical
    finally:
        built.close()
        world.close()


def real_bench(tmp_path: Path, **overrides: Any) -> Bench:
    data: dict[str, Any] = {
        "kind": "Bench",
        "version": 1,
        "name": "real",
        "devices": {
            "psu1": {
                "driver": "scpi.psu",
                "profile": "generic_scpi_psu",
                "connection": {"resource": "TCPIP0::localhost::inst0::INSTR"},
                "channels": {"ch1": {}},
            },
            "can0": {
                "driver": "can",
                "connection": {"interface": "virtual", "channel": f"bw-{uuid.uuid4().hex[:6]}"},
            },
            "uart": {"driver": "serial", "connection": {"port": "loop://"}},
            "relays": {
                "driver": "modbus.relay",
                "connection": {"transport": "tcp", "host": "127.0.0.1:1"},
                "relays": {"K1": {"safe": "open", "index": 0}},
            },
        },
        "safe_state": {
            "steps": [
                {
                    "op": "psu.output",
                    "device": "psu1",
                    "channel": "ch1",
                    "params": {"enabled": False},
                }
            ]
        },
    }
    data["devices"].update(overrides)
    return Bench.model_validate(data)


def test_real_drivers_build_and_failures_are_per_device(tmp_path: Path, backend: str) -> None:
    import logging

    logging.getLogger("pymodbus").setLevel(logging.CRITICAL)
    bench = real_bench(tmp_path)
    assert not needs_world(bench)
    ctx = DriverContext(bench, load_profiles(), tmp_path, tmp_path, visa_backend=backend)
    built = build_drivers(ctx)
    try:
        assert set(built.drivers) == {"psu1", "can0", "uart", "actions"}
        assert set(built.failures) == {"relays"}  # nothing listens on 127.0.0.1:1
        assert built.failures["relays"].code is ExecCode.DRIVER_IO_ERROR
        psu = built.drivers["psu1"]
        assert isinstance(psu, PowerSupply)
        assert psu.identity(timeout=TO) == "ACME,PSU-3000,SN1234,1.02"
    finally:
        built.close()


def test_sim_driver_without_a_world(tmp_path: Path) -> None:
    ctx = DriverContext(sim_bench(), load_profiles(SIM), SIM, tmp_path)
    with pytest.raises(ExecutionError, match="needs a SimWorld"):
        build_driver("psu1", ctx)


def test_scpi_with_a_missing_profile(tmp_path: Path) -> None:
    bench = real_bench(tmp_path)
    ctx = DriverContext(bench, load_profiles(tmp_path / "nowhere"), tmp_path, tmp_path)
    object.__setattr__(bench.devices["psu1"], "profile", "missing_profile")
    with pytest.raises(ExecutionError, match="profile 'missing_profile' was not found"):
        build_driver("psu1", ctx)


def test_missing_extra_is_reported(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    real = importlib.util.find_spec

    def fake(name: str, *args: Any) -> Any:
        return None if name == "pyvisa" else real(name, *args)

    monkeypatch.setattr(importlib.util, "find_spec", fake)
    reason = driver_unavailable("scpi.psu")
    assert reason == (
        "the scpi.psu driver needs the 'pyvisa' package (pip install benchwarden[visa])"
    )
    assert driver_unavailable("sim.psu") is None
    ctx = DriverContext(real_bench(tmp_path), load_profiles(), tmp_path, tmp_path)
    with pytest.raises(ExecutionError, match=r"benchwarden\[visa\]") as err:
        build_driver("psu1", ctx)
    assert err.value.code is ExecCode.DRIVER_IO_ERROR


def test_unregistered_driver(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import benchwarden.drivers.registry as registry

    monkeypatch.setattr(registry, "REGISTRY", {})
    ctx = DriverContext(real_bench(tmp_path), load_profiles(), tmp_path, tmp_path)
    with pytest.raises(ExecutionError, match="no driver is registered"):
        build_driver("uart", ctx)


def test_real_bench_template_loads() -> None:
    bench = load_file(ROOT / "examples" / "real-bench-template" / "bench.yaml", Bench).model
    assert not needs_world(bench)

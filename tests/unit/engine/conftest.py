"""Engine fixtures: the synthetic bus written once per session by python-can's writers."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

from benchwarden.engine import DbcSet, Frame, load_dbc_file

GENERATE = Path(__file__).parents[2] / "fixtures" / "engine" / "generate.py"


def _load_generator() -> ModuleType:
    spec = importlib.util.spec_from_file_location("bw_engine_generate", GENERATE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


gen = _load_generator()


def us(frames: list[Frame]) -> list[Frame]:
    """Frames with timestamps rounded to whole microseconds (python-can's BLF writer truncates
    to the nanosecond below)."""
    return [f._replace(timestamp_ns=round(f.timestamp_ns / 1000) * 1000) for f in frames]


@pytest.fixture(scope="session")
def bus_frames() -> list[Frame]:
    return gen.scenario()


@pytest.fixture(scope="session")
def bus_files(tmp_path_factory: pytest.TempPathFactory, bus_frames: list[Frame]) -> dict[str, Path]:
    d = tmp_path_factory.mktemp("bus")
    return {
        fmt: gen.write_trace(bus_frames, d / f"bus.{fmt}") for fmt in ("asc", "blf", "csv", "mf4")
    }


@pytest.fixture(scope="session")
def bus_dbcs() -> DbcSet:
    return DbcSet([load_dbc_file(gen.BUS_DBC), load_dbc_file(gen.J1939_DBC)])

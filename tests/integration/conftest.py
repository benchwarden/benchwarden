"""Integration fixtures: a copy of the sim bench project and a BenchRuntime on it."""

from __future__ import annotations

import shutil
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from benchwarden.clock import FakeClock
from benchwarden.config.bench import Bench
from benchwarden.config.loader import load_file, load_profiles
from benchwarden.drivers.sim.world import SimWorld
from benchwarden.services.bench import BenchRuntime
from tests.rig import T0
from tests.sim_project import SIM


def make_project(tmp_path: Path, edit: Callable[[str, str], tuple[str, str]] | None = None) -> Path:
    """Copy examples/sim-bench; `edit(bench_text, policy_text)` may change the YAML text."""
    project = tmp_path / "sim-bench"
    if not project.exists():
        shutil.copytree(SIM, project)
    if edit is not None:
        bench, policy = edit(
            (project / "bench.yaml").read_text(), (project / "policy.yaml").read_text()
        )
        (project / "bench.yaml").write_text(bench)
        (project / "policy.yaml").write_text(policy)
    return project


def start(
    project: Path,
    data_dir: Path,
    *,
    clock: Any = None,
    threads: bool = False,
    energized: bool = False,
    sleep: Callable[[float], None] | None = None,
) -> BenchRuntime:
    clock = clock or FakeClock(T0, mono=100.0)
    bench = load_file(project / "bench.yaml", Bench).model
    world = SimWorld.from_bench(
        bench,
        load_profiles(project),
        clock,
        data_dir,
        can_channels={"can0": f"bw-it-{uuid.uuid4().hex[:8]}"},
    )
    if energized:
        with world.lock:
            ch = world.psu_channel("psu1", "ch1")
            ch.voltage, ch.current_limit, ch.output = 12.0, 2.0, True
            world.relays["relays"]["K1"] = "closed"
    return BenchRuntime.start(
        project / "bench.yaml",
        project / "policy.yaml",
        data_dir,
        clock=clock,
        world=world,
        start_threads=threads,
        sleep=sleep if sleep is not None else (lambda s: None),
    )


@pytest.fixture
def project(tmp_path: Path) -> Path:
    return make_project(tmp_path)


@pytest.fixture
def runtime(project: Path, tmp_path: Path) -> Iterator[BenchRuntime]:
    rt = start(project, tmp_path / ".benchwarden")
    yield rt
    rt.shutdown()

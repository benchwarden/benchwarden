"""BenchRuntime.select_sim_variant: the board validator switches the simulated SN-B board to the
variant a revision declares (revisions/<label>/simulator.json). Simulated sensor node only."""

from __future__ import annotations

import json
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from benchwarden.core.store import PlanRow, RunRow
from benchwarden.errors import ReasonCode
from benchwarden.services.bench import BenchRuntime, ServiceError, StartupError
from tests.integration.conftest import T0, make_project, start

SNB = Path(__file__).resolve().parents[3] / "examples" / "sensor-node-bench"
WHO = "lab-admin"


@pytest.fixture
def rt(tmp_path: Path) -> Iterator[BenchRuntime]:
    project = tmp_path / "sensor-node-bench"
    shutil.copytree(SNB, project)
    runtime = start(project, tmp_path / "data")
    yield runtime
    runtime.shutdown()


def _add_run(rt: BenchRuntime, run_id: str, status: str) -> None:
    rt.store.add_plan(PlanRow("sha256:p", "p", "", {}, T0))
    rt.store.add_run(RunRow(run_id, "sha256:p", status, False, WHO, T0))


def _admin_records(rt: BenchRuntime) -> list[dict[str, Any]]:
    rt.audit.flush()
    lines = "".join(p.read_text() for p in sorted((rt.data_dir / "audit").glob("*.jsonl")))
    records = [json.loads(x) for x in lines.splitlines() if x.strip()]
    return [r for r in records if r["kind"] == "admin" and r["event"] == "sim_variant"]


def test_switches_the_simulated_board_and_audits_it(rt: BenchRuntime) -> None:
    assert rt.world is not None
    node = rt.world.sensor_node("snb")
    assert node.variant == "rev-b"
    assert rt.select_sim_variant(WHO, "rev-c") is True
    assert node.variant == "rev-c"
    [record] = _admin_records(rt)
    assert record["principal"] == WHO
    assert record["details"] == {"devices": ["snb"], "old": "rev-b", "new": "rev-c"}


def test_the_same_variant_is_a_no_op_and_not_audited(rt: BenchRuntime) -> None:
    assert rt.select_sim_variant(WHO, "rev-b") is False
    assert _admin_records(rt) == []


def test_no_op_without_a_simulated_sensor_node(tmp_path: Path) -> None:
    runtime = start(make_project(tmp_path), tmp_path / "data")
    try:
        assert runtime.select_sim_variant(WHO, "rev-c") is False
        assert _admin_records(runtime) == []
    finally:
        runtime.shutdown()


def test_unknown_variant_is_refused(rt: BenchRuntime) -> None:
    with pytest.raises(ServiceError) as exc:
        rt.select_sim_variant(WHO, "rev-z")
    assert exc.value.code is ReasonCode.INVALID_PARAMS


@pytest.mark.parametrize("status", ["validating", "pending_approval", "queued", "running"])
def test_refused_while_a_run_is_active(rt: BenchRuntime, status: str) -> None:
    _add_run(rt, "run_busy00000001", status)
    with pytest.raises(ServiceError) as exc:
        rt.select_sim_variant(WHO, "rev-c")
    assert exc.value.code is ReasonCode.NOT_ALLOWED  # HTTP 409 on the admin API
    assert rt.world is not None and rt.world.sensor_node("snb").variant == "rev-b"
    assert _admin_records(rt) == []
    assert rt.select_sim_variant(WHO, "rev-b") is False  # a no-op is never refused


def test_a_finished_run_does_not_block(rt: BenchRuntime) -> None:
    _add_run(rt, "run_done00000001", "completed")
    assert rt.select_sim_variant(WHO, "rev-c") is True


def test_a_run_that_slips_in_before_the_swap_aborts_it(
    rt: BenchRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run check is repeated under the world lock, just before the swap."""
    answers = iter([None, "run run_late0000001 is queued"])
    monkeypatch.setattr(BenchRuntime, "_active_run", lambda self: next(answers))
    with pytest.raises(ServiceError) as exc:
        rt.select_sim_variant(WHO, "rev-c")
    assert exc.value.code is ReasonCode.NOT_ALLOWED and "run_late0000001" in exc.value.message
    assert rt.world is not None and rt.world.sensor_node("snb").variant == "rev-b"
    rt.audit.flush()
    text = "".join(p.read_text() for p in (rt.data_dir / "audit").glob("*.jsonl"))
    events = [json.loads(x)["event"] for x in text.splitlines() if x.strip()]
    assert events[-2:] == ["sim_variant", "sim_variant_aborted"]


def test_start_with_a_sim_variant(tmp_path: Path) -> None:
    """`serve --sim-variant`: the board starts as that variant; the bench file is unchanged."""
    project = tmp_path / "sensor-node-bench"
    shutil.copytree(SNB, project)
    before = (project / "bench.yaml").read_bytes()
    runtime = BenchRuntime.start(
        project / "bench.yaml",
        project / "policy.yaml",
        tmp_path / "data",
        start_threads=False,
        sim_variant="rev-c",
    )
    try:
        assert runtime.world is not None
        assert runtime.world.sensor_node("snb").variant == "rev-c"
        assert runtime.bench.devices["snb"].sim.variant == "rev-c"  # type: ignore[union-attr]
        runtime.audit.flush()
        text = "".join(p.read_text() for p in (tmp_path / "data" / "audit").glob("*.jsonl"))
        start = next(json.loads(x) for x in text.splitlines() if '"event":"start"' in x)
        assert start["details"]["sim_variant"] == {"variant": "rev-c", "devices": ["snb"]}
        assert runtime.sim_variant_devices == ("snb",)
    finally:
        runtime.shutdown()
    assert (project / "bench.yaml").read_bytes() == before
    with pytest.raises(StartupError, match="rev-z"):
        BenchRuntime.start(
            project / "bench.yaml",
            project / "policy.yaml",
            tmp_path / "data2",
            start_threads=False,
            sim_variant="rev-z",
        )


def test_start_with_a_sim_variant_but_no_simulated_board(tmp_path: Path) -> None:
    """Nothing matches: no board is set and the start record says nothing about a variant."""
    project = make_project(tmp_path)
    runtime = BenchRuntime.start(
        project / "bench.yaml",
        project / "policy.yaml",
        tmp_path / "data",
        start_threads=False,
        sim_variant="rev-c",
    )
    try:
        assert runtime.sim_variant_devices == ()
        runtime.audit.flush()
        text = "".join(p.read_text() for p in (tmp_path / "data" / "audit").glob("*.jsonl"))
        start = next(json.loads(x) for x in text.splitlines() if '"event":"start"' in x)
        assert "sim_variant" not in start["details"]
    finally:
        runtime.shutdown()


def test_start_sets_a_callers_world_under_its_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`start()` sets the variant on a world the caller passes in, holding the world lock."""
    from benchwarden.clock import FakeClock
    from benchwarden.config.bench import Bench
    from benchwarden.config.loader import load_file, load_profiles
    from benchwarden.drivers.sim.sensor_node import SimSensorNode
    from benchwarden.drivers.sim.world import SimWorld

    held: list[bool] = []
    real = SimSensorNode.set_variant

    def spy(self: SimSensorNode, variant: str) -> None:
        held.append(self._world.lock._is_owned())  # type: ignore[attr-defined]
        real(self, variant)

    monkeypatch.setattr(SimSensorNode, "set_variant", spy)
    project = tmp_path / "sensor-node-bench"
    shutil.copytree(SNB, project)
    clock = FakeClock(T0, mono=100.0)
    bench = load_file(project / "bench.yaml", Bench).model
    world = SimWorld.from_bench(bench, load_profiles(project), clock, tmp_path / "data")
    runtime = BenchRuntime.start(
        project / "bench.yaml",
        project / "policy.yaml",
        tmp_path / "data",
        clock=clock,
        world=world,
        start_threads=False,
        sim_variant="rev-c",
    )
    try:
        assert held == [True]
        assert world.sensor_node("snb").variant == "rev-c"
    finally:
        runtime.shutdown()

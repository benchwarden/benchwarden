"""The sensor-node example bench end to end (ADR-0025): the reference plan on the simulated
SN-B board, in real time, through the run service, the executor and the audit.

The board has two assembly faults (a wrong UVLO resistor and a wrong LDO variant). The plan
must find them from measurements alone: REQ-PWR-03 and REQ-PWR-06 fail, and so does REQ-PWR-07,
whose 3.3 V rail is the same wrong LDO. Everything else passes.
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from benchwarden.clock import SystemClock
from benchwarden.config.bench import Bench
from benchwarden.config.loader import load_file, load_profiles
from benchwarden.core.audit import audit_files
from benchwarden.drivers.sim.sensor_node import BoardState
from benchwarden.drivers.sim.world import SimWorld
from benchwarden.services.admin import AdminService
from benchwarden.services.agent import AgentService
from benchwarden.services.bench import BenchRuntime

ROOT = Path(__file__).resolve().parents[2]
SNB = ROOT / "examples" / "sensor-node-bench"
PLAN = SNB / "plans" / "sn-b-validation.yaml"
AGENT = "claude-agent"
ADMIN = "lab-admin"


@pytest.fixture
def live(tmp_path: Path) -> Iterator[BenchRuntime]:
    project = tmp_path / "sensor-node-bench"
    shutil.copytree(SNB, project)
    clock = SystemClock()
    bench = load_file(project / "bench.yaml", Bench).model
    data_dir = tmp_path / "data"
    world = SimWorld.from_bench(bench, load_profiles(project), clock, data_dir)
    rt = BenchRuntime.start(
        project / "bench.yaml",
        project / "policy.yaml",
        data_dir,
        clock=clock,
        world=world,
        start_threads=True,
    )
    yield rt
    rt.shutdown()


def records(rt: BenchRuntime) -> list[dict[str, Any]]:
    rt.audit.flush()
    out: list[dict[str, Any]] = []
    for _, p in audit_files(rt.data_dir / "audit"):
        out += [json.loads(x) for x in p.read_bytes().split(b"\n") if x]
    return out


def test_reference_plan_finds_the_assembly_faults(live: BenchRuntime) -> None:
    rt = live
    started = rt.runs.start(AGENT, plan_yaml=PLAN.read_text(encoding="utf-8"), unattended=False)
    assert started["status"] == "pending_approval", started  # assisted: one human approval
    AdminService(rt).approve(ADMIN, started["approval_id"])
    run_id = started["run_id"]
    assert rt.runs.wait(run_id, 60.0) == "completed"

    cases = {c.name: c for c in rt.store.list_cases(run_id)}
    status = {name.split("#")[0]: c.status for name, c in cases.items()}
    assert status == {
        "setup": "passed",
        "req_boot_01": "passed",
        "req_pwr_02": "passed",
        "req_pwr_03": "failed",
        "req_sns_02": "passed",
        "req_pwr_04": "passed",
        "req_pwr_05": "passed",
        "req_sns_01": "passed",
        "req_pwr_06": "failed",
        "req_pwr_07": "failed",
        "teardown": "passed",
    }
    failure = {
        name.split("#")[0]: c.data["failure"] for name, c in cases.items() if "failure" in c.data
    }
    assert failure["req_pwr_03"]["code"] == "assert:ge"
    assert abs(failure["req_pwr_03"]["observed"] - 3.17) <= 0.005  # wrong LDO variant
    assert failure["req_pwr_06"]["observed"] == 0.0  # board off at 9.0 V (UVLO at 9.4 V)
    assert "TP_5V0" in failure["req_pwr_06"]["message"]
    assert abs(failure["req_pwr_07"]["observed"] - 3.17) <= 0.005  # 5 V rail fine, 3.3 V not
    assert "TP_3V3" in failure["req_pwr_07"]["message"]

    # every meter reading went through the executor and is in the audit
    reads = [
        r
        for r in records(rt)
        if r["kind"] == "decision" and (r.get("command") or {}).get("op") == "dmm.measure"
    ]
    assert len(reads) == 9
    assert {r["decision"]["outcome"] for r in reads} == {"allow"}
    assert {r["command"]["params"]["point"] for r in reads} == {"TP_VIN", "TP_5V0", "TP_3V3"}
    # physical truth after the final safe state: the board is unpowered
    assert rt.world is not None
    assert not rt.world.psu_truth("psu1", "ch1").output
    assert rt.world.sensor_node("snb").state is BoardState.OFF
    assert rt.world.sensor_node("snb").boots == 2  # power-up, then again on the way to 16 V


def test_agent_reads_and_denials(live: BenchRuntime) -> None:
    rt = live
    agent = AgentService(rt)
    measure = agent.dmm_measure(AGENT, "dmm1", "TP_VIN", "dc_voltage")
    assert measure.ok
    assert dict(measure.data) == {
        "point": "TP_VIN",
        "quantity": "dc_voltage",
        "value": 0.0,
        "unit": "V",
    }
    unknown = agent.dmm_measure(AGENT, "dmm1", "TP_CLK", "dc_voltage")
    assert not unknown.ok and unknown.error_code == "UNKNOWN_DEVICE"
    too_high = agent.psu_set(AGENT, "psu1", "ch1", 17.0, 0.25)
    assert too_high.error_code == "LIMIT_EXCEEDED"
    too_much = agent.psu_set(AGENT, "psu1", "ch1", 12.0, 0.3)
    assert too_much.error_code == "LIMIT_EXCEEDED"
    assert rt.world is not None
    assert rt.world.psu_truth("psu1", "ch1").voltage_set == 0.0  # never clamped, never applied
    # native protection was programmed for the example's limits before the first actuation
    assert agent.psu_set(AGENT, "psu1", "ch1", 12.0, 0.25).ok
    truth = rt.world.psu_truth("psu1", "ch1")
    assert (truth.ovp, truth.ocp) == (17.0, 0.3)

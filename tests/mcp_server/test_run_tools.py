"""Plan and run tools, run resources and run prompts over the in-memory client (MCP-2, MCP-7,
RUN-1, RUN-12, RUN-13). Real time, short plans, the scheduler thread runs them."""

from __future__ import annotations

import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest
from mcp import Client

from benchwarden.clock import SystemClock
from benchwarden.services.admin import AdminService
from benchwarden.services.bench import BenchRuntime
from tests.integration.conftest import make_project, start
from tests.mcp_server.helpers import ADMIN, OTHER, call, env, server_for, text, with_client

PLAN = """
kind: Plan
version: 1
name: mcp-runs
dut: {firmware: "1.0"}
unattended: true
deadline: 5m
capture:
  can: [can0]
setup:
  - relay.set: {device: relays, relay: K1, state: closed}
cases:
  - id: ok
    steps:
      - psu.measure: {device: psu1, channel: ch1, save_as: m}
      - assert: {var: m.voltage, lt: 100.0}
  - id: bad
    steps:
      - id: measure
        psu.measure: {device: psu1, channel: ch1, save_as: m}
      - id: high
        assert: {var: m.voltage, gt: 100.0}
teardown:
  - relay.set: {device: relays, relay: K1, state: open}
"""
FINAL = {"completed", "aborted", "deadline_exceeded", "error", "rejected"}


@pytest.fixture
def rt(tmp_path: Path) -> Iterator[BenchRuntime]:
    runtime = start(make_project(tmp_path), tmp_path / "data", clock=SystemClock(), threads=True)
    yield runtime
    runtime.shutdown()


def finished(rt: BenchRuntime, args: dict[str, Any] | None = None) -> str:
    """run_start through MCP, a human approves, wait until the run is final."""
    r = call(server_for(rt), "run_start", args or {"plan_yaml": PLAN})
    assert not r.is_error, text(r)
    d = env(r)["data"]
    assert d["status"] == "pending_approval"
    assert text(r) == f"OK run {d['run_id']} pending_approval, approval {d['approval_id']}"
    AdminService(rt).approve(ADMIN, d["approval_id"])
    assert rt.runs.wait(d["run_id"], 30) in FINAL
    return str(d["run_id"])


def test_plan_validate(rt: BenchRuntime) -> None:
    r = call(server_for(rt), "plan_validate", {"plan_file": "plans/startup-regression.yaml"})
    d = env(r)["data"]
    assert not r.is_error and d["valid"] and d["expanded"]["cases"] == 9
    assert text(r) == f"OK plan valid: 9 cases, {d['expanded']['steps']} steps"
    assert [a["step_ref"] for a in d["approvals_needed"]] == ["setup/flash"]
    bad = call(server_for(rt), "plan_validate", {"plan_yaml": "kind: Plan\nversion: 1\n"})
    assert not env(bad)["data"]["valid"] and env(bad)["data"]["errors"]
    both = call(server_for(rt), "plan_validate", {"plan_yaml": PLAN, "plan_file": "x.yaml"})
    assert both.is_error and env(both)["reasons"][0]["code"] == "INVALID_PARAMS"


def test_run_lifecycle_tools(rt: BenchRuntime) -> None:
    run_id = finished(rt)
    server = server_for(rt)

    async def body(c: Client) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for name, args in [
            ("status", ("run_status", {"run_id": run_id})),
            ("list", ("run_list", {"limit": 1})),
            ("summary", ("run_report", {"run_id": run_id})),
            ("markdown", ("run_report", {"run_id": run_id, "format": "markdown"})),
            ("groups", ("run_failures", {"run_id": run_id})),
            ("flat", ("run_failures", {"run_id": run_id, "group": False})),
            ("compare", ("run_compare", {"run_id": run_id})),
            ("unknown", ("run_status", {"run_id": "run_00000000"})),
        ]:
            out[name] = await c.call_tool(*args)
        return out

    r = with_client(server, body)
    status = env(r["status"])["data"]
    assert status["status"] == "completed" and status["counts"]["failed"] == 1
    assert text(r["status"]) == f"OK run {run_id} completed"
    assert env(r["list"])["data"]["runs"][0]["run_id"] == run_id
    summary = env(r["summary"])["data"]
    assert summary["counts"]["passed"] == 1
    assert summary["safety"]["limit_violations_reaching_hardware"] == 0
    assert summary["report_paths"] == [f"runs/{run_id}/report.{x}" for x in ("json", "md", "html")]
    assert env(r["markdown"])["data"]["text"].startswith("# Run report: mcp-runs")
    group = env(r["groups"])["data"]["groups"][0]
    assert group["cases"] == ["bad#1"] and group["first_failing_step"]["id"] == "high"
    assert env(r["flat"])["data"]["failures"][0]["classification"] == "assertion"
    assert r["compare"].is_error  # no earlier completed run of this plan
    assert "no earlier completed run" in text(r["compare"])
    assert r["unknown"].is_error and env(r["unknown"])["reasons"][0]["code"] == "INVALID_PARAMS"
    # a second run compares with the first
    second = finished(rt)
    diff = env(call(server_for(rt), "run_compare", {"run_id": second}))["data"]
    assert diff["baseline_run_id"] == run_id and diff["still_failing"] == ["bad#1"]


def test_admin_run_detail_lists_its_cases(rt: BenchRuntime) -> None:
    """The console's run detail (admin API only) adds the test cases in plan order, with the
    statuses the runner stored; setup and teardown are phases, not cases."""
    run_id = finished(rt)
    detail = AdminService(rt).run_status(ADMIN, run_id)
    assert detail["status"] == "completed"
    assert detail["cases"] == [
        {"idx": 1, "name": "ok#1", "status": "passed", "classification": None, "attempts": 1},
        {
            "idx": 2,
            "name": "bad#1",
            "status": "failed",
            "classification": "assertion",
            "attempts": 1,
        },
    ]
    stored = {c.name: c.status for c in rt.store.list_cases(run_id) if c.data.get("phase") is None}
    assert {c["name"]: c["status"] for c in detail["cases"]} == stored
    # the run's audit range, and the log's head, so the console can read the newest records
    first, last, head = detail["audit_seq_first"], detail["audit_seq_last"], detail["audit_head"]
    assert isinstance(first, int) and isinstance(last, int) and first < last <= head
    assert head == rt.audit.head[0]
    # the MCP run_status keeps its documented shape: no console fields
    mcp = env(call(server_for(rt), "run_status", {"run_id": run_id}))["data"]
    for key in ("cases", "audit_seq_first", "audit_seq_last", "audit_head"):
        assert key not in mcp, key


def test_run_abort_ownership(rt: BenchRuntime) -> None:
    """RUN-12: only the starter (or an admin through the admin API) may abort a run."""
    slow = PLAN.replace(
        "      - assert: {var: m.voltage, lt: 100.0}",
        "      - assert: {var: m.voltage, lt: 100.0}\n      - wait: {duration: 20s}",
    )
    d = env(call(server_for(rt), "run_start", {"plan_yaml": slow}))["data"]
    AdminService(rt).approve(ADMIN, d["approval_id"])
    deadline = time.monotonic() + 10
    while rt.runs.status(d["run_id"])["status"] != "running" and time.monotonic() < deadline:
        time.sleep(0.05)
    other = call(server_for(rt, OTHER), "run_abort", {"run_id": d["run_id"], "reason": "mine?"})
    assert other.is_error and env(other)["reasons"][0]["code"] == "ROLE_FORBIDS"
    mine = call(server_for(rt), "run_abort", {"run_id": d["run_id"], "reason": "enough"})
    assert not mine.is_error and env(mine)["data"]["status"] == "aborting"
    assert rt.runs.wait(d["run_id"], 30) == "aborted"


def test_run_resources_and_prompts(rt: BenchRuntime) -> None:
    run_id = finished(rt)
    trace = next(a.path for a in rt.store.list_artifacts(run_id=run_id) if a.path.endswith(".asc"))
    rel = trace.split("/artifacts/", 1)[1]

    async def body(c: Client) -> Any:
        report = await c.read_resource(f"benchwarden://runs/{run_id}/report")
        artifact = await c.read_resource(
            f"benchwarden://runs/{run_id}/artifacts/{quote(rel, safe='')}"
        )
        prompts = await c.list_prompts()
        overnight = await c.get_prompt(
            "overnight_regression", {"goal": "power-cycle at 9 and 12 V", "firmware": "4.2.1"}
        )
        triage = await c.get_prompt("triage_run", {"run_id": run_id})
        return report, artifact, prompts, overnight, triage

    report, artifact, prompts, overnight, triage = with_client(server_for(rt), body)
    assert report.contents[0].text.startswith("# Run report: mcp-runs")
    assert "date" in artifact.contents[0].text.lower()  # an ASC header
    assert {"overnight_regression", "triage_run"} <= {p.name for p in prompts.prompts}
    o = overnight.messages[0].content.text
    assert "power-cycle at 9 and 12 V" in o and "4.2.1" in o
    assert "plan_validate" in o and "matrix" in o  # the compact plan-format summary
    assert run_id in triage.messages[0].content.text


def test_run_start_reports_rejections(rt: BenchRuntime) -> None:
    over = PLAN.replace(
        "      - assert: {var: m.voltage, lt: 100.0}",
        "      - psu.set: {device: psu1, channel: ch1, voltage: 24.0, current_limit: 1.0}",
    )
    r = call(server_for(rt), "run_start", {"plan_yaml": over})
    d = env(r)["data"]
    assert d["status"] == "rejected" and d["approval_id"] is None
    assert text(r).startswith(f"OK run {d['run_id']} rejected")  # a valid outcome, not an error


def test_plans_over_256_kib_are_refused(rt: BenchRuntime) -> None:
    """SEC-4: the plan YAML size limit, at the tool boundary and in the service."""
    big = PLAN + "#" + "x" * (256 * 1024)
    r = call(server_for(rt), "plan_validate", {"plan_yaml": big})
    assert r.is_error and "at most 262144 characters" in text(r)  # refused before the service
    just_over = PLAN + "#" + "x" * (256 * 1024 - len(PLAN))
    from benchwarden.services.runs import RunError

    with pytest.raises(RunError, match="larger than 256 KiB"):
        rt.runs.validate("claude-agent", plan_yaml=just_over)

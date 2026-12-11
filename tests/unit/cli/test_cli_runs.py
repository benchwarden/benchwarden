"""Run commands (CLI-1, RPT-1, RPT-3): runs list/show/abort, report (live and offline), stats."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from benchwarden.cli.main import app
from benchwarden.services.admin import AdminService
from benchwarden.services.bench import BenchRuntime
from tests.integration.conftest import make_project, start
from tests.mcp_server.test_run_tools import PLAN
from tests.unit.cli.test_cli_admin import Live, live  # noqa: F401 - the fixture

runner = CliRunner()


def one_run(rt: BenchRuntime) -> str:
    """A finished run (FakeClock, executed on this thread)."""
    r = rt.runs.start("claude-agent", plan_yaml=PLAN)
    AdminService(rt).approve("lab-admin", r["approval_id"])
    assert rt.runs.run_now(r["run_id"]).value == "completed"
    return str(r["run_id"])


def test_runs_list_show_and_report_live(live: Live) -> None:  # noqa: F811
    run_id = one_run(live.rt)
    listed = live.json("runs", "list")
    assert listed["runs"][0]["run_id"] == run_id and listed["runs"][0]["plan_name"] == "mcp-runs"
    assert listed["runs"][0]["counts"]["failed"] == 1
    text = live.run("runs", "list").stdout
    assert run_id in text and "completed" in text
    shown = live.json("runs", "show", run_id)
    assert [c["name"] for c in shown["cases"]] == ["setup", "ok#1", "bad#1", "teardown"]
    assert "assertion" in live.run("runs", "show", run_id).stdout
    missing = live.run("runs", "show", "run_00000000")
    assert missing.exit_code == 1 and "no run run_00000000" in missing.stderr
    (live.data / "runs" / run_id / "report.md").unlink()
    summary = live.json("report", run_id)  # the server regenerates the files
    assert summary["counts"]["failed"] == 1
    assert summary["safety"]["limit_violations_reaching_hardware"] == 0
    assert (live.data / "runs" / run_id / "report.md").is_file()
    out = live.run("report", run_id).stdout
    assert "limit violations reaching hardware: 0" in out and "report.html" in out


def test_runs_abort_through_the_admin_api(live: Live) -> None:  # noqa: F811
    r = live.rt.runs.start("claude-agent", plan_yaml=PLAN)
    AdminService(live.rt).approve("lab-admin", r["approval_id"])
    queued = live.json("runs", "abort", r["run_id"], "--reason", "not tonight")
    assert queued["status"] == "aborted"  # a queued run ends at once
    assert live.rt.store.get_run(r["run_id"]).status == "aborted"  # type: ignore[union-attr]
    again = live.json("runs", "abort", r["run_id"])  # idempotent: the final status
    assert again["status"] == "aborted"


def test_offline_commands(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    data = tmp_path / "data"
    rt = start(project, data)
    run_id = one_run(rt)
    rt.shutdown()
    base = ["--data-dir", str(data)]
    listed = runner.invoke(app, [*base, "--json", "runs", "list"])
    assert listed.exit_code == 0 and json.loads(listed.stdout)["runs"][0]["run_id"] == run_id
    (data / "runs" / run_id / "report.json").unlink()
    rep = runner.invoke(
        app, [*base, "--json", "report", run_id, "--bench", str(project / "bench.yaml")]
    )
    assert rep.exit_code == 0, rep.output
    assert json.loads(rep.stdout)["counts"]["passed"] == 1
    report = json.loads((data / "runs" / run_id / "report.json").read_text())
    assert report["bench"]["name"] == "sim-ecu-bench" and report["audit"]["chain_head"]
    gone = runner.invoke(app, [*base, "runs", "abort", run_id])
    assert gone.exit_code == 4 and "No server is running" in gone.stderr
    st = runner.invoke(app, [*base, "--json", "stats", "--policy", str(project / "policy.yaml")])
    assert st.exit_code == 0, st.output
    s = json.loads(st.stdout)
    assert s["runs_completed"] == 1 and s["runs_by_status"] == {"completed": 1}
    assert "nights_and_weekends" in s["window_hours"]
    week = runner.invoke(app, [*base, "stats", "--week", "--policy", str(project / "policy.yaml")])
    assert week.exit_code == 0 and "run hours" in week.stdout
    bad = runner.invoke(app, [*base, "stats", "--policy", str(tmp_path / "nope.yaml")])
    assert bad.exit_code == 2
    empty = runner.invoke(app, ["--data-dir", str(tmp_path / "empty"), "runs", "list"])
    assert empty.exit_code == 1 and "no state.db" in empty.stderr

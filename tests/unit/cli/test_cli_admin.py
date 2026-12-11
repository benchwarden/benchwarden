"""Admin CLI commands against a live in-process server (CLI-1, CLI-5, APR-5, SEC-1).

The server runs in a thread (uvicorn on a free port) with the sim bench; the commands find it
through `run/server.json` like they would a real `benchwarden serve`.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from typer.testing import CliRunner

from benchwarden.cli.main import app
from benchwarden.serve import Uvicorn, bind_socket, build_http_app, write_server_info
from benchwarden.services.bench import BenchRuntime
from tests.integration.conftest import make_project, start

runner = CliRunner()


class Live:
    def __init__(self, rt: BenchRuntime, data: Path) -> None:
        self.rt = rt
        self.data = data

    def run(self, *args: str) -> Any:
        return runner.invoke(app, ["--data-dir", str(self.data), *args])

    def json(self, *args: str) -> Any:
        result = self.run("--json", *args)
        assert result.exit_code == 0, result.output
        return json.loads(result.stdout)


@pytest.fixture
def live(tmp_path: Path) -> Iterator[Live]:
    data = tmp_path / "data"
    rt = start(make_project(tmp_path), data)
    sock = bind_socket("127.0.0.1", 0)
    port = sock.getsockname()[1]
    server = Uvicorn(
        uvicorn.Config(build_http_app(rt, "127.0.0.1", port), log_config=None, access_log=False)
    )
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    write_server_info(data, {"pid": 0, "admin_url": f"http://127.0.0.1:{port}/admin"})
    try:
        yield Live(rt, data)
    finally:
        server.should_exit = True
        thread.join(10)
        rt.shutdown()


def test_status(live: Live) -> None:
    result = live.run("status")
    assert result.exit_code == 0 and "sim-ecu-bench: NORMAL" in result.stdout
    assert live.json("status")["safety_state"] == "NORMAL"


def test_approvals_round_trip(live: Live) -> None:
    approval = live.rt.relay_set("stdio-agent", "relays", "K4", "closed").approval_id
    assert approval is not None
    assert approval in live.run("approvals", "list").stdout
    assert live.json("approvals", "list")["items"][0]["approval_id"] == approval
    assert approval in live.run("approvals", "show", approval).stdout
    approved = live.run("approvals", "approve", approval, "--note", "checked")
    assert approved.exit_code == 0 and "Approved" in approved.stdout
    other = live.rt.relay_set("stdio-agent", "relays", "K4", "closed").approval_id
    # the first approval is approved, not yet used: a retry with it would run;
    # a second request reuses nothing, so deny it
    assert other is not None
    if other != approval:
        assert live.run("approvals", "deny", other).exit_code == 0
    assert live.run("approvals", "list", "--status", "approved").exit_code == 0
    missing = live.run("approvals", "approve", "apr_00000000")
    assert missing.exit_code == 1 and "no approval" in missing.output.lower()


def test_safety_mode_lock_and_policy(live: Live) -> None:
    assert "Safe state confirmed" in live.run("safe-state", "--reason", "test").stdout
    assert live.run("reset").exit_code == 3  # nothing to reset
    live.rt.bench_safe_state("stdio-agent", "e-stop")
    assert "NORMAL" in live.run("reset").stdout
    assert "The lock was free" in live.run("lock", "release").stdout
    assert live.rt.relay_set("stdio-agent", "relays", "K1", "closed").ok
    released = live.run("lock", "release")
    assert "Released the lock" in released.stdout and "WARNING" in released.stdout
    assert "assisted -> observe" in live.run("mode", "set", "observe").stdout
    assert live.run("mode", "set", "turbo").exit_code == 1
    assert "unchanged" in live.run("policy", "reload").stdout
    path = live.rt.policy_path
    path.write_text(path.read_text().replace("max: 14.5}", "max: 13.5}"))
    assert "Policy reloaded" in live.run("policy", "reload").stdout


def test_tokens(live: Live) -> None:
    created = live.json("token", "create", "--principal", "claude-agent", "--label", "ci")
    assert created["token"].startswith("bwt_")
    listed = live.run("token", "list")
    assert created["token_id"] in listed.stdout and created["token"] not in listed.stdout
    assert live.run("token", "revoke", created["token_id"]).exit_code == 0
    assert "already revoked" in live.run("token", "revoke", created["token_id"]).stdout
    assert created["token_id"] in live.run("token", "list", "--all").stdout
    assert live.run("token", "create", "--principal", "nobody").exit_code == 3


def test_refusals_and_bad_tokens(live: Live) -> None:
    bad = runner.invoke(app, ["--data-dir", str(live.data), "--token", "bwt_0_x", "status"])
    assert bad.exit_code == 3
    agent = live.json("token", "create", "--principal", "claude-agent")["token"]
    refused = runner.invoke(app, ["--data-dir", str(live.data), "--token", agent, "status"])
    assert refused.exit_code == 3 and "not a human admin" in refused.output


def test_no_server_and_no_token(tmp_path: Path) -> None:
    gone = runner.invoke(app, ["--data-dir", str(tmp_path), "--token", "t", "status"])
    assert gone.exit_code == 4 and "No server is running" in gone.output
    no_token = runner.invoke(app, ["--data-dir", str(tmp_path), "status"])
    assert no_token.exit_code == 1 and "No admin token" in no_token.output
    (tmp_path / "run").mkdir()
    (tmp_path / "run" / "server.json").write_text("{bad")
    broken = runner.invoke(app, ["--data-dir", str(tmp_path), "--token", "t", "status"])
    assert broken.exit_code == 4
    (tmp_path / "run" / "server.json").write_text("{}")
    assert (
        runner.invoke(app, ["--data-dir", str(tmp_path), "--token", "t", "status"]).exit_code == 4
    )
    (tmp_path / "run" / "server.json").write_text('{"admin_url": "http://127.0.0.1:9/admin"}')
    refused = runner.invoke(app, ["--data-dir", str(tmp_path), "--token", "t", "status"])
    assert refused.exit_code == 4 and "can't be reached" in refused.output


def test_offline_token_create(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    result = runner.invoke(
        app,
        [
            "--data-dir",
            str(tmp_path / "d"),
            "--json",
            "token",
            "create",
            "--principal",
            "claude-agent",
            "--policy",
            str(project / "policy.yaml"),
        ],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["token"].startswith("bwt_")
    bad = runner.invoke(
        app,
        [
            "--data-dir",
            str(tmp_path / "d"),
            "token",
            "create",
            "--principal",
            "nobody",
            "--policy",
            str(project / "policy.yaml"),
        ],
    )
    assert bad.exit_code == 1 and "not a principal" in bad.output

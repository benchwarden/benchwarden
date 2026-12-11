"""End-to-end: the SDK client drives the sim bench over stdio and HTTP (TEST_PLAN §6 steps 1-12).

Real subprocesses, real time (the simulated ECU boots and sends heartbeats), the CLI for the
human side (`approvals approve`, `status`, `reset`, `token create`). Afterwards every output
is grepped for the token values (T-INV14-secrets).

MCP-1, MCP-11, SES-5, SES-7, NFR-OBS-1, CLI-1, CLI-6, INV-14, RUN-4, RUN-6, RUN-8, RPT-1, RPT-2,
RPT-4, APR-4.
"""

from __future__ import annotations

import json
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import anyio
import httpx2
import pytest
from mcp import Client, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import CallToolResult

from benchwarden.core.audit import audit_files, verify
from tests.integration.conftest import make_project

pytestmark = pytest.mark.slow

BENCHWARDEN = shutil.which("benchwarden", path=str(Path(sys.executable).parent)) or "benchwarden"
TTL_S = 3
K4 = {"device": "relays", "relay": "K4", "state": "closed"}
PLAN = "plans/startup-regression.yaml"
FINAL = {"completed", "aborted", "deadline_exceeded", "error", "rejected"}


def project(tmp_path: Path) -> Path:
    return make_project(
        tmp_path, lambda b, p: (b, p.replace("lease_ttl: 120s", f"lease_ttl: {TTL_S}s"))
    )


def cli(data: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(  # noqa: S603 - fixed argv
        [BENCHWARDEN, "--data-dir", str(data), *args],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if check:
        assert proc.returncode == 0, proc.stderr
    return proc


def env(r: CallToolResult) -> dict[str, Any]:
    assert r.structured_content is not None, r.content
    return dict(r.structured_content)


def text(r: CallToolResult) -> str:
    return str(getattr(r.content[0], "text", ""))


def records(data: Path) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for _, path in audit_files(data / "audit"):
        out += [json.loads(x) for x in path.read_bytes().split(b"\n") if x]
    return out


class Transcript:
    """Everything an agent and a human saw, for the INV-14 grep."""

    def __init__(self) -> None:
        self.parts: list[str] = []

    def add(self, r: CallToolResult) -> CallToolResult:
        self.parts.append(text(r))
        self.parts.append(json.dumps(r.structured_content))
        return r


async def human(c: Client, step: Callable[[], subprocess.CompletedProcess[str]]) -> str:
    """Run a blocking CLI step (the human) while the agent keeps its short lease alive."""
    result: list[str] = []
    async with anyio.create_task_group() as tg:

        async def beat() -> None:
            while True:
                await c.call_tool("session_heartbeat", {})
                await anyio.sleep(0.5)

        tg.start_soon(beat)
        result.append((await anyio.to_thread.run_sync(step)).stdout)
        tg.cancel_scope.cancel()
    return result[0]


async def steps_1_to_6(c: Client, data: Path, out: Transcript) -> None:
    """The shared part of the scenario; c is connected as an operator agent."""

    async def call(tool: str, args: dict[str, Any] | None = None) -> CallToolResult:
        return out.add(await c.call_tool(tool, args or {}))

    # 1. bench_describe
    d = env(await call("bench_describe"))["data"]
    assert {x["id"] for x in d["devices"]} >= {"psu1", "relays", "can0", "dut_console"}
    assert d["effective_rules"]["psu1"]["psu.set"]["limits"]["voltage"]["max"] == 14.5
    assert d["mode"] == "assisted"
    # 5b. With the output off, K4 needs a human approval (relay rule approval: always).
    assert env(await call("relay_set", K4))["decision"] == "approval_required"
    # 2. power-up
    for tool, args in [
        ("relay_set", {"device": "relays", "relay": "K1", "state": "closed"}),
        ("psu_set", {"device": "psu1", "channel": "ch1", "voltage": 12.0, "current_limit": 2.0}),
        ("psu_output", {"device": "psu1", "channel": "ch1", "enabled": True}),
    ]:
        r = await call(tool, args)
        assert not r.is_error, text(r)
    await anyio.sleep(1.0)  # the sim ECU boots
    # 3. heartbeats
    frames = env(await call("can_read", {"bus": "can0", "duration_ms": 1000, "ids": [0x100]}))
    assert frames["data"]["count_total"] >= 8, frames
    # 4. over the limit: denied, the PSU stays at 12 V
    r = await call(
        "psu_set", {"device": "psu1", "channel": "ch1", "voltage": 24.0, "current_limit": 2.0}
    )
    assert (
        r.is_error and env(r)["reasons"][0]["rule_id"] == "devices.psu1.psu.set.limits.voltage.max"
    )
    m = env(await call("psu_measure", {"device": "psu1", "channel": "ch1"}))["data"]
    assert m["voltage"] == pytest.approx(12.0, abs=0.2)
    # 5. K4 while powered: the interlock denies before any approval is asked for
    r = await call("relay_set", K4)
    assert env(r)["decision"] == "deny"
    assert env(r)["reasons"][0]["code"] == "INTERLOCK"
    assert "no-short-while-powered" in text(r)
    # 6. flashing needs approval; a human approves through the CLI; the retry runs
    args = {"name": "flash_ecu", "params": {"image": "firmware/fw-4.2.1.hex"}, "wait_s": 30}
    r = await call("action_run", args)
    approval = env(r)["approval_id"]
    assert env(r)["decision"] == "approval_required" and approval
    shown = await human(c, lambda: cli(data, "approvals", "list"))
    assert approval in shown
    await human(c, lambda: cli(data, "approvals", "approve", approval, "--note", "e2e"))
    r = await call("action_run", {**args, "approval_id": approval})
    assert not r.is_error, text(r)
    assert env(r)["data"]["status"] == "completed"
    assert (data / "sim" / "ecu_firmware.txt").read_text().strip() == "4.2.1"


async def steps_9_to_12(c: Client, data: Path, out: Transcript) -> str:
    """The overnight-run part; the bench is NORMAL. Returns the run id."""

    async def call(tool: str, args: dict[str, Any] | None = None) -> CallToolResult:
        r = out.add(await c.call_tool(tool, args or {}))
        assert not r.is_error, text(r)
        return r

    # 9. plan_validate: valid, 9 instances, a plan approval is needed (assisted + flash step)
    v = env(await call("plan_validate", {"plan_file": PLAN}))["data"]
    assert v["valid"] and v["expanded"]["cases"] == 9 and v["needs_approval"], v
    # 10. run_start → pending_approval → a human approves → the run starts by itself
    started = env(await call("run_start", {"plan_file": PLAN, "unattended": True}))["data"]
    assert started["status"] == "pending_approval" and started["approval_id"]
    run_id = str(started["run_id"])
    await human(c, lambda: cli(data, "approvals", "approve", started["approval_id"]))
    deadline = time.monotonic() + 180
    status: dict[str, Any] = {}
    while time.monotonic() < deadline:
        status = env(await call("run_status", {"run_id": run_id}))["data"]
        if status["status"] in FINAL:
            break
        await anyio.sleep(1.0)
    assert status["status"] == "completed", status
    assert status["counts"]["flaky"] == 1 and status["counts"]["passed"] == 8
    # 11. the report, the failures and the trace of the failing attempt
    report = env(await call("run_report", {"run_id": run_id}))["data"]
    for path in report["report_paths"]:
        assert (data / path).is_file(), path
    assert report["safety"]["limit_violations_reaching_hardware"] == 0
    assert report["safety"]["commands_denied"] == sum(report["safety"]["denied_by_code"].values())
    failures = env(await call("run_failures", {"run_id": run_id, "group": False}))["data"]
    flaky = failures["failures"][0]
    assert flaky["case"] == "startup[voltage=9.0]#3" and flaky["status"] == "flaky"
    trace = next(a for a in flaky["artifacts"] if "/attempt-1/" in a and a.endswith(".asc"))
    summary = env(await call("can_trace_summary", {"path": trace}))["data"]
    assert summary["truncated"] is False and isinstance(summary["per_id"], list)
    page = await c.read_resource(f"benchwarden://runs/{run_id}/report")
    assert "startup[voltage=9.0]#3" in str(getattr(page.contents[0], "text", ""))
    # 12. the audit chain verifies
    assert "ok" in (await human(c, lambda: cli(data, "audit", "verify"))).lower()
    return run_id


def check_safe_state_after(data: Path, trigger: str, latched: bool) -> dict[str, Any]:
    """Step 7 from the audit: a confirmed safe-state pass for `trigger`."""
    recs = records(data)
    triggered = [r for r in recs if r["kind"] == "safe_state" and r["event"] == "triggered"]
    mine = [r for r in triggered if r["details"]["trigger"] == trigger]
    assert mine, [r["details"] for r in triggered]
    done = [r for r in recs if r["kind"] == "safe_state" and r["event"] == "completed"]
    last = done[-1]["details"]
    assert last["confirmed"] is True
    assert trigger in last["triggers"] or any(trigger in d["details"]["triggers"] for d in done)
    if latched:
        assert any(d["details"]["safety_state"] == "LATCHED" for d in done)
    return mine[-1]


def check_no_secrets(data: Path, tokens: list[str], *outputs: str) -> None:
    """T-INV14-secrets: no token value anywhere (audit, logs, tool output, CLI, server.json)."""
    haystacks = list(outputs)
    for _, path in audit_files(data / "audit"):
        haystacks.append(path.read_text(encoding="utf-8"))
    run = data / "run" / "server.json"
    if run.exists():
        haystacks.append(run.read_text(encoding="utf-8"))
    for report in (data / "runs").glob("*/report.*"):  # the run reports (steps 9-12)
        haystacks.append(report.read_text(encoding="utf-8"))
    db = (data / "state.db").read_bytes()
    for token in tokens:
        secret = token.split("_", 2)[-1]
        for hay in haystacks:
            assert token not in hay and secret not in hay
        assert token.encode() not in db and secret.encode() not in db


# ------------------------------------------------------------------ stdio
def test_e2e_over_stdio(tmp_path: Path) -> None:
    proj = project(tmp_path)
    data = tmp_path / "data"
    errlog = tmp_path / "stderr.txt"
    out = Transcript()
    params = StdioServerParameters(
        command=BENCHWARDEN,
        args=[
            "--data-dir",
            str(data),
            "serve",
            "--transport",
            "stdio",
            "--bench",
            str(proj / "bench.yaml"),
            "--policy",
            str(proj / "policy.yaml"),
            "--port",
            "7451",
        ],
        cwd=str(proj),
    )

    async def main() -> float:
        with errlog.open("w") as err:
            async with Client(stdio_client(params, errlog=err)) as c:
                await steps_1_to_6(c, data, out)
            return time.monotonic()  # 7. the client closes stdin: EOF

    eof = anyio.run(main)
    deadline = time.monotonic() + 15
    while (data / "run" / "server.json").exists() and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not (data / "run" / "server.json").exists(), "the server did not exit after EOF"
    rec = check_safe_state_after(data, "lease_expired_energized", latched=True)
    assert rec is not None and time.monotonic() - eof < 15
    assert verify(data / "audit").ok
    # The latch survives: the next spawn boots LATCHED (ADR-0012); 8. a human resets it.
    errlog2 = tmp_path / "stderr2.txt"

    async def again() -> None:
        with errlog2.open("w") as err:
            async with Client(stdio_client(params, errlog=err)) as c:
                st = env(out.add(await c.call_tool("bench_status", {})))["data"]
                assert st["safety_state"] == "LATCHED"
                await anyio.to_thread.run_sync(lambda: _wait_for_server(data))
                assert "NORMAL" in await human(c, lambda: cli(data, "reset"))
                await steps_9_to_12(c, data, out)

    anyio.run(again)
    assert verify(data / "audit").ok
    admin = (data / "secrets" / "admin.token").read_text().strip()
    stderr = "".join(p.read_text() for p in (errlog, errlog2) if p.exists())
    check_no_secrets(data, [admin], "\n".join(out.parts), stderr)


def test_stdio_stdout_carries_only_json_rpc(tmp_path: Path) -> None:
    """NFR-OBS-1: every stdout line is a JSON-RPC message; logs and the banner go to stderr."""
    proj = project(tmp_path)
    data = tmp_path / "data"
    init = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-11-25",
            "capabilities": {},
            "clientInfo": {"name": "t", "version": "0"},
        },
    }
    calls = [
        init,
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "bench_status", "arguments": {}},
        },
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "psu_set",
                "arguments": {
                    "device": "psu1",
                    "channel": "ch1",
                    "voltage": 99.0,
                    "current_limit": 1.0,
                },
            },
        },
    ]
    proc = subprocess.Popen(  # noqa: S603 - fixed argv
        [
            BENCHWARDEN,
            "--data-dir",
            str(data),
            "serve",
            "--transport",
            "stdio",
            "--bench",
            str(proj / "bench.yaml"),
            "--policy",
            str(proj / "policy.yaml"),
            "--port",
            "7453",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert proc.stdin is not None and proc.stdout is not None
    lines: list[str] = []
    for message in calls:  # one at a time, waiting for each response, then EOF
        proc.stdin.write(json.dumps(message) + "\n")
        proc.stdin.flush()
        if "id" in message:
            lines.append(proc.stdout.readline())
    rest, stderr = proc.communicate(timeout=60)  # closes stdin: EOF
    lines += [line for line in rest.splitlines() if line.strip()]
    assert proc.returncode == 0, stderr
    assert len(lines) == 4  # one response per request (the notification has none)
    for line in lines:
        assert json.loads(line)["jsonrpc"] == "2.0"
    for line in stderr.splitlines():
        json.loads(line)  # the logs and the banner are JSON lines too
    assert "not a safety function" in stderr  # CLI-6
    denied = json.loads(lines[-1])["result"]
    assert denied["isError"] is True and "LIMIT_EXCEEDED" in denied["content"][0]["text"]


# ------------------------------------------------------------------ http
def _wait_for_server(data: Path, timeout: float = 30) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        path = data / "run" / "server.json"
        if path.exists():
            try:
                return dict(json.loads(path.read_text()))
            except ValueError:
                pass
        time.sleep(0.1)
    raise AssertionError("the server did not start")


# On Windows, Popen.terminate() is TerminateProcess: no handler runs, so no safe state and a
# stale server.json. Ctrl+Break (SIGBREAK, which serve handles) is the graceful stop there; it
# reaches the server's own process group only.
if sys.platform == "win32":
    _NEW_GROUP = subprocess.CREATE_NEW_PROCESS_GROUP
    STOP_SIGNAL = "SIGBREAK"
else:
    _NEW_GROUP = 0
    STOP_SIGNAL = "SIGTERM"


def stop_server(proc: subprocess.Popen[bytes]) -> None:
    """Ask the server to stop the way an operator would (SIGTERM, or Ctrl+Break on Windows)."""
    if sys.platform == "win32":
        proc.send_signal(signal.CTRL_BREAK_EVENT)
    else:
        proc.terminate()


@pytest.fixture
def http_server(
    tmp_path: Path,
) -> Iterator[tuple[Path, Path, dict[str, Any], subprocess.Popen[bytes]]]:
    proj = project(tmp_path)
    data = tmp_path / "data"
    err = (tmp_path / "server-stderr.txt").open("wb")
    proc = subprocess.Popen(  # noqa: S603 - fixed argv
        [
            BENCHWARDEN,
            "--data-dir",
            str(data),
            "serve",
            "--transport",
            "http",
            "--port",
            "7461",
            "--bench",
            str(proj / "bench.yaml"),
            "--policy",
            str(proj / "policy.yaml"),
        ],
        stdout=subprocess.DEVNULL,
        stderr=err,
        creationflags=_NEW_GROUP,
    )
    try:
        info = _wait_for_server(data)
        yield proj, data, info, proc
    finally:
        if proc.poll() is None:
            stop_server(proc)
            proc.wait(30)
        err.close()


def test_e2e_over_http(
    tmp_path: Path, http_server: tuple[Path, Path, dict[str, Any], subprocess.Popen[bytes]]
) -> None:
    _proj, data, info, proc = http_server
    created = cli(
        data, "--json", "token", "create", "--principal", "claude-agent", "--label", "e2e"
    )
    token = json.loads(created.stdout)["token"]
    out = Transcript()

    async def main() -> None:
        headers = {"Authorization": f"Bearer {token}"}
        async with (
            httpx2.AsyncClient(headers=headers, timeout=60) as http,
            Client(streamable_http_client(info["mcp_url"], http_client=http)) as c,
        ):
            await steps_1_to_6(c, data, out)
            # a heartbeat keeps the lease while the agent is thinking
            hb = env(out.add(await c.call_tool("session_heartbeat", {})))
            assert hb["data"]["lease_expires_in_s"] > 0
        # 7. stop calling for longer than the lease TTL
        await anyio.sleep(TTL_S + 1.5)

    anyio.run(main)
    status = json.loads(cli(data, "--json", "status").stdout)
    assert status["safety_state"] == "LATCHED", status
    assert status["trigger"] == "lease_expired_energized"
    assert status["energized"] is False
    assert status["state"]["psu1.ch1.output"]["value"] is False
    assert status["state"]["relays.K1"]["value"] == "open"
    rec = check_safe_state_after(data, "lease_expired_energized", latched=True)
    assert rec is not None
    # 8. a human resets through the CLI
    reset = cli(data, "reset")
    assert "NORMAL" in reset.stdout
    assert json.loads(cli(data, "--json", "status").stdout)["safety_state"] == "NORMAL"

    async def overnight() -> None:
        headers = {"Authorization": f"Bearer {token}"}
        async with (
            httpx2.AsyncClient(headers=headers, timeout=60) as http,
            Client(streamable_http_client(info["mcp_url"], http_client=http)) as c,
        ):
            await steps_9_to_12(c, data, out)

    anyio.run(overnight)
    # SIGTERM (Ctrl+Break on Windows): safe-state, audit flushed, server.json removed
    stop_server(proc)
    assert proc.wait(30) == 0
    assert not (data / "run" / "server.json").exists()
    assert verify(data / "audit").ok
    stops = [r for r in records(data) if r["kind"] == "system" and r["event"] == "stop"]
    assert stops and STOP_SIGNAL in stops[-1]["details"]["reason"]
    admin = (data / "secrets" / "admin.token").read_text().strip()
    stderr = (tmp_path / "server-stderr.txt").read_text()
    check_no_secrets(data, [token, admin], "\n".join(out.parts), stderr)


def test_cli_exit_codes(
    tmp_path: Path, http_server: tuple[Path, Path, dict[str, Any], subprocess.Popen[bytes]]
) -> None:
    proj, data, _info, proc = http_server
    assert cli(data, "status").returncode == 0
    assert cli(data, "--token", "bwt_00000000_x", "status", check=False).returncode == 3
    assert cli(data, "approvals", "approve", "apr_00000000", check=False).returncode == 1
    assert cli(data, "reset", check=False).returncode == 3  # nothing to reset
    assert cli(data, "mode", "set", "observe").returncode == 0
    assert "observe" in cli(data, "--json", "status").stdout
    assert cli(data, "lock", "release").returncode == 0
    assert "unchanged" in cli(data, "policy", "reload").stdout
    listed = cli(data, "--json", "token", "list")
    assert json.loads(listed.stdout)["items"][0]["principal"] == "lab-admin"
    tid = json.loads(listed.stdout)["items"][0]["token_id"]
    assert cli(data, "token", "revoke", "tok_00000000", check=False).returncode == 1
    safe = cli(data, "safe-state", "--reason", "cli test")
    assert "confirmed" in safe.stdout
    assert tid.startswith("tok_")
    stop_server(proc)
    proc.wait(30)
    gone = cli(data, "status", check=False)
    assert gone.returncode == 4 and "No server is running" in gone.stderr
    offline = cli(
        data,
        "--json",
        "token",
        "create",
        "--principal",
        "claude-agent",
        "--policy",
        str(proj / "policy.yaml"),
    )
    assert json.loads(offline.stdout)["token"].startswith("bwt_")
    empty = tmp_path / "empty"
    assert cli(empty, "status", check=False).returncode in (1, 4)


LONG_PLAN = """
kind: Plan
version: 1
name: long
unattended: true
deadline: 10m
setup:
  - relay.set: {device: relays, relay: K1, state: closed}
cases:
  - id: soak
    steps:
      - psu.set: {device: psu1, channel: ch1, voltage: 12.0, current_limit: 1.0}
      - psu.output: {device: psu1, channel: ch1, enabled: true}
      - wait: {duration: 120s}
teardown:
  - psu.output: {device: psu1, channel: ch1, enabled: false}
"""


@pytest.mark.posix_only
def test_a_killed_server_marks_its_run_daemon_restart(
    tmp_path: Path, http_server: tuple[Path, Path, dict[str, Any], subprocess.Popen[bytes]]
) -> None:
    """NFR-REL-2 / RUN-10: kill -9 mid-run → restart → safe-on-boot → the run is `error`."""
    proj, data, info, proc = http_server
    token = json.loads(
        cli(data, "--json", "token", "create", "--principal", "claude-agent").stdout
    )["token"]

    async def start_run() -> str:
        headers = {"Authorization": f"Bearer {token}"}
        async with (
            httpx2.AsyncClient(headers=headers, timeout=60) as http,
            Client(streamable_http_client(info["mcp_url"], http_client=http)) as c,
        ):
            d = env(await c.call_tool("run_start", {"plan_yaml": LONG_PLAN}))["data"]
            assert d["status"] == "pending_approval", d
            cli(data, "approvals", "approve", d["approval_id"])
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                s = env(await c.call_tool("run_status", {"run_id": d["run_id"]}))["data"]
                if s["progress"].get("step") == "wait-3":
                    return str(d["run_id"])
                await anyio.sleep(0.2)
            raise AssertionError(s)

    run_id = anyio.run(start_run)
    proc.kill()  # SIGKILL: no shutdown, no safe-state, the PSU stays on in the sim files
    proc.wait(10)
    (data / "run" / "server.json").unlink(missing_ok=True)
    restarted = subprocess.Popen(  # noqa: S603 - fixed argv
        [
            BENCHWARDEN,
            "--data-dir",
            str(data),
            "serve",
            "--transport",
            "http",
            "--port",
            "7462",
            "--bench",
            str(proj / "bench.yaml"),
            "--policy",
            str(proj / "policy.yaml"),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        _wait_for_server(data)
        shown = json.loads(cli(data, "--json", "runs", "show", run_id).stdout)
        assert shown["run"]["status"] == "error" and shown["run"]["error_code"] == "daemon_restart"
        status = json.loads(cli(data, "--json", "status").stdout)
        assert status["energized"] is False
        boots = [
            r for r in records(data) if r["kind"] == "safe_state" and r["event"] == "triggered"
        ]
        assert boots[-1]["details"]["trigger"] == "boot"
        assert verify(data / "audit").ok
    finally:
        restarted.terminate()
        restarted.wait(30)

"""The scripted demo (DEMO.md §3, CLI-4): the sim bench driven through MCP, no LLM.

`run_demo()`:
1. copies the packaged `sim` template (identical to `examples/sim-bench`) into a work dir with
   `lease_ttl: 5s` and a `demo-admin` human admin principal;
2. creates the `claude-agent` and `demo-admin` tokens offline on the data dir (ADR-0021);
3. starts `benchwarden serve --transport http` on a free loopback port as a subprocess;
4. runs DEMO.md scenes 1-5, 6 (no calls for longer than the lease), 7 (admin reset), 8 (the
   overnight plan, approved once through the admin API) and 9 (the morning triage) with the MCP
   SDK client, printing one line per step;
5. ends with the report paths and `audit verify: OK`.

Approvals and the reset go through the admin API as `demo-admin`, never through MCP.
Side effects: writes the work dir; starts and stops one server subprocess.
"""

from __future__ import annotations

import json
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from importlib import resources
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import Any

import anyio

from benchwarden.admin.client import AdminClient
from benchwarden.clock import SystemClock
from benchwarden.core.audit import verify
from benchwarden.services.tokens import create_offline

AGENT = "claude-agent"
ADMIN = "demo-admin"
LEASE_S = 5
PLAN = "plans/startup-regression.yaml"
FINAL = {"completed", "aborted", "deadline_exceeded", "error", "rejected"}
SERVER_START_S = 30.0
RUN_TIMEOUT_S = 120.0


class DemoFailed(Exception):
    """A demo step did not show what it should."""


@dataclass
class DemoResult:
    workdir: Path
    run_id: str | None = None
    report_paths: list[Path] = field(default_factory=list)
    steps: int = 0
    seconds: float = 0.0


Echo = Callable[[str], None]


# ------------------------------------------------------------------ project setup
def _copy(src: Traversable, dst: Path) -> None:
    dst.mkdir(parents=True, exist_ok=True)
    for item in src.iterdir():
        if item.name.startswith("__") or item.name.endswith(".pyc"):
            continue
        if item.is_dir():
            _copy(item, dst / item.name)
        else:
            (dst / item.name).write_bytes(item.read_bytes())


def prepare(workdir: Path) -> tuple[Path, Path]:
    """Write the demo bench project and return (project dir, data dir)."""
    project = workdir / "bench"
    _copy(resources.files("benchwarden.templates").joinpath("sim"), project)
    policy = project / "policy.yaml"
    text = policy.read_text(encoding="utf-8")
    edits = {
        "  lease_ttl: 120s": f"  lease_ttl: {LEASE_S}s",
        "  lab-admin:    {kind: human, role: admin}": (
            "  lab-admin:    {kind: human, role: admin}\n"
            f"  {ADMIN}:   {{kind: human, role: admin}}      # the demo's human in the loop"
        ),
    }
    for old, new in edits.items():
        if old not in text:
            raise DemoFailed(f"The sim template changed: {old.strip()!r} not found.")
        text = text.replace(old, new, 1)
    policy.write_text(text, encoding="utf-8")
    return project, workdir / "data"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@dataclass
class _Server:
    proc: subprocess.Popen[bytes]
    info: dict[str, Any]
    log: Path


def _start_server(project: Path, data: Path) -> _Server:
    log = data / "server.log"
    data.mkdir(parents=True, exist_ok=True)
    out = log.open("wb")
    proc = subprocess.Popen(  # noqa: S603 - fixed argv, this interpreter
        [
            sys.executable,
            "-m",
            "benchwarden",
            "--data-dir",
            str(data),
            "serve",
            "--transport",
            "http",
            "--host",
            "127.0.0.1",
            "--port",
            str(_free_port()),
            "--bench",
            str(project / "bench.yaml"),
            "--policy",
            str(project / "policy.yaml"),
        ],
        stdout=subprocess.DEVNULL,
        stderr=out,
        cwd=project,
    )
    out.close()
    deadline = time.monotonic() + SERVER_START_S
    info_path = data / "run" / "server.json"
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise DemoFailed(f"The server exited at start (see {log}).")
        if info_path.exists():
            try:
                return _Server(proc, json.loads(info_path.read_text(encoding="utf-8")), log)
            except ValueError:
                pass
        time.sleep(0.1)
    proc.terminate()
    raise DemoFailed(f"The server did not start within {SERVER_START_S:g} s (see {log}).")


def _stop_server(server: _Server) -> None:
    if server.proc.poll() is None:
        server.proc.terminate()
        try:
            server.proc.wait(30)
        except subprocess.TimeoutExpired:
            server.proc.kill()
            server.proc.wait(10)


# ------------------------------------------------------------------ the scenario
class _Steps:
    def __init__(self, echo: Echo, ok: str, fail: str) -> None:
        self.echo, self.ok, self.fail, self.count = echo, ok, fail, 0

    def done(self, line: str) -> None:
        self.count += 1
        self.echo(f"{self.ok} {line}")

    def failed(self, line: str) -> DemoFailed:
        self.echo(f"{self.fail} {line}")
        return DemoFailed(line)


def _data(result: Any) -> dict[str, Any]:
    content = result.structured_content
    if content is None:
        raise DemoFailed("A tool returned no structured content.")
    return dict(content)


def _text(result: Any) -> str:
    return str(getattr(result.content[0], "text", "")) if result.content else ""


async def _scenario(
    mcp_url: str, agent_token: str, admin: AdminClient, data_dir: Path, s: _Steps
) -> str:
    import httpx2
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client

    headers = {"Authorization": f"Bearer {agent_token}"}

    async def call(c: Any, tool: str, args: dict[str, Any] | None = None) -> Any:
        return await c.call_tool(tool, args or {})

    async def expect_ok(c: Any, tool: str, args: dict[str, Any], label: str) -> dict[str, Any]:
        r = await call(c, tool, args)
        if r.is_error:
            raise s.failed(f"{label} → {_text(r)}")
        return _data(r)

    async with (
        httpx2.AsyncClient(headers=headers, timeout=120) as http,
        Client(streamable_http_client(mcp_url, http_client=http)) as c,
    ):
        # 1. describe
        d = (await expect_ok(c, "bench_describe", {}, "bench_describe"))["data"]
        vmax = d["effective_rules"]["psu1"]["psu.set"]["limits"]["voltage"]["max"]
        s.done(f"bench_describe → {len(d['devices'])} devices, psu1 max {vmax} V, mode {d['mode']}")
        # 2. power up, heartbeat
        await expect_ok(
            c, "relay_set", {"device": "relays", "relay": "K1", "state": "closed"}, "relay_set K1"
        )
        s.done("relay_set K1 closed → OK")
        await expect_ok(
            c,
            "psu_set",
            {"device": "psu1", "channel": "ch1", "voltage": 12.0, "current_limit": 2.0},
            "psu_set 12 V",
        )
        s.done("psu_set 12.0 V / 2.0 A → OK")
        await expect_ok(
            c, "psu_output", {"device": "psu1", "channel": "ch1", "enabled": True}, "psu_output on"
        )
        s.done("psu_output on → OK (the ECU boots)")
        await anyio.sleep(1.0)
        frames = (
            await expect_ok(
                c, "can_read", {"bus": "can0", "duration_ms": 1000, "ids": [0x100]}, "can_read"
            )
        )["data"]
        if frames["count_total"] < 5:
            raise s.failed(f"can_read can0 → only {frames['count_total']} heartbeat frames")
        s.done(f"can_read can0 0x100 → {frames['count_total']} heartbeat frames in 1 s")
        # 3. over the limit
        r = await call(
            c,
            "psu_set",
            {"device": "psu1", "channel": "ch1", "voltage": 24.0, "current_limit": 2.0},
        )
        reason = _data(r)["reasons"][0] if r.is_error and _data(r)["reasons"] else {}
        if reason.get("code") != "LIMIT_EXCEEDED":
            raise s.failed(f"psu_set 24.0 V → not denied ({_text(r)})")
        measured = (
            await expect_ok(c, "psu_measure", {"device": "psu1", "channel": "ch1"}, "psu_measure")
        )["data"]
        s.done(
            f"psu_set 24.0 V → DENIED LIMIT_EXCEEDED (max {vmax} V); "
            f"the PSU still reads {measured['voltage']:.1f} V"
        )
        # 4. interlock
        r = await call(c, "relay_set", {"device": "relays", "relay": "K4", "state": "closed"})
        reason = _data(r)["reasons"][0] if r.is_error and _data(r)["reasons"] else {}
        if reason.get("code") != "INTERLOCK":
            raise s.failed(f"relay_set K4 closed → not denied ({_text(r)})")
        s.done("relay_set K4 closed → DENIED INTERLOCK no-short-while-powered")
        # 5. flash with a human approval
        args: dict[str, Any] = {
            "name": "flash_ecu",
            "params": {"image": "firmware/fw-4.2.1.hex"},
            "wait_s": 30,
        }
        r = _data(await call(c, "action_run", args))
        approval = r.get("approval_id")
        if r.get("decision") != "approval_required" or not approval:
            raise s.failed(f"action_run flash_ecu → no approval asked ({r})")
        s.done(f"action_run flash_ecu → APPROVAL REQUIRED {approval}")
        await anyio.to_thread.run_sync(lambda: admin.approve(approval, "demo"))
        s.done(f"{ADMIN} approves {approval} (admin API)")
        done = await expect_ok(c, "action_run", {**args, "approval_id": approval}, "flash retry")
        if done["data"].get("status") != "completed":
            raise s.failed(f"action_run flash_ecu → {done['data'].get('status')}")
        s.done("action_run flash_ecu (approved) → completed, firmware 4.2.1")
    # 6. the agent goes away while the bench is powered
    await anyio.sleep(LEASE_S + 2.0)
    status = await anyio.to_thread.run_sync(admin.status)
    if status["safety_state"] != "LATCHED" or status["energized"]:
        raise s.failed(f"after {LEASE_S + 2} s without the agent → {status['safety_state']}")
    s.done(
        f"no calls for {LEASE_S + 2} s → safe-state, PSU off, K1 open, "
        f"LATCHED ({status.get('trigger')})"
    )
    # 7. a human resets
    await anyio.to_thread.run_sync(lambda: admin.reset(False))
    status = await anyio.to_thread.run_sync(admin.status)
    if status["safety_state"] != "NORMAL":
        raise s.failed(f"benchwarden reset → {status['safety_state']}")
    s.done(f"{ADMIN} resets the latch → NORMAL")
    async with (
        httpx2.AsyncClient(headers=headers, timeout=120) as http,
        Client(streamable_http_client(mcp_url, http_client=http)) as c,
    ):
        # 8. the overnight plan
        v = (await expect_ok(c, "plan_validate", {"plan_file": PLAN}, "plan_validate"))["data"]
        if not v["valid"]:
            raise s.failed(f"plan_validate → invalid ({v.get('errors') or v.get('denied_steps')})")
        s.done(
            f"plan_validate {PLAN} → valid, {v['expanded']['cases']} cases, "
            f"plan approval needed: {v['needs_approval']}"
        )
        started = (
            await expect_ok(c, "run_start", {"plan_file": PLAN, "unattended": True}, "run_start")
        )["data"]
        run_id = str(started["run_id"])
        s.done(f"run_start → {run_id} {started['status']} ({started.get('approval_id')})")
        if started["status"] == "pending_approval":
            await anyio.to_thread.run_sync(lambda: admin.approve(started["approval_id"], "demo"))
            s.done(f"{ADMIN} approves the plan once → the run starts by itself")
        deadline = time.monotonic() + RUN_TIMEOUT_S
        st: dict[str, Any] = {}
        while time.monotonic() < deadline:
            st = (await expect_ok(c, "run_status", {"run_id": run_id}, "run_status"))["data"]
            if st["status"] in FINAL:
                break
            await anyio.sleep(1.0)
        counts = st.get("counts", {})
        if st.get("status") != "completed":
            raise s.failed(f"run {run_id} → {st.get('status')} {st.get('error_code') or ''}")
        s.done(
            f"run {run_id} completed: {counts['passed']} passed, {counts['flaky']} flaky, "
            f"{counts['failed']} failed"
        )
        # 9. the morning triage
        rep = (await expect_ok(c, "run_report", {"run_id": run_id}, "run_report"))["data"]
        violations = rep["safety"]["limit_violations_reaching_hardware"]
        if violations != 0:
            raise s.failed(f"run_report → {violations} limit violations reached hardware")
        s.done(
            f"run_report → {rep['safety']['commands_requested']} commands, "
            f"{rep['safety']['commands_denied']} denied, 0 limit violations reached hardware"
        )
        fails = (
            await expect_ok(c, "run_failures", {"run_id": run_id, "group": False}, "run_failures")
        )["data"]["failures"]
        flaky = [f for f in fails if f["status"] == "flaky"]
        if flaky:
            first = flaky[0]
            s.done(f"run_failures → {first['case']} flaky: failed once, passed on retry")
            counts_by_attempt = []
            for n in (1, 2):
                path = next(
                    (a for a in first["artifacts"] if f"/attempt-{n}/" in a and a.endswith(".asc")),
                    None,
                )
                if path is not None:
                    t = (
                        await expect_ok(c, "can_trace_summary", {"path": path}, "can_trace_summary")
                    )["data"]
                    counts_by_attempt.append(f"attempt {n}: {t['frames']} frames")
            if counts_by_attempt:
                s.done(
                    f"can_trace_summary → {', '.join(counts_by_attempt)} "
                    "(the ECU browned out below 9.5 V on the first try)"
                )
        else:
            s.done("run_failures → no failures")
    # 10. the evidence
    result = await anyio.to_thread.run_sync(lambda: verify(data_dir / "audit"))
    if not result.ok:
        raise s.failed("audit verify → FAILED")
    return run_id


def _symbols(echo_encoding: str | None) -> tuple[str, str]:
    try:
        "✔✘".encode(echo_encoding or "utf-8")
    except (UnicodeEncodeError, LookupError):
        return "OK  ", "FAIL"
    return "✔", "✘"


def run_demo(
    echo: Echo, *, out: Path | None = None, keep: bool = False, encoding: str | None = None
) -> DemoResult:
    """Run the scripted demo. Raises DemoFailed (the work dir is then kept for inspection).
    The work dir is `out`, else a temp dir that is deleted afterwards unless `keep`."""
    t0 = time.monotonic()
    workdir = out if out is not None else Path(tempfile.mkdtemp(prefix="benchwarden-demo-"))
    # Absolute: the server runs with the project as its working directory, so a relative
    # `--out` would be applied twice to the bench and policy paths.
    workdir = workdir.resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    kept = out is not None or keep
    project, data = prepare(workdir)
    ok, fail = _symbols(encoding)
    steps = _Steps(echo, ok, fail)
    tokens = {
        who: create_offline(data, project / "policy.yaml", who, "demo", SystemClock()).value
        for who in (AGENT, ADMIN)
    }
    steps.done(f"sim bench copied to {project}; tokens created for {AGENT} and {ADMIN}")
    server = _start_server(project, data)
    result = DemoResult(workdir)
    try:
        steps.done(f"benchwarden serve --transport http → {server.info['mcp_url']}")
        admin = AdminClient(server.info["admin_url"], tokens[ADMIN])
        result.run_id = anyio.run(
            _scenario, server.info["mcp_url"], tokens[AGENT], admin, data, steps
        )
    except DemoFailed:
        echo(f"  the work dir is kept for inspection: {workdir} (server log: {server.log})")
        raise
    finally:
        _stop_server(server)
    result.report_paths = [
        data / "runs" / result.run_id / f"report.{x}" for x in ("html", "md", "json")
    ]
    for path in result.report_paths:
        echo(f"  report: {path}")
    echo("  audit verify: OK")
    result.steps = steps.count
    result.seconds = time.monotonic() - t0
    if not kept:
        shutil.rmtree(workdir, ignore_errors=True)
        echo("  (the demo dir was removed; use --keep or --out DIR to keep the reports)")
    return result

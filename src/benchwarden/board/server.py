"""Starting and stopping a local BenchWarden server, and its admin API.

The board validator never imports the bench runtime: it runs `benchwarden serve` as a
subprocess (this interpreter's own installation) and talks to it over MCP (HTTP) as an agent
principal, like any other agent. Approvals go through the admin API, which only `--auto-approve`
uses (demo only); otherwise a human runs the printed `benchwarden approvals approve` command.

Side effects: writes the data directory; starts and stops one server subprocess.
"""

from __future__ import annotations

import json
import shlex
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import yaml

START_TIMEOUT_S = 60.0


class ServerError(Exception):
    """The BenchWarden server could not be prepared, started or reached."""


def benchwarden_command() -> list[str]:
    """The argv prefix that runs the BenchWarden CLI: this interpreter's own installation, so the
    bench server is always the same version as the validator."""
    return [sys.executable, "-m", "benchwarden"]


def agent_principal(policy_path: Path) -> str:
    """The agent principal to run as: `claude-agent` if declared, else the first agent."""
    try:
        policy = yaml.safe_load(policy_path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ServerError(f"The policy {policy_path} can't be read ({exc}).") from None
    principals = (policy or {}).get("principals") or {}
    agents = [n for n, p in principals.items() if isinstance(p, dict) and p.get("kind") == "agent"]
    if not agents:
        raise ServerError(f"The policy {policy_path} declares no agent principal.")
    return "claude-agent" if "claude-agent" in agents else str(agents[0])


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class BenchServer(Protocol):
    """What the pipeline needs from a bench: an MCP URL, an agent token and, for the demo, a way
    to approve through the admin API. `Server` (a subprocess started here) and the console's
    in-process bench (`services.boards`) both provide it."""

    mcp_url: str
    data_dir: Path
    agent: str
    agent_token: str

    def approve_command(self, approval_id: str) -> str: ...

    def admin_approve(self, approval_id: str, note: str) -> None: ...

    def stop(self) -> None: ...


@dataclass
class Server:
    """A running BenchWarden server started by the validator."""

    cmd: list[str]
    data_dir: Path
    proc: subprocess.Popen[bytes]
    mcp_url: str
    admin_url: str
    log: Path
    agent: str
    agent_token: str

    def approve_command(self, approval_id: str) -> str:
        """The exact command a human runs to approve (shown on the console and in the report)."""
        argv = [*self.cmd, "--data-dir", str(self.data_dir), "approvals", "approve", approval_id]
        return shlex.join(argv)

    def admin_approve(self, approval_id: str, note: str) -> None:
        """Approve through the admin API with the bench's bootstrap admin token (demo only)."""
        token_path = self.data_dir / "secrets" / "admin.token"
        try:
            token = token_path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise ServerError(f"The admin token {token_path} can't be read ({exc}).") from None
        req = urllib.request.Request(  # noqa: S310 - loopback URL from server.json
            f"{self.admin_url.rstrip('/')}/approvals/{approval_id}/approve",
            data=json.dumps({"note": note}).encode("utf-8"),
            method="POST",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310
                resp.read()
        except (urllib.error.URLError, OSError) as exc:
            raise ServerError(f"The admin API refused the approval ({exc}).") from None

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(30)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(10)


def _create_token(cmd: list[str], data_dir: Path, policy: Path, principal: str) -> str:
    argv = [
        *cmd,
        "--data-dir",
        str(data_dir),
        "token",
        "create",
        "--principal",
        principal,
        "--label",
        "benchwarden board",
        "--policy",
        str(policy),
        "--json",
    ]
    out = subprocess.run(  # noqa: S603 - fixed argv, this interpreter
        argv, capture_output=True, text=True, timeout=120, check=False
    )
    if out.returncode != 0:
        raise ServerError(f"The agent token could not be created: {out.stderr.strip()[-400:]}")
    try:
        return str(json.loads(out.stdout)["token"])
    except (ValueError, KeyError):
        raise ServerError("The agent token could not be read from `token create`.") from None


def start(bench: Path, policy: Path, data_dir: Path, *, sim_variant: str | None = None) -> Server:
    """Create an agent token offline, then start `benchwarden serve --transport http` on a free
    loopback port. `sim_variant`: the simulated SN-B board's variant (`--sim-variant`), set in
    the server's memory; the bench file is not changed. Raises ServerError."""
    bench, policy, data_dir = bench.resolve(), policy.resolve(), data_dir.resolve()
    for path in (bench, policy):
        if not path.is_file():
            raise ServerError(f"{path} does not exist.")
    cmd = benchwarden_command()
    agent = agent_principal(policy)
    data_dir.mkdir(parents=True, exist_ok=True)
    token = _create_token(cmd, data_dir, policy, agent)
    info_path = data_dir / "run" / "server.json"
    info_path.unlink(missing_ok=True)
    log = data_dir / "server.log"
    argv = [
        *cmd,
        "--data-dir",
        str(data_dir),
        "serve",
        "--transport",
        "http",
        "--host",
        "127.0.0.1",
        "--port",
        str(_free_port()),
        "--bench",
        str(bench),
        "--policy",
        str(policy),
        *(["--sim-variant", sim_variant] if sim_variant is not None else []),
    ]
    with log.open("wb") as out:
        proc = subprocess.Popen(  # noqa: S603 - fixed argv, this interpreter
            argv, stdout=subprocess.DEVNULL, stderr=out, cwd=bench.parent
        )
    deadline = time.monotonic() + START_TIMEOUT_S
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise ServerError(f"The BenchWarden server exited at start (see {log}).")
        if info_path.exists():
            try:
                info: dict[str, Any] = json.loads(info_path.read_text(encoding="utf-8"))
            except ValueError:
                info = {}
            if info.get("mcp_url"):
                return Server(
                    cmd,
                    data_dir,
                    proc,
                    str(info["mcp_url"]),
                    str(info.get("admin_url", "")),
                    log,
                    agent,
                    token,
                )
        time.sleep(0.2)
    proc.terminate()
    raise ServerError(f"The BenchWarden server did not start within {START_TIMEOUT_S:g} s.")

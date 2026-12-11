"""`benchwarden serve` building blocks: logging, banner, server.json, sockets, stdio EOF
handling and the serve command's error paths (NFR-OBS-1, CLI-6, SES-5, MCP-8)."""

from __future__ import annotations

import io
import json
import logging
import shutil
import socket
import sys
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from benchwarden.cli.main import app
from benchwarden.core.policy.context import SafetyState
from benchwarden.serve import (
    JsonFormatter,
    banner,
    bind_socket,
    configure_logging,
    expire_stdio_session,
    remove_server_info,
    serve_http,
    server_info_path,
    write_server_info,
)
from benchwarden.services.bench import StartupError
from tests.integration.conftest import make_project, start


def test_json_logs(monkeypatch: pytest.MonkeyPatch) -> None:
    buf = io.StringIO()
    monkeypatch.setattr(sys, "stderr", buf)
    configure_logging("debug")
    try:
        logging.getLogger("x").warning("hello %s", "world")
        try:
            raise ValueError("boom")
        except ValueError:
            logging.getLogger("x").exception("failed")
    finally:
        configure_logging("warning")
    lines = [json.loads(line) for line in buf.getvalue().splitlines()]
    assert lines[0]["msg"] == "hello world" and lines[0]["level"] == "warning"
    assert lines[0]["ts"].endswith("Z") and "boom" in lines[1]["exc"]


def test_banner_is_json_with_the_disclaimer(monkeypatch: pytest.MonkeyPatch) -> None:
    buf = io.StringIO()
    monkeypatch.setattr(sys, "stderr", buf)
    banner("stdio", "test")
    lines = [json.loads(line) for line in buf.getvalue().splitlines()]
    assert "serving over stdio" in lines[0]["msg"]
    assert "not a safety function" in lines[1]["msg"]  # CLI-6
    assert JsonFormatter().format(logging.LogRecord("n", 20, "f", 1, "m", None, None))


def test_server_info(tmp_path: Path) -> None:
    write_server_info(tmp_path, {"pid": 1})
    assert json.loads(server_info_path(tmp_path).read_text()) == {"pid": 1}
    remove_server_info(tmp_path)
    remove_server_info(tmp_path)  # idempotent
    assert not server_info_path(tmp_path).exists()


def test_bind_socket_takes_the_next_free_port() -> None:
    first = bind_socket("127.0.0.1", 0)
    port = first.getsockname()[1]
    try:
        second = bind_socket("127.0.0.1", port, tries=5)
        assert second.getsockname()[1] != port
        second.close()
        with pytest.raises(StartupError, match="no free port"):
            bind_socket("127.0.0.1", port, tries=1)
    finally:
        first.close()
    ipv6 = None
    try:
        ipv6 = bind_socket("::1", 0)
    except (StartupError, OSError):
        pytest.skip("no IPv6 loopback")
    finally:
        if ipv6 is not None:
            assert ipv6.family == socket.AF_INET6
            ipv6.close()


def test_stdio_eof_expires_the_lease_and_safes_an_energized_bench(tmp_path: Path) -> None:
    """SES-5: EOF = immediate lease expiry -> safe-state (latching, lease_expired_energized)."""
    rt = start(make_project(tmp_path), tmp_path / "data")
    try:
        assert rt.relay_set("stdio-agent", "relays", "K1", "closed").ok
        expire_stdio_session(rt, "stdio-agent")
        rt.safety.flush_audit(2)
        deadline_state = rt.safety.state
        for _ in range(200):
            if deadline_state is not SafetyState.SAFING:
                break
            import time

            time.sleep(0.01)
            deadline_state = rt.safety.state
        assert rt.safety.state is SafetyState.LATCHED
        assert rt.safety.gate.trigger == "lease_expired_energized"
        assert rt.sessions.get("stdio-agent") is None
        expire_stdio_session(rt, "stdio-agent")  # no session: nothing happens
    finally:
        rt.shutdown()


def test_serve_http_refuses_an_unprotected_lan_bind(tmp_path: Path) -> None:
    rt = start(make_project(tmp_path), tmp_path / "data")
    try:
        with pytest.raises(StartupError, match="needs TLS"):
            serve_http(rt, host="192.0.2.1")
        with pytest.raises(StartupError, match="together"):
            serve_http(rt, tls_cert=tmp_path / "c.pem")
    finally:
        rt.shutdown()


def test_serve_command_errors(tmp_path: Path) -> None:
    runner = CliRunner()
    project = make_project(tmp_path)
    (project / "policy.yaml").write_text("kind: Policy\nversion: 1\n")
    bad = runner.invoke(
        app,
        [
            "--data-dir",
            str(tmp_path / "d"),
            "serve",
            "--bench",
            str(project / "bench.yaml"),
            "--policy",
            str(project / "policy.yaml"),
        ],
    )
    assert bad.exit_code == 2 and "invalid" in bad.output
    project = make_project(tmp_path / "ok")
    lan = runner.invoke(
        app,
        [
            "--data-dir",
            str(tmp_path / "d2"),
            "serve",
            "--transport",
            "http",
            "--host",
            "192.0.2.1",
            "--bench",
            str(project / "bench.yaml"),
            "--policy",
            str(project / "policy.yaml"),
            "--log-level",
            "error",
        ],
    )
    assert lan.exit_code == 1 and "needs TLS" in lan.output


def _serve_lan(tmp_path: Path, project: Path, *extra: str) -> Any:
    """`serve` on a LAN address without TLS: it starts the runtime, then refuses to serve."""
    return CliRunner().invoke(
        app,
        [
            "--data-dir",
            str(tmp_path / "data"),
            "serve",
            "--transport",
            "http",
            "--host",
            "192.0.2.1",
            "--bench",
            str(project / "bench.yaml"),
            "--policy",
            str(project / "policy.yaml"),
            "--log-level",
            "error",
            *extra,
        ],
    )


def test_sim_variant_option_is_hidden_and_warns_when_it_sets_no_board(tmp_path: Path) -> None:
    assert "--sim-variant" not in CliRunner().invoke(app, ["serve", "--help"]).output
    project = make_project(tmp_path)  # the generic sim bench: no simulated SN-B board
    result = _serve_lan(tmp_path, project, "--sim-variant", "rev-c")
    assert result.exit_code == 1 and "needs TLS" in result.output
    warnings = [x for x in result.output.splitlines() if x.startswith("Warning: --sim-variant")]
    assert warnings == [
        "Warning: --sim-variant rev-c set no board: the bench has no simulated SN-B board "
        "(sim.sensor_node)."
    ]


def test_sim_variant_option_sets_the_board_without_a_warning(tmp_path: Path) -> None:
    project = tmp_path / "sensor-node-bench"
    shutil.copytree(Path(__file__).resolve().parents[2] / "examples" / "sensor-node-bench", project)
    result = _serve_lan(tmp_path, project, "--sim-variant", "rev-c")
    assert result.exit_code == 1 and "needs TLS" in result.output
    assert "Warning: --sim-variant" not in result.output

"""`benchwarden demo` setup and failure paths (CLI-4). The full run is tests/e2e/test_demo.py."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from benchwarden.cli.main import app
from benchwarden.demo import scenario
from benchwarden.demo.scenario import ADMIN, LEASE_S, DemoFailed, prepare

runner = CliRunner()


def test_prepare_copies_the_sim_bench_with_the_demo_settings(tmp_path: Path) -> None:
    project, data = prepare(tmp_path)
    policy = (project / "policy.yaml").read_text(encoding="utf-8")
    assert f"lease_ttl: {LEASE_S}s" in policy and f"{ADMIN}:" in policy
    assert (project / "plans" / "startup-regression.yaml").exists()
    assert (project / "firmware" / "fw-4.2.1.hex").exists()
    assert data == tmp_path / "data"


def test_prepare_refuses_a_changed_template(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = Path.read_text

    def changed(self: Path, *a: Any, **k: Any) -> str:
        text = real(self, *a, **k)
        return (
            text.replace("lease_ttl: 120s", "lease_ttl: 60s")
            if self.name == "policy.yaml"
            else text
        )

    monkeypatch.setattr(Path, "read_text", changed)
    with pytest.raises(DemoFailed, match="template changed"):
        prepare(tmp_path)


def test_symbols_fall_back_to_ascii() -> None:
    assert scenario._symbols("utf-8") == ("✔", "✘")
    assert scenario._symbols("ascii") == ("OK  ", "FAIL")
    assert scenario._symbols("no-such-codec") == ("OK  ", "FAIL")


def test_a_server_that_does_not_start(tmp_path: Path) -> None:
    project, data = prepare(tmp_path)
    (project / "bench.yaml").write_text("kind: Bench\nversion: 1\n", encoding="utf-8")
    with pytest.raises(DemoFailed, match="exited at start"):
        scenario._start_server(project, data)
    assert (data / "server.log").read_text(encoding="utf-8")


def test_the_cli_reports_a_failed_demo(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def failing(echo: Any, **kw: Any) -> Any:
        echo("✘ psu_set 24.0 V → not denied")
        raise DemoFailed("psu_set 24.0 V → not denied")

    monkeypatch.setattr(scenario, "run_demo", failing)
    result = runner.invoke(app, ["demo", "--out", str(tmp_path)])
    assert result.exit_code == 1
    assert "the demo failed: psu_set 24.0 V" in result.stderr


def test_json_output(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import json

    def ok(echo: Any, **kw: Any) -> Any:
        echo("✔ bench_describe → 5 devices")
        return scenario.DemoResult(tmp_path, run_id="run_00000001", steps=1, seconds=1.0)

    monkeypatch.setattr(scenario, "run_demo", ok)
    result = runner.invoke(app, ["--json", "demo", "--keep"])
    data = json.loads(result.stdout)
    assert result.exit_code == 0 and data["ok"] and data["run_id"] == "run_00000001"
    assert data["steps"][-1] == "✔ bench_describe → 5 devices" and data["workdir"]

    def failing(echo: Any, **kw: Any) -> Any:
        raise DemoFailed("boom")

    monkeypatch.setattr(scenario, "run_demo", failing)
    result = runner.invoke(app, ["demo", "--json"])
    assert result.exit_code == 1 and json.loads(result.stdout)["error"] == "boom"


def test_every_command_offers_json() -> None:
    """CLI-5: `--json` on every command, except `serve` (a server; its logs are JSON lines) and
    `audit export` (its output already is JSON lines)."""
    import typer

    def leaves(cmd: Any, path: list[str]) -> Any:
        if isinstance(getattr(cmd, "commands", None), dict):
            for name, sub in cmd.commands.items():
                yield from leaves(sub, [*path, name])
        else:
            yield " ".join(path), cmd

    missing = {
        name
        for name, cmd in leaves(typer.main.get_command(app), [])
        if not any("--json" in p.opts for p in cmd.params if p.param_type_name == "option")
    }
    assert missing == {"serve", "audit export"}

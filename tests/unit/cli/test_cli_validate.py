"""`benchwarden validate` exit codes and output (CLI-5, CFG-2)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from benchwarden.cli.main import app

ROOT = Path(__file__).resolve().parents[3]
SIM = ROOT / "examples" / "sim-bench"
FIX = ROOT / "tests" / "fixtures" / "config" / "invalid"
runner = CliRunner()


def _args(d: Path, *plans: Path) -> list[str]:
    args = ["validate", "--bench", str(d / "bench.yaml"), "--policy", str(d / "policy.yaml")]
    for p in plans:
        args += ["--plan", str(p)]
    return args


def test_valid_project_exits_0() -> None:
    result = runner.invoke(app, _args(SIM, *sorted((SIM / "plans").glob("*.yaml"))))
    assert result.exit_code == 0, result.output
    assert "Validation OK: 0 error(s), 0 warning(s)." in result.output
    assert "Plan ecu-startup-regression (sha256:" in result.output


def test_invalid_project_exits_2_with_located_message() -> None:
    result = runner.invoke(app, _args(FIX / "rule_02_limit_above_rating"))
    assert result.exit_code == 2
    assert "policy.yaml:59:34: devices.psu1.psu.set.limits.voltage.max:" in result.output
    assert "Validation FAILED" in result.output


def test_missing_file_exits_1(tmp_path: Path) -> None:
    result = runner.invoke(
        app,
        ["validate", "--bench", str(tmp_path / "nope.yaml"), "--policy", str(SIM / "policy.yaml")],
    )
    assert result.exit_code == 1
    assert "File not found." in result.output


def test_defaults_to_current_directory(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(SIM)
    assert runner.invoke(app, ["validate"]).exit_code == 0


@pytest.mark.parametrize("position", ["global", "local"])
def test_json_output(position: str) -> None:
    args = _args(FIX / "rule_06_agent_admin")
    args = ["--json", *args] if position == "global" else [*args, "--json"]
    result = runner.invoke(app, args)
    assert result.exit_code == 2
    payload = json.loads(result.output)
    assert payload["ok"] is False
    assert [d["kind"] for d in payload["documents"]] == ["Bench", "Policy"]
    assert all(d["hash"].startswith("sha256:") for d in payload["documents"])
    (error,) = payload["errors"]
    assert error["rule"] == "crossval.6"
    assert error["path"] == "principals.claude-agent.role"
    assert isinstance(error["line"], int)

"""`benchwarden policy check`: offline evaluation against the safe-state projection (CLI-1)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from benchwarden.cli.main import app

ROOT = Path(__file__).resolve().parents[3]
SIM = ROOT / "examples" / "sim-bench"
runner = CliRunner()
HASH = "sha256:" + "ab" * 32


def check(*args: str, project: Path = SIM) -> Any:
    base = ["policy", "check", "--bench", str(project / "bench.yaml")]
    base += ["--policy", str(project / "policy.yaml")]
    return runner.invoke(app, [*base, *args])


def test_allow_exits_0() -> None:
    result = check("--op", "relay.set", "--device", "relays", "--params",
                   '{"relay": "K1", "state": "closed"}')  # fmt: skip
    assert result.exit_code == 0, result.output
    assert result.output.splitlines()[0] == "ALLOW relay.set on relays"
    assert "safe-state projection" in result.output
    assert "as stdio-agent" in result.output


def test_limit_denial_matches_the_mcp_text_line() -> None:
    result = check("--op", "psu.set", "--device", "psu1", "--channel", "ch1",
                   "--params", '{"voltage": 24.0, "current_limit": 2.0}')  # fmt: skip
    assert result.exit_code == 3
    assert (
        "DENIED LIMIT_EXCEEDED: psu1.ch1 voltage 24.0 V is above the policy maximum of 14.5 V "
        "(rule devices.psu1.psu.set.limits.voltage.max)" in result.output
    )


def test_approval_required_exits_3() -> None:
    result = check("--op", "relay.set", "--device", "relays", "--params",
                   '{"relay": "K4", "state": "closed"}')  # fmt: skip
    assert result.exit_code == 3
    assert result.output.startswith(
        "APPROVAL REQUIRED: Switching relay K4 of relays needs a human approval "
        "(rule devices.relays.relay.set.relays.K4.approval)"
    )
    assert "Hint: A human admin must approve it" in result.output


def test_interlock_on_safe_projection() -> None:
    # In the safe state K1 is open, so closing K2 (ignition) violates ignition-needs-battery.
    result = check("--op", "relay.set", "--device", "relays", "--params",
                   '{"relay": "K2", "state": "closed"}')  # fmt: skip
    assert result.exit_code == 3
    assert "DENIED INTERLOCK: Interlock ignition-needs-battery" in result.output


@pytest.mark.parametrize("position", ["global", "local"])
def test_json_output(position: str) -> None:
    args = ["--op", "psu.set", "--device", "psu1", "--params",
            '{"channel": "ch1", "voltage": 24.0, "current_limit": 2.0}']  # fmt: skip
    if position == "global":
        base = ["--json", "policy", "check", "--bench", str(SIM / "bench.yaml")]
        result = runner.invoke(app, [*base, "--policy", str(SIM / "policy.yaml"), *args])
    else:
        result = check(*args, "--json")
    assert result.exit_code == 3
    payload = json.loads(result.output)
    assert payload["decision"]["outcome"] == "deny"
    assert payload["decision"]["reasons"][0]["rule_id"] == "devices.psu1.psu.set.limits.voltage.max"
    assert payload["decision"]["policy_hash"].startswith("sha256:")
    assert payload["would_need_approval"] is False
    assert payload["principal"] == "stdio-agent"
    assert payload["state"] == "safe_projection"
    assert payload["command"] == {
        "op": "psu.set",
        "device": "psu1",
        "params": {"channel": "ch1", "voltage": 24.0, "current_limit": 2.0},
        "request_hash": payload["command"]["request_hash"],
    }
    assert payload["command"]["request_hash"].startswith("sha256:")


def test_default_devices_for_pseudo_device_ops() -> None:
    flash = {"name": "flash_ecu", "params": {"image": "firmware/fw-4.2.1.hex"}}
    action = check("--op", "action.run", "--params", json.dumps(flash))
    assert action.exit_code == 3 and "APPROVAL REQUIRED" in action.output
    start = check("--op", "run.start", "--mode", "autonomous", "--params",
                  json.dumps({"plan_hash": HASH, "unattended": True}))  # fmt: skip
    assert start.exit_code == 0, start.output
    assert start.output.startswith("ALLOW run.start on bench")


def test_mode_override() -> None:
    result = check("--op", "psu.output", "--device", "psu1", "--channel", "ch1",
                   "--params", '{"enabled": true}', "--mode", "observe")  # fmt: skip
    assert result.exit_code == 3
    assert "DENIED MODE_FORBIDS" in result.output


def test_principal_option() -> None:
    result = check("--op", "psu.measure", "--device", "psu1", "--channel", "ch1",
                   "--principal", "lab-admin")  # fmt: skip
    assert result.exit_code == 0, result.output
    denied = check("--op", "relay.set", "--device", "relays", "--principal", "lab-admin",
                   "--params", '{"relay": "K1", "state": "closed"}')  # fmt: skip
    assert denied.exit_code == 3 and "DENIED ROLE_FORBIDS" in denied.output


def test_unattended_run_context() -> None:
    result = check("--op", "relay.set", "--device", "relays", "--unattended-run",
                   "--params", '{"relay": "K4", "state": "closed"}')  # fmt: skip
    assert result.exit_code == 3
    assert "DENIED UNATTENDED_FORBIDDEN" in result.output


def test_at_moves_time_windows(tmp_path: Path) -> None:
    shutil.copy(SIM / "bench.yaml", tmp_path / "bench.yaml")
    data = yaml.safe_load((SIM / "policy.yaml").read_text(encoding="utf-8"))
    data["devices"]["dut_console"]["serial.write"]["windows"] = ["lab_hours"]
    (tmp_path / "policy.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")
    args = ["--op", "serial.write", "--device", "dut_console", "--params", '{"data": "x"}']
    inside = check(*args, "--at", "2026-10-01T12:00:00+02:00", project=tmp_path)
    assert inside.exit_code == 0, inside.output
    outside = check(*args, "--at", "2026-10-01T20:00:00Z", project=tmp_path)
    assert outside.exit_code == 3 and "DENIED OUTSIDE_TIME_WINDOW" in outside.output


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--params", "{not json"], "--params is not valid JSON"),
        (["--params", "[1, 2]"], "--params must be a JSON object"),
        (["--at", "2026-10-01T12:00:00"], "--at needs a time zone"),
        (["--at", "tomorrow"], "--at is not an ISO 8601 date and time"),
    ],
)
def test_bad_arguments_exit_1(args: list[str], message: str) -> None:
    result = check("--op", "psu.measure", "--device", "psu1", *args)
    assert result.exit_code == 1
    assert message in result.output


def test_invalid_config_exits_2() -> None:
    bad = ROOT / "tests" / "fixtures" / "config" / "invalid" / "rule_02_limit_above_rating"
    result = check("--op", "psu.measure", "--device", "psu1", project=bad)
    assert result.exit_code == 2
    assert "devices.psu1.psu.set.limits.voltage.max" in result.output


def test_missing_file_exits_1(tmp_path: Path) -> None:
    result = check("--op", "psu.measure", project=tmp_path)
    assert result.exit_code == 1
    assert "File not found." in result.output

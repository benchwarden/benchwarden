"""dmm_measure over MCP on the sensor-node example bench (ADR-0025): envelope, text line,
denials, strict arguments, bench_describe and policy_check."""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest

from benchwarden.services.bench import BenchRuntime
from tests.integration.conftest import start
from tests.mcp_server.helpers import call, calls, env, server_for, text

ROOT = Path(__file__).resolve().parents[2]
SNB = ROOT / "examples" / "sensor-node-bench"


@pytest.fixture
def rt(tmp_path: Path) -> Iterator[BenchRuntime]:
    project = tmp_path / "sensor-node-bench"
    shutil.copytree(SNB, project)
    runtime = start(project, tmp_path / "data")
    yield runtime
    runtime.shutdown()


def test_measure_returns_the_documented_data(rt: BenchRuntime) -> None:
    server = server_for(rt)
    _, _, result = calls(
        server,
        [
            (
                "psu_set",
                {"device": "psu1", "channel": "ch1", "voltage": 12.0, "current_limit": 0.25},
            ),
            ("psu_output", {"device": "psu1", "channel": "ch1", "enabled": True}),
            ("dmm_measure", {"device": "dmm1", "point": "TP_VIN", "quantity": "dc_voltage"}),
        ],
    )
    assert not result.is_error, text(result)
    e = env(result)
    assert (e["ok"], e["decision"]) == (True, "allow")
    assert isinstance(e["audit_seq"], int)
    assert e["data"] == {"point": "TP_VIN", "quantity": "dc_voltage", "value": 11.97, "unit": "V"}
    assert text(result).startswith("OK dmm1.TP_VIN 11.97 V")


def test_unknown_point_is_denied_with_the_reason(rt: BenchRuntime) -> None:
    r = call(
        server_for(rt),
        "dmm_measure",
        {"device": "dmm1", "point": "TP_CLK", "quantity": "dc_voltage"},
    )
    assert r.is_error
    e = env(r)
    assert (e["ok"], e["decision"]) == (False, "deny")
    [reason] = e["reasons"]
    assert reason["code"] == "UNKNOWN_DEVICE"
    assert reason["rule_id"] == "bench.devices.dmm1.points.TP_CLK"
    assert text(r).startswith("DENIED UNKNOWN_DEVICE: dmm1 has no test point TP_CLK")


@pytest.mark.parametrize(
    "args",
    [
        {"device": "dmm1", "point": "TP_3V3", "quantity": "resistance"},
        {"device": "dmm1", "point": "TP_3V3"},
        {"device": "dmm1", "point": 3, "quantity": "dc_voltage"},
    ],
)
def test_bad_arguments_are_refused_before_the_policy(
    rt: BenchRuntime, args: dict[str, object]
) -> None:
    r = call(server_for(rt), "dmm_measure", args)
    assert r.is_error and r.structured_content is None
    assert "validation error" in text(r)


def test_describe_lists_the_points_and_the_rule(rt: BenchRuntime) -> None:
    e = env(call(server_for(rt), "bench_describe"))
    dmm = next(d for d in e["data"]["devices"] if d["id"] == "dmm1")
    assert dmm["type"] == "dmm" and dmm["driver"] == "sim.dmm"
    assert set(dmm["points"]) == {"TP_VIN", "TP_5V0", "TP_3V3"}
    assert dmm["points"]["TP_3V3"]["label"].startswith("+3V3")
    board = next(d for d in e["data"]["devices"] if d["id"] == "snb")
    assert board["type"] is None and "sim" not in board  # the board's model stays hidden
    assert e["data"]["effective_rules"]["dmm1"] == {
        "dmm.measure": {
            "allow": True,
            "approval": "never",
            "limits": {},
            "unattended": "allow",
            "windows": [],
        }
    }


def test_policy_check_knows_dmm_measure(rt: BenchRuntime) -> None:
    r = call(
        server_for(rt),
        "policy_check",
        {
            "op": "dmm.measure",
            "device": "dmm1",
            "params": {"point": "TP_5V0", "quantity": "dc_voltage"},
        },
    )
    e = env(r)
    assert e["data"]["decision"] == "allow"


def test_observer_mode_may_measure(tmp_path: Path) -> None:
    project = tmp_path / "p"
    shutil.copytree(SNB, project)
    policy = (project / "policy.yaml").read_text().replace("mode: assisted", "mode: observe")
    (project / "policy.yaml").write_text(policy)
    runtime = start(project, tmp_path / "data")
    try:
        r = call(
            server_for(runtime),
            "dmm_measure",
            {"device": "dmm1", "point": "TP_5V0", "quantity": "dc_voltage"},
        )
        assert env(r)["ok"] is True
    finally:
        runtime.shutdown()

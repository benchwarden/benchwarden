"""Console bench base: api_version, the token actor and the read-only /admin/bench."""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from benchwarden.serve import build_http_app
from benchwarden.services.admin import AdminService
from benchwarden.services.bench import BenchRuntime
from benchwarden.services.console import API_VERSION, ConsoleService
from benchwarden.services.tokens import Actor
from tests.integration.conftest import make_project, start
from tests.mcp_server.test_http_app import admin_token, agent_token, bearer

SNB = Path(__file__).resolve().parents[3] / "examples" / "sensor-node-bench"


@pytest.fixture
def rt(tmp_path: Path) -> Iterator[BenchRuntime]:
    runtime = start(make_project(tmp_path), tmp_path / "data")
    yield runtime
    runtime.shutdown()


def test_status_has_api_version(rt: BenchRuntime) -> None:
    assert API_VERSION == "1.0"
    assert rt.status()["api_version"] == "1.0"


def test_lookup_returns_label(rt: BenchRuntime) -> None:
    issued = rt.tokens.create("lab-admin", label="A. Engineer", by="lab-admin")
    actor = rt.tokens.lookup(issued.value)
    assert actor == Actor("lab-admin", issued.id, "A. Engineer")
    assert rt.tokens.verify(issued.value) == "lab-admin"
    assert rt.tokens.lookup("bwt_00000000_nope") is None


def test_bench_lists_limits(tmp_path: Path) -> None:
    """The SN-B sensor-node bench: psu1.ch1 is limited to 16.5 V (the policy maximum)."""
    project = tmp_path / "sensor-node-bench"
    shutil.copytree(SNB, project)
    runtime = start(project, tmp_path / "data")
    try:
        data = ConsoleService(runtime, AdminService(runtime)).bench("lab-admin")
    finally:
        runtime.shutdown()
    assert data["bench"] == runtime.bench.name
    channels = {f"{d['id']}.{c['id']}": c for d in data["devices"] for c in d.get("channels", [])}
    assert channels["psu1.ch1"]["limits"]["voltage_max"] == 16.5
    assert channels["psu1.ch1"]["limits"]["current_max"] == 0.25
    assert set(channels["psu1.ch1"]["protection"]) == {"ovp", "ocp"}
    assert "psu.set on psu1" in data["agent_can"]
    assert data["agent_cannot"] == [
        "Edit the policy or raise a limit.",
        "Reset a latch.",
        "Change the mode.",
        "Switch off the watchdog or the e-stop.",
    ]


def test_bench_lists_approval_rules(rt: BenchRuntime) -> None:
    data = ConsoleService(rt, AdminService(rt)).bench("lab-admin")
    assert {"rule": "flash_ecu", "op": "action.run", "device": "actions"} in data["approval_rules"]
    assert {"rule": "K4", "op": "relay.set", "device": "relays"} in data["approval_rules"]


def test_bench_route_needs_admin(rt: BenchRuntime) -> None:
    with TestClient(build_http_app(rt, "127.0.0.1", 7341), base_url="http://127.0.0.1:7341") as c:
        assert c.get("/admin/bench", headers=bearer(agent_token(rt))).status_code == 403
        assert c.get("/admin/bench").status_code == 401
        ok = c.get("/admin/bench", headers=bearer(admin_token(rt)))
        assert ok.status_code == 200 and ok.json()["bench"] == rt.bench.name
        assert (
            c.get("/admin/status", headers=bearer(admin_token(rt))).json()["api_version"] == "1.0"
        )


def test_bench_lists_a_can_payload_approval_rule(rt: BenchRuntime) -> None:
    """A4: a payload rule with approval "always" is listed by its id and data prefix."""
    data = ConsoleService(rt, AdminService(rt)).bench("lab-admin")
    can = [r for r in data["approval_rules"] if r["op"] == "can.send"]
    assert can == [{"rule": "0x7e0 02 11", "op": "can.send", "device": "can0"}]


def test_the_simulated_sensor_node_carries_its_variant(tmp_path: Path) -> None:
    """B-M13: the variant the simulated SN-B board behaves as now; other devices have none."""
    project = tmp_path / "sensor-node-bench"
    shutil.copytree(SNB, project)
    runtime = start(project, tmp_path / "data")
    try:
        svc = ConsoleService(runtime, AdminService(runtime))
        devices = {d["id"]: d for d in svc.bench("lab-admin")["devices"]}
        assert devices["snb"]["sim_variant"] == "rev-b"
        assert all("sim_variant" not in d for k, d in devices.items() if k != "snb")
        runtime.select_sim_variant("lab-admin", "rev-c")
        devices = {d["id"]: d for d in svc.bench("lab-admin")["devices"]}
        assert devices["snb"]["sim_variant"] == "rev-c"
    finally:
        runtime.shutdown()


@pytest.mark.parametrize("found", [True, False])
def test_bench_says_whether_the_real_model_is_available(
    rt: BenchRuntime, monkeypatch: pytest.MonkeyPatch, found: bool
) -> None:
    """A50: the same check a validation makes. The key never leaves the server."""
    from benchwarden.board import llm

    secret = "sk-ant-api03-0123456789secretvalue"  # noqa: S105 - a test value
    monkeypatch.setenv("ANTHROPIC_API_KEY", secret)

    def client(sdk: object) -> object:
        if not found:
            raise llm.no_api_key()
        return object()

    monkeypatch.setattr(llm, "make_client", client)
    with TestClient(build_http_app(rt, "127.0.0.1", 7341), base_url="http://127.0.0.1:7341") as c:
        r = c.get("/admin/bench", headers=bearer(admin_token(rt)))
    assert r.status_code == 200 and r.json()["model_available"] is found
    assert secret not in r.text and "sk-ant" not in r.text


def test_bench_answers_when_the_model_check_fails_unexpectedly(
    rt: BenchRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Any failure of the model check means "not available": /bench still answers 200 and
    echoes nothing of the failure."""
    from benchwarden.board import llm

    def client(sdk: object) -> object:
        raise UnicodeDecodeError("utf-8", b"\xffSECRETBYTE", 0, 1, "invalid start byte")

    monkeypatch.setattr(llm, "make_client", client)
    with TestClient(build_http_app(rt, "127.0.0.1", 7341), base_url="http://127.0.0.1:7341") as c:
        r = c.get("/admin/bench", headers=bearer(admin_token(rt)))
    assert r.status_code == 200 and r.json()["model_available"] is False
    assert "SECRETBYTE" not in r.text and "0xff" not in r.text and "utf-8" not in r.text

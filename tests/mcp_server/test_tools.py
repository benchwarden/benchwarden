"""MCP tools through the SDK's in-memory client (MCP-4, MCP-5, MCP-7, MCP-9, SEC-4).

Every assertion about devices checks the simulator's physical truth as well as the envelope.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import can
import pytest

from benchwarden.drivers.can_bus import CanBusDriver
from benchwarden.services.admin import AdminService
from benchwarden.services.bench import BenchRuntime
from tests.integration.conftest import make_project, start
from tests.mcp_server.helpers import ADMIN, OTHER, call, calls, env, server_for, text, with_client

POWER_UP = [
    ("relay_set", {"device": "relays", "relay": "K1", "state": "closed"}),
    ("psu_set", {"device": "psu1", "channel": "ch1", "voltage": 12.0, "current_limit": 2.0}),
    ("psu_output", {"device": "psu1", "channel": "ch1", "enabled": True}),
]
ENVELOPE = {
    "ok",
    "decision",
    "reasons",
    "approval_id",
    "audit_seq",
    "data",
    "truncated",
    "next_cursor",
}


@pytest.fixture
def rt(tmp_path: Path) -> Iterator[BenchRuntime]:
    runtime = start(make_project(tmp_path), tmp_path / "data")
    yield runtime
    runtime.shutdown()


def truth(rt: BenchRuntime) -> Any:
    assert rt.world is not None
    return rt.world.psu_truth("psu1", "ch1")


# ------------------------------------------------------------------ MCP-4 envelope and text
def test_allowed_command_envelope_and_text(rt: BenchRuntime) -> None:
    server = server_for(rt)
    results = calls(server, POWER_UP)
    for r in results:
        assert not r.is_error, text(r)
        assert set(env(r)) == ENVELOPE
        assert env(r)["decision"] == "allow" and env(r)["audit_seq"] is not None
    assert text(results[2]) == f"OK psu1.ch1 output ON (audit #{env(results[2])['audit_seq']})"
    assert env(results[1])["data"] == {"applied": {"voltage": 12.0, "current_limit": 2.0}}
    assert env(results[2])["data"] == {"output": True}
    assert truth(rt).output and truth(rt).voltage_set == 12.0


def test_denial_is_a_tool_result_not_a_protocol_error(rt: BenchRuntime) -> None:
    """MCP_INTERFACE §7: the example exchange."""
    server = server_for(rt)
    calls(server, POWER_UP)
    r = call(
        server,
        "psu_set",
        {"device": "psu1", "channel": "ch1", "voltage": 24.0, "current_limit": 2.0},
    )
    assert r.is_error
    e = env(r)
    assert (e["ok"], e["decision"]) == (False, "deny")
    reason = e["reasons"][0]
    assert reason["code"] == "LIMIT_EXCEEDED"
    assert reason["rule_id"] == "devices.psu1.psu.set.limits.voltage.max"
    assert reason["details"]["requested"] == 24.0 and reason["details"]["max"] == 14.5
    assert text(r) == (
        "DENIED LIMIT_EXCEEDED: psu1.ch1 voltage 24.0 V is above the policy maximum of 14.5 V "
        "(rule devices.psu1.psu.set.limits.voltage.max)"
    )
    assert truth(rt).voltage_set == 12.0  # never clamped, never applied


def test_approval_required_line_and_retry(rt: BenchRuntime) -> None:
    server = server_for(rt)
    k4 = {"device": "relays", "relay": "K4", "state": "closed"}
    r = call(server, "relay_set", k4)
    assert r.is_error and env(r)["decision"] == "approval_required"
    aid = env(r)["approval_id"]
    assert text(r).startswith(f"APPROVAL REQUIRED {aid} (expires ")
    assert f"benchwarden approvals approve {aid}" in text(r)
    assert f'approval_id="{aid}"' in text(r)
    AdminService(rt).approve(ADMIN, aid)
    status = call(server, "approval_status", {"approval_id": aid})
    assert env(status)["data"]["status"] == "approved"
    ok = call(server, "relay_set", {**k4, "approval_id": aid})
    assert not ok.is_error, text(ok)
    assert rt.world is not None and rt.world.relay("relays", "K4") == "closed"


def test_execution_error_envelope(rt: BenchRuntime) -> None:
    assert rt.world is not None
    server = server_for(rt)
    rt.world.set_fault("relays", timeout=True)
    r = call(server, "relay_set", {"device": "relays", "relay": "K1", "state": "closed"})
    assert r.is_error
    e = env(r)
    assert (e["ok"], e["decision"], e["reasons"][0]["code"]) == (False, "allow", "DRIVER_TIMEOUT")
    assert text(r).startswith("ERROR DRIVER_TIMEOUT:") and "(audit #" in text(r)


def test_service_error_envelope(rt: BenchRuntime) -> None:
    r = call(server_for(rt), "approval_status", {"approval_id": "apr_00000000"})
    assert r.is_error
    assert env(r)["decision"] is None and env(r)["reasons"][0]["code"] == "APPROVAL_INVALID"


def test_values_are_never_coerced(rt: BenchRuntime) -> None:
    """Deny, never substitute: a string or a bool for a number is refused, never converted."""
    server = server_for(rt)
    for bad in ("12", True):
        r = call(
            server,
            "psu_set",
            {"device": "psu1", "channel": "ch1", "voltage": bad, "current_limit": 2.0},
        )
        assert r.is_error
    assert truth(rt).voltage_set == 0.0
    r = call(server, "psu_output", {"device": "psu1", "channel": "ch1", "enabled": "true"})
    assert r.is_error and not truth(rt).output


def test_input_size_limits(rt: BenchRuntime) -> None:
    """SEC-4: serial write ≤ 4 KiB, regex ≤ 200 characters, CAN data ≤ 64 bytes."""
    server = server_for(rt)
    assert call(server, "serial_write", {"port": "dut_console", "data": "x" * 4097}).is_error
    assert call(server, "serial_read", {"port": "dut_console", "pattern": "a" * 201}).is_error
    big = " ".join(["00"] * 65)
    assert call(server, "can_send", {"bus": "can0", "id": 0x200, "data": big}).is_error


def test_policy_check_has_no_side_effects(rt: BenchRuntime) -> None:
    server = server_for(rt)
    r = call(
        server,
        "policy_check",
        {
            "op": "psu.set",
            "device": "psu1",
            "params": {"voltage": 30.0, "current_limit": 1.0},
            "channel": "ch1",
        },
    )
    assert not r.is_error
    e = env(r)
    assert e["decision"] is None and e["audit_seq"] is not None
    assert e["data"]["decision"] == "deny"
    assert e["data"]["reasons"][0]["code"] == "LIMIT_EXCEEDED"
    assert truth(rt).voltage_set == 0.0


# ------------------------------------------------------------------ discovery, status, session
def test_describe_and_status(rt: BenchRuntime) -> None:
    server = server_for(rt)
    d = env(call(server, "bench_describe"))["data"]
    assert d["you"] == {"principal": "stdio-agent", "role": "operator"}
    assert {x["id"] for x in d["devices"]} >= {"psu1", "relays", "can0", "dut_console"}
    assert d["effective_rules"]["psu1"]["psu.set"]["limits"]["voltage"]["max"] == 14.5
    assert d["mode"] == "assisted"
    calls(server, POWER_UP)
    psu = next(
        x for x in env(call(server, "bench_describe"))["data"]["devices"] if x["id"] == "psu1"
    )
    assert psu["native_protection"]["verified"] is True
    assert psu["native_protection"]["ovp_v"] == {"ch1": 15.0}
    s = env(call(server, "bench_status"))["data"]
    assert s["safety_state"] == "NORMAL" and s["energized"] is True
    assert s["control_lock"]["holder"].startswith("session:")
    assert s["your_session"]["lease_expires_in_s"] > 0
    assert s["state"]["psu1.ch1.output"]["value"] is True


def test_session_tools_and_e_stop(rt: BenchRuntime) -> None:
    server = server_for(rt)
    calls(server, POWER_UP)
    hb = env(call(server, "session_heartbeat"))["data"]
    assert hb["lease_expires_in_s"] > 0
    stop = call(server, "bench_safe_state", {"reason": "looks wrong"})
    assert not stop.is_error
    data = env(stop)["data"]
    assert data["safety_state"] == "LATCHED" and data["confirmed"] is True
    assert {"op", "device", "ok"} <= set(data["steps"][0])
    assert not truth(rt).output
    denied = call(server, "psu_output", {"device": "psu1", "channel": "ch1", "enabled": True})
    assert env(denied)["reasons"][0]["code"] == "LATCHED"
    released = env(call(server, "session_release"))["data"]
    assert released["released_lock"] is True


def test_the_e_stop_works_for_an_observer(tmp_path: Path) -> None:
    """ADR-0011: every principal, observers included."""
    project = make_project(
        tmp_path,
        lambda b, p: (
            b,
            p.replace("lab-admin:", "watcher: {kind: agent, role: observer}\n  lab-admin:"),
        ),
    )
    rt = start(project, tmp_path / "data")
    try:
        r = call(server_for(rt, "watcher"), "bench_safe_state", {"reason": "observer e-stop"})
        assert not r.is_error and env(r)["data"]["confirmed"]
    finally:
        rt.shutdown()


def test_unknown_principal_is_refused(rt: BenchRuntime) -> None:
    r = call(server_for(rt, "nobody"), "bench_status")
    assert r.is_error and env(r)["reasons"][0]["code"] == "ROLE_FORBIDS"


# ------------------------------------------------------------------ MCP-5 bounding, cursors
def _flood(rt: BenchRuntime, frames: int, monkeypatch: pytest.MonkeyPatch) -> threading.Thread:
    """Send `frames` frames on can0 over about 0.6 s, starting once a read is listening. (A fixed
    start delay lost the first frames on a slow machine, where the client connected later.)"""
    assert rt.world is not None
    channel = rt.world.can_channels["can0"]
    listening = threading.Event()
    before = CanBusDriver._before

    def opened(self: CanBusDriver, method: str, actuation: bool, **args: Any) -> None:
        before(self, method, actuation, **args)
        if method == "receive":  # the read window opens right after this hook
            listening.set()

    monkeypatch.setattr(CanBusDriver, "_before", opened)

    def send() -> None:
        assert listening.wait(30)
        time.sleep(0.05)
        with can.Bus(interface="virtual", channel=channel) as bus:
            for i in range(frames):
                msg = can.Message(arbitration_id=0x100, data=bytes([i % 256] * 8))
                bus.send(msg)
                time.sleep(0.6 / frames)

    t = threading.Thread(target=send)
    t.start()
    return t


def test_large_can_read_is_truncated_explicitly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = make_project(
        tmp_path,
        lambda b, p: (b, p.replace("max_tool_output_bytes: 32768", "max_tool_output_bytes: 4096")),
    )
    rt = start(project, tmp_path / "data")
    try:
        t = _flood(rt, 300, monkeypatch)
        r = call(
            server_for(rt), "can_read", {"bus": "can0", "duration_ms": 1500, "max_frames": 300}
        )
        t.join()
        e = env(r)
        assert not r.is_error
        assert e["truncated"] is True
        assert len(str(e).encode()) < 4096 + 512
        assert 0 < len(e["data"]["frames"]) < e["data"]["count_total"]
    finally:
        rt.shutdown()


def test_capture_artifact_listing_reading_and_trace_summary(
    rt: BenchRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = server_for(rt)
    t = _flood(rt, 40, monkeypatch)
    r = call(
        server,
        "can_read",
        {"bus": "can0", "duration_ms": 1500, "max_frames": 100, "save_artifact": True},
    )
    t.join()
    artifact = env(r)["data"]["artifact"]
    assert artifact["path"].startswith("captures/stdio-agent/can0-") and artifact["size"] > 0
    listing = env(call(server, "artifact_list"))
    assert [i["path"] for i in listing["data"]["items"]] == [artifact["path"]]
    assert listing["next_cursor"] is None
    chunk = env(call(server, "artifact_read", {"path": artifact["path"], "length": 64}))
    assert chunk["data"]["eof"] is False and chunk["data"]["next_offset"] == 64
    assert "device_text" in chunk["data"]  # untrusted text is only ever in device_text
    hexed = env(
        call(server, "artifact_read", {"path": artifact["path"], "length": 4, "mode": "hex"})
    )
    assert len(hexed["data"]["hex"]) == 8
    summary = env(call(server, "can_trace_summary", {"path": artifact["path"]}))["data"]
    assert summary["frames"] == 40 and summary["per_id"][0]["id"] == 0x100
    rt.artifacts.write("captures/x/t.csv", b"timestamp,id,data_hex\n0,100,01\n")
    csv = call(server, "can_trace_summary", {"path": "captures/x/t.csv"})
    assert csv.is_error and "not a CAN trace (.asc or .blf)" in text(csv)  # the tool's contract


def test_artifact_paths_are_confined(rt: BenchRuntime) -> None:
    server = server_for(rt)
    for path in ("secrets/admin.token", "state.db", "../x", "audit/audit.jsonl"):
        r = call(server, "artifact_read", {"path": path})
        assert r.is_error and env(r)["reasons"][0]["code"] == "INVALID_PARAMS"
        assert "admin" not in str(env(r)["data"])


def test_artifact_cursor_pages(rt: BenchRuntime) -> None:
    for i in range(3):
        rt.artifacts.write(f"captures/x/f{i}.txt", b"x")
    agent_page = rt.artifacts.list(limit=2)
    assert agent_page.next_cursor is not None
    server = server_for(rt)
    first = env(call(server, "artifact_list"))
    assert len(first["data"]["items"]) == 3  # one page of 50
    second = env(call(server, "artifact_list", {"cursor": agent_page.next_cursor}))
    assert [i["path"] for i in second["data"]["items"]] == ["captures/x/f2.txt"]


def test_serial_text_is_device_text(rt: BenchRuntime) -> None:
    server = server_for(rt)
    r = call(server, "serial_read", {"port": "dut_console", "duration_ms": 50})
    assert not r.is_error, text(r)
    assert set(env(r)["data"]) == {"device_text", "bytes", "matched"}


def test_audit_tail_scopes(rt: BenchRuntime) -> None:
    mine = server_for(rt)
    other = server_for(rt, OTHER)
    calls(mine, POWER_UP)
    call(other, "relay_set", {"device": "relays", "relay": "K2", "state": "closed"})
    own = env(call(mine, "audit_tail", {"n": 50}))["data"]["records"]
    assert own and all(r["principal"] == "stdio-agent" for r in own)
    everyone = env(call(mine, "audit_tail", {"n": 50, "scope": "all", "kind": "decision"}))
    principals = {r["principal"] for r in everyone["data"]["records"]}
    assert {"stdio-agent", "claude-agent"} <= principals
    denied = env(call(mine, "audit_tail", {"scope": "all", "outcome": "deny"}))["data"]["records"]
    assert denied and all(r["outcome"] == "deny" for r in denied)


def test_actions_and_their_status(rt: BenchRuntime) -> None:
    server = server_for(rt)
    r = call(
        server, "action_run", {"name": "flash_ecu", "params": {"image": "firmware/fw-4.2.1.hex"}}
    )
    assert env(r)["decision"] == "approval_required"
    AdminService(rt).approve(ADMIN, env(r)["approval_id"])
    done = call(
        server,
        "action_run",
        {
            "name": "flash_ecu",
            "params": {"image": "firmware/fw-4.2.1.hex"},
            "wait_s": 20,
            "approval_id": env(r)["approval_id"],
        },
    )
    assert not done.is_error, text(done)
    data = env(done)["data"]
    assert data["status"] == "completed" and data["exit_code"] == 0
    status = env(call(server, "action_status", {"action_id": data["action_id"]}))["data"]
    assert status["status"] == "completed" and "device_text" in status
    missing = call(server, "action_status", {"action_id": "act_00000000"})
    assert missing.is_error


# ------------------------------------------------------------------ MCP-7 resources and prompts
def test_resources_and_prompt(rt: BenchRuntime) -> None:
    async def body(c: Any) -> Any:
        bench = await c.read_resource("benchwarden://bench")
        policy = await c.read_resource("benchwarden://policy/effective")
        prompts = await c.list_prompts()
        prompt = await c.get_prompt("bench_onboarding", {})
        return bench, policy, prompts, prompt

    bench, policy, prompts, prompt = with_client(server_for(rt), body)
    import json

    assert json.loads(bench.contents[0].text)["bench"]["name"] == "sim-ecu-bench"
    effective = json.loads(policy.contents[0].text)
    assert set(effective) == {
        "mode",
        "effective_rules",
        "interlocks",
        "time_windows",
        "session",
        "runs",
    }
    assert "principals" not in policy.contents[0].text and "token" not in policy.contents[0].text
    assert sorted(p.name for p in prompts.prompts) == [
        "bench_onboarding",
        "overnight_regression",
        "triage_run",
    ]
    assert "cannot change the policy" in prompt.messages[0].content.text

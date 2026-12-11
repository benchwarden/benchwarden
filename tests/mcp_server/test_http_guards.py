"""HTTP guards: the Host allow-list on every route (DNS rebinding, /admin included), the request
body cap, no-store headers on the admin API and non-finite numbers at the MCP boundary
(MCP-8, SEC-1, SEC-4)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from benchwarden.core.audit import iter_records
from benchwarden.http_guards import MAX_REQUEST_BODY_BYTES
from benchwarden.serve import build_admin_listener, build_http_app
from benchwarden.services.bench import BenchRuntime
from tests.integration.conftest import make_project, start
from tests.mcp_server.test_http_app import (
    INIT,
    MCP_HEADERS,
    admin_token,
    agent_token,
    bearer,
)

LAN = "192.168.1.5"


@pytest.fixture
def rt(tmp_path: Path) -> Iterator[BenchRuntime]:
    runtime = start(make_project(tmp_path), tmp_path / "data")
    yield runtime
    runtime.shutdown()


@pytest.fixture
def client(rt: BenchRuntime) -> Iterator[TestClient]:
    with TestClient(build_http_app(rt, "127.0.0.1", 7341), base_url="http://127.0.0.1:7341") as c:
        yield c


# ------------------------------------------------------------------ Host allow-list
@pytest.mark.parametrize("path", ["/admin/status", "/admin/ui", "/admin/ui/", "/admin/approvals"])
def test_admin_refuses_a_foreign_host(rt: BenchRuntime, client: TestClient, path: str) -> None:
    h = {**bearer(admin_token(rt)), "Host": "evil.example"}
    r = client.get(path, headers=h, follow_redirects=False)
    assert r.status_code == 421
    assert r.json()["code"] == "INVALID_HOST"
    assert "evil.example" not in r.headers.get("location", "")


def test_admin_answers_the_allowed_hosts(rt: BenchRuntime, client: TestClient) -> None:
    h = bearer(admin_token(rt))
    for host in ("127.0.0.1:7341", "localhost:7341", "127.0.0.1", "localhost"):
        r = client.get("/admin/status", headers={**h, "Host": host})
        assert r.status_code == 200, host
    assert client.get("/admin/ui", headers={"Host": "localhost:7341"}).status_code == 200


def test_mcp_and_unknown_paths_refuse_a_foreign_host(rt: BenchRuntime, client: TestClient) -> None:
    h = {**MCP_HEADERS, **bearer(agent_token(rt)), "Host": "evil.example"}
    assert client.post("/mcp", json=INIT, headers=h).status_code == 421
    assert client.get("/nowhere", headers={"Host": "evil.example"}).status_code == 421


def test_lan_bind_answers_its_own_address(rt: BenchRuntime) -> None:
    app = build_http_app(rt, LAN, 7341)
    with TestClient(app, base_url=f"http://{LAN}:7341") as c:
        h = bearer(admin_token(rt))
        assert c.get("/admin/status", headers=h).status_code == 200
        assert c.get("/admin/status", headers={**h, "Host": "127.0.0.1:7341"}).status_code == 200
        r = c.post("/mcp", json=INIT, headers={**MCP_HEADERS, **bearer(agent_token(rt))})
        assert r.status_code == 200
        assert c.get("/admin/status", headers={**h, "Host": "evil.example"}).status_code == 421


def test_stdio_admin_listener_has_the_host_allow_list(rt: BenchRuntime) -> None:
    app = build_admin_listener(rt, "127.0.0.1", 7400)
    with TestClient(app, base_url="http://127.0.0.1:7400") as c:
        h = bearer(admin_token(rt))
        assert c.get("/admin/status", headers=h).status_code == 200
        bad = c.get("/admin/ui/", headers={**h, "Host": "evil.example"}, follow_redirects=False)
        assert bad.status_code == 421
        assert c.get("/admin/status", headers={**h, "Host": "evil.example"}).status_code == 421


# ------------------------------------------------------------------ body cap
def test_oversized_bodies_get_413(rt: BenchRuntime, client: TestClient) -> None:
    big = b"{" + b" " * MAX_REQUEST_BODY_BYTES + b"}"
    mcp = client.post("/mcp", content=big, headers={**MCP_HEADERS, **bearer(agent_token(rt))})
    assert mcp.status_code == 413
    admin = client.post(
        "/admin/mode",
        content=big,
        headers={**bearer(admin_token(rt)), "Content-Type": "application/json"},
    )
    assert admin.status_code == 413


def test_stdio_admin_listener_caps_bodies(rt: BenchRuntime) -> None:
    app = build_admin_listener(rt, "127.0.0.1", 7400)
    with TestClient(app, base_url="http://127.0.0.1:7400") as c:
        big = b"{" + b" " * MAX_REQUEST_BODY_BYTES + b"}"
        r = c.post("/admin/mode", content=big, headers=bearer(admin_token(rt)))
        assert r.status_code == 413


# ------------------------------------------------------------------ admin headers
def test_admin_responses_are_not_cached(rt: BenchRuntime, client: TestClient) -> None:
    h = bearer(admin_token(rt))
    responses = [
        client.get("/admin/status", headers=h),
        client.post("/admin/tokens", json={"principal": "claude-agent"}, headers=h),
        client.get("/admin/status"),  # 401
        client.get("/admin/approvals/apr_00000000", headers=h),  # 404 from the service
        client.get("/admin/no-such-endpoint", headers=h),  # 404 from routing
        client.post("/admin/mode", content=b"{not json", headers=h),  # 400
    ]
    assert [r.status_code for r in responses] == [200, 200, 401, 404, 404, 400]
    for r in responses:
        assert r.headers["cache-control"] == "no-store", r.request.url
        assert r.headers["x-content-type-options"] == "nosniff", r.request.url


# ------------------------------------------------------------------ non-finite numbers
def _call(name: str, arguments: str) -> bytes:
    return (
        '{"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "'
        + name
        + '", "arguments": '
        + arguments
        + "}}"
    ).encode()


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("psu_set", '{"device": "psu1", "channel": "ch1", "voltage": NaN, "current_limit": 1.0}'),
        (
            "psu_set",
            '{"device": "psu1", "channel": "ch1", "voltage": 5.0, "current_limit": Infinity}',
        ),
        ("action_run", '{"name": "flash_ecu", "params": {"image": NaN}}'),
        ("policy_check", '{"op": "psu.set", "device": "psu1", "params": {"voltage": -Infinity}}'),
    ],
)
def test_non_finite_numbers_are_invalid_arguments(
    rt: BenchRuntime, client: TestClient, name: str, arguments: str
) -> None:
    before = len(list(iter_records(rt.data_dir / "audit")))
    h = {**MCP_HEADERS, **bearer(agent_token(rt))}
    r = client.post("/mcp", content=_call(name, arguments), headers=h)
    assert r.status_code == 200
    result = json.loads(r.text)["result"]
    assert result["isError"] is True
    assert "structuredContent" not in result or result["structuredContent"] is None
    assert "finite number" in result["content"][0]["text"]  # validation, not a crash
    assert rt.world is not None and not rt.world.psu_truth("psu1", "ch1").output
    # nothing but the token's own records reached the audit: no decision for the call
    after = list(iter_records(rt.data_dir / "audit"))[before:]
    assert not [rec for rec in after if rec.get("kind") == "decision"]

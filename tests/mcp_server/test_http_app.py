"""The HTTP app: bearer auth before MCP, admin tokens rejected on /mcp, the LAN guard, DNS
rebinding protection and the admin API (MCP-8, SES-1, APR-2, APR-7, EXE-9, CFG-8, SEC-1)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from benchwarden.serve import (
    DISCLAIMER,
    build_http_app,
    check_bind,
    is_loopback,
    transport_security,
)
from benchwarden.services.admin import AdminService
from benchwarden.services.bench import BenchRuntime, StartupError
from benchwarden.services.boards import BoardsService
from benchwarden.services.console import ConsoleService
from benchwarden.services.tokens import admin_token_path
from tests.integration.conftest import make_project, start

INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-11-25",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    },
}
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


@pytest.fixture
def rt(tmp_path: Path) -> Iterator[BenchRuntime]:
    runtime = start(make_project(tmp_path), tmp_path / "data")
    yield runtime
    runtime.shutdown()


@pytest.fixture
def client(rt: BenchRuntime) -> Iterator[TestClient]:
    with TestClient(build_http_app(rt, "127.0.0.1", 7341), base_url="http://127.0.0.1:7341") as c:
        yield c


def admin_token(rt: BenchRuntime) -> str:
    return admin_token_path(rt.data_dir).read_text(encoding="utf-8").strip()


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def agent_token(rt: BenchRuntime, principal: str = "claude-agent") -> str:
    return str(AdminService(rt).token_create("lab-admin", principal)["token"])


# ------------------------------------------------------------------ MCP-8 authentication
def test_mcp_needs_a_valid_token(rt: BenchRuntime, client: TestClient) -> None:
    for headers in (
        {},
        bearer("bwt_00000000_nope"),
        bearer("garbage"),
        {"Authorization": "Basic x"},
    ):
        r = client.post("/mcp", json=INIT, headers={**MCP_HEADERS, **headers})
        assert r.status_code == 401
        assert r.headers["www-authenticate"].startswith("Bearer")


def test_admin_tokens_are_rejected_on_mcp(rt: BenchRuntime, client: TestClient) -> None:
    r = client.post("/mcp", json=INIT, headers={**MCP_HEADERS, **bearer(admin_token(rt))})
    assert r.status_code == 403
    assert "admin API only" in r.json()["error"]


def test_an_agent_token_reaches_mcp(rt: BenchRuntime, client: TestClient) -> None:
    r = client.post("/mcp", json=INIT, headers={**MCP_HEADERS, **bearer(agent_token(rt))})
    assert r.status_code == 200
    assert r.json()["result"]["serverInfo"]["name"] == "benchwarden"


def test_revoked_tokens_and_removed_principals_are_refused(
    rt: BenchRuntime, client: TestClient
) -> None:
    created = AdminService(rt).token_create("lab-admin", "claude-agent")
    AdminService(rt).token_revoke("lab-admin", created["token_id"])
    r = client.post("/mcp", json=INIT, headers={**MCP_HEADERS, **bearer(created["token"])})
    assert r.status_code == 401
    token = agent_token(rt)
    rt.policy = rt.policy.model_copy(
        update={
            "principals": {k: v for k, v in rt.policy.principals.items() if k != "claude-agent"}
        }
    )
    r = client.post("/mcp", json=INIT, headers={**MCP_HEADERS, **bearer(token)})
    assert r.status_code == 401


def test_dns_rebinding_protection(rt: BenchRuntime, client: TestClient) -> None:
    headers = {**MCP_HEADERS, **bearer(agent_token(rt)), "Host": "evil.example:7341"}
    assert client.post("/mcp", json=INIT, headers=headers).status_code == 421


# ------------------------------------------------------------------ LAN guard
ANY = "0.0.0.0"  # noqa: S104 - the address the LAN guard must refuse without TLS


def test_lan_guard() -> None:
    assert is_loopback("127.0.0.1") and is_loopback("::1") and is_loopback("localhost")
    assert not is_loopback(ANY) and not is_loopback("192.168.1.5")
    check_bind("127.0.0.1", tls=False, insecure_lan=False)
    check_bind(ANY, tls=True, insecure_lan=False)
    check_bind(ANY, tls=False, insecure_lan=True)
    with pytest.raises(StartupError, match="needs TLS"):
        check_bind(ANY, tls=False, insecure_lan=False)
    with pytest.raises(StartupError):
        check_bind("192.168.1.5", tls=False, insecure_lan=False)


def test_allowed_hosts_follow_the_bind_address() -> None:
    local = transport_security("127.0.0.1", 7341)
    assert "127.0.0.1:7341" in (local.allowed_hosts or [])
    assert not any("192.168" in h for h in local.allowed_hosts or [])
    lan = transport_security("192.168.1.5", 7341)
    assert "192.168.1.5:7341" in (lan.allowed_hosts or [])
    assert "https://192.168.1.5:7341" in (lan.allowed_origins or [])


# ------------------------------------------------------------------ the admin API
def test_admin_endpoints_need_a_human_admin(rt: BenchRuntime, client: TestClient) -> None:
    assert client.get("/admin/status").status_code == 401
    assert client.get("/admin/status", headers=bearer("bwt_0_x")).status_code == 401
    r = client.get("/admin/status", headers=bearer(agent_token(rt)))
    assert r.status_code == 403 and r.json()["code"] == "ROLE_FORBIDS"
    r = client.get("/admin/status", headers=bearer(admin_token(rt)))
    assert r.status_code == 200 and r.json()["safety_state"] == "NORMAL"


def test_admin_operations(rt: BenchRuntime, client: TestClient) -> None:
    h = bearer(admin_token(rt))
    a = rt.relay_set("stdio-agent", "relays", "K4", "closed").approval_id
    assert a is not None
    pending = client.get("/admin/approvals?status=pending", headers=h).json()
    assert [x["approval_id"] for x in pending] == [a]
    # the console shows the request hash the approval is bound to (ADR-0023)
    row = rt.approvals.get(a)
    assert row is not None and pending[0]["request_hash"] == row.request_hash
    assert client.get(f"/admin/approvals/{a}", headers=h).json()["status"] == "pending"
    assert client.get("/admin/approvals/apr_00000000", headers=h).status_code == 404
    approved = client.post(f"/admin/approvals/{a}/approve", json={"note": "ok"}, headers=h)
    assert approved.json()["status"] == "approved"
    assert client.post(f"/admin/approvals/{a}/deny", headers=h).status_code in (404, 409)
    stop = client.post("/admin/safe-state", json={"reason": "test"}, headers=h).json()
    assert stop["confirmed"] and stop["safety_state"] == "NORMAL"  # manual_admin does not latch
    rt.bench_safe_state("stdio-agent", "e-stop")
    assert client.post("/admin/reset", json={}, headers=h).json() == {"safety_state": "NORMAL"}
    r = client.post("/admin/reset", json={}, headers=h)
    assert r.status_code == 409 and "nothing to reset" in r.json()["error"]
    assert (
        client.post("/admin/mode", json={"mode": "observe"}, headers=h).json()["mode"] == "observe"
    )
    assert client.post("/admin/mode", json={"mode": "turbo"}, headers=h).status_code == 400
    assert client.post("/admin/lock/release", headers=h).json()["released"] is False
    assert client.get("/admin/runs", headers=h).json() == []
    assert client.post("/admin/runs/run_00000001/abort", headers=h).status_code == 400
    assert client.post("/admin/mode", content=b"{not json", headers=h).status_code == 400
    assert client.post("/admin/mode", content=b"[1]", headers=h).status_code == 400


def test_admin_tokens_endpoints(rt: BenchRuntime, client: TestClient) -> None:
    h = bearer(admin_token(rt))
    created = client.post(
        "/admin/tokens", json={"principal": "claude-agent", "label": "ci"}, headers=h
    )
    body = created.json()
    assert body["token"].startswith("bwt_") and body["principal"] == "claude-agent"
    listed = client.get("/admin/tokens", headers=h).json()
    assert body["token_id"] in [t["token_id"] for t in listed]
    assert all("token" not in t for t in listed)
    assert body["token"] not in client.get("/admin/tokens?all=1", headers=h).text
    revoked = client.post(f"/admin/tokens/{body['token_id']}/revoke", headers=h).json()
    assert revoked == {"token_id": body["token_id"], "revoked": True}
    assert client.post("/admin/tokens/tok_00000000/revoke", headers=h).status_code == 400
    bad = client.post("/admin/tokens", json={"principal": "nobody"}, headers=h)
    assert bad.status_code == 403  # not a principal of the policy


def test_policy_reload(rt: BenchRuntime, client: TestClient) -> None:
    """CFG-8: valid → swapped and audited; invalid → rejected and the old policy kept."""
    h = bearer(admin_token(rt))
    assert client.post("/admin/policy/reload", headers=h).json()["changed"] is False
    path = rt.policy_path
    original = path.read_text()
    path.write_text(original.replace("max: 14.5}", "max: 13.0}"))
    r = client.post("/admin/policy/reload", headers=h).json()
    assert r["changed"] is True and r["policy_hash"] != r["old_hash"]
    assert rt.psu_set("stdio-agent", "psu1", "ch1", 14.0, 1.0).error_code == "LIMIT_EXCEEDED"
    records = [x for x in _records(rt) if x["kind"] == "policy_change"]
    assert records[-1]["details"] == {"old_hash": r["old_hash"], "new_hash": r["policy_hash"]}
    path.write_text("kind: Policy\nversion: 1\nname: broken\n")
    bad = client.post("/admin/policy/reload", headers=h)
    assert bad.status_code == 400 and "running policy is kept" in bad.json()["error"]
    assert rt.policy_hash == r["policy_hash"]
    rt.bench_path.write_text(rt.bench_path.read_text().replace("description:", "description: x", 1))
    path.write_text(original)
    changed_bench = client.post("/admin/policy/reload", headers=h)
    assert changed_bench.status_code == 409


def test_admin_ui_page(rt: BenchRuntime, client: TestClient) -> None:
    """APR-7: the page itself holds no data; its calls need the admin token."""
    r = client.get("/admin/ui")
    assert r.status_code == 200 and "BenchWarden admin" in r.text
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert admin_token(rt) not in r.text


@pytest.mark.console_ui
def test_admin_ui_shows_the_disclaimer(client: TestClient) -> None:
    """The served console carries the product disclaimer word for word (its strings live in
    the built app.js, which renders them in the shell footer)."""
    assert DISCLAIMER in client.get("/admin/ui/static/app.js").text


def test_admin_ui_csp_allows_no_inline_code(client: TestClient) -> None:
    """ADR-0023: scripts, styles and fonts load from /admin/ui/static only."""
    csp = client.get("/admin/ui").headers["content-security-policy"]
    assert "unsafe-inline" not in csp and "unsafe-eval" not in csp
    for directive in ("default-src 'none'", "script-src 'self'", "style-src 'self'"):
        assert directive in csp


@pytest.mark.parametrize(
    ("name", "media_type"),
    [
        pytest.param("app.js", "text/javascript", marks=pytest.mark.console_ui),
        ("tokens.css", "text/css"),
        ("barlow-latin-400-normal.woff2", "font/woff2"),
        ("mark.svg", "image/svg+xml"),
    ],
)
def test_admin_ui_static_files(client: TestClient, name: str, media_type: str) -> None:
    r = client.get(f"/admin/ui/static/{name}")
    assert r.status_code == 200 and r.content
    assert r.headers["content-type"].startswith(media_type)
    assert r.headers["x-content-type-options"] == "nosniff"


def test_admin_ui_without_the_console_says_where_it_is(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The open-source build has no console files: /admin/ui explains it, same headers."""
    from benchwarden.admin import api

    monkeypatch.setattr(api, "UI_FILE", tmp_path / "missing.html")
    r = client.get("/admin/ui")
    assert r.status_code == 200 and "not part of this open-source build" in r.text
    assert "benchwarden approvals approve" in r.text
    csp = r.headers["content-security-policy"]
    assert "unsafe-inline" not in csp and "frame-ancestors 'none'" in csp


@pytest.mark.parametrize(
    "name", ["index.html", "api.py", "..%2Fapi.py", "OFL-Barlow.txt", "fonts.css.map", ""]
)
def test_admin_ui_static_serves_only_the_allow_list(client: TestClient, name: str) -> None:
    assert client.get(f"/admin/ui/static/{name}").status_code == 404


def test_audit_unavailable_is_503(rt: BenchRuntime, client: TestClient, monkeypatch: Any) -> None:
    from benchwarden.errors import AuditUnavailable

    h = bearer(admin_token(rt))

    def broken(*a: Any, **kw: Any) -> None:
        raise AuditUnavailable("disk full")

    monkeypatch.setattr(rt.audit, "append", broken)
    assert client.post("/admin/mode", json={"mode": "observe"}, headers=h).status_code == 503
    assert rt.mode == "assisted"


def _records(rt: BenchRuntime) -> list[dict[str, Any]]:
    import json

    from benchwarden.core.audit import audit_files

    rt.audit.flush()
    out: list[dict[str, Any]] = []
    for _, p in audit_files(rt.data_dir / "audit"):
        out += [json.loads(x) for x in p.read_bytes().split(b"\n") if x]
    return out


@pytest.mark.parametrize(
    ("method", "path", "owner", "slow"),
    [
        ("post", "/admin/safe-state", AdminService, "safe_state"),
        ("post", "/admin/reset", AdminService, "reset"),
        ("post", "/admin/runs/run_0000abcd/report", AdminService, "report"),
        ("get", "/admin/audit", ConsoleService, "audit"),
        ("get", "/admin/bench", ConsoleService, "bench"),
        ("get", "/admin/boards", BoardsService, "list"),
        ("get", "/admin/boards/sn-b", BoardsService, "get"),
        ("get", "/admin/boards/sn-b/jobs/job_0123456789ab", BoardsService, "job"),
        ("post", "/admin/policy/reload", AdminService, "policy_reload"),
        ("post", "/admin/boards", BoardsService, "register"),
    ],
)
def test_a_slow_admin_call_does_not_block_the_event_loop(
    rt: BenchRuntime,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    path: str,
    owner: type,
    slow: str,
) -> None:
    """B-I6: blocking admin calls run on worker threads. While one waits (a safe-state can
    take up to its timeout), /admin/status still answers."""
    import threading

    release = threading.Event()
    entered = threading.Event()

    def waits(self: object, *args: Any, **kw: Any) -> dict[str, Any]:
        entered.set()
        release.wait(10)
        return {"ok": True}

    monkeypatch.setattr(owner, slow, waits)
    h = bearer(admin_token(rt))
    with TestClient(build_http_app(rt, "127.0.0.1", 7341), base_url="http://127.0.0.1:7341") as c:
        answers: list[int] = []
        send = c.post if method == "post" else c.get
        kw: dict[str, Any] = {"json": {}} if method == "post" else {}
        worker = threading.Thread(
            target=lambda: answers.append(send(path, headers=h, **kw).status_code)
        )
        worker.start()
        try:
            assert entered.wait(5)
            status = c.get("/admin/status", headers=h)
            assert status.status_code == 200 and not release.is_set() and answers == []
        finally:
            release.set()
            worker.join(10)
    assert answers == [200]

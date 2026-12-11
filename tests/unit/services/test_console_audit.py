"""ConsoleService.audit and GET /admin/audit: full, redacted records after a sequence."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from benchwarden.core.audit import AuditKind
from benchwarden.serve import build_http_app
from benchwarden.services.admin import AdminService
from benchwarden.services.bench import BenchRuntime, ServiceError
from benchwarden.services.console import ConsoleService
from tests.integration.conftest import make_project, start
from tests.mcp_server.test_http_app import admin_token, agent_token, bearer
from tests.unit.audit.helpers import ACTUATION, DENY


@pytest.fixture
def rt(tmp_path: Path) -> Iterator[BenchRuntime]:
    runtime = start(make_project(tmp_path), tmp_path / "data")
    yield runtime
    runtime.shutdown()


def client(rt: BenchRuntime) -> TestClient:
    return TestClient(build_http_app(rt, "127.0.0.1", 7341), base_url="http://127.0.0.1:7341")


def test_audit_route_full_record(rt: BenchRuntime) -> None:
    rt.audit.append(AuditKind.DECISION, principal="agent1", command=ACTUATION, decision=DENY)
    with client(rt) as c:
        assert c.get("/admin/audit", headers=bearer(agent_token(rt))).status_code == 403
        assert c.get("/admin/audit").status_code == 401
        data = c.get("/admin/audit", headers=bearer(admin_token(rt))).json()
    denied = [r for r in data["records"] if r["kind"] == "decision"][-1]
    assert denied["command"]["params"] == {"channel": "ch1", "enabled": True}
    assert denied["decision"]["outcome"] == "deny"
    assert denied["decision"]["reasons"][0]["code"] == "LIMIT_EXCEEDED"
    assert denied["decision"]["reasons"][0]["rule_id"] == "x"
    assert data["last_seq"] == data["records"][-1]["seq"]


def test_audit_after_and_run_filter(rt: BenchRuntime) -> None:
    svc = ConsoleService(rt, AdminService(rt))
    rt.audit.append(AuditKind.SYSTEM, event="a", run_id="run_0000abcd")
    rt.audit.append(AuditKind.SYSTEM, event="b")
    everything = svc.audit("lab-admin")["records"]
    first = everything[0]["seq"]
    later = svc.audit("lab-admin", after=first, limit=1)
    assert [r["seq"] for r in later["records"]] == [first + 1]
    assert later["last_seq"] == first + 1
    run = svc.audit("lab-admin", run_id="run_0000abcd")
    assert [r["event"] for r in run["records"]] == ["a"]
    empty = svc.audit("lab-admin", after=10**6)
    assert empty == {"records": [], "last_seq": 10**6}


def test_audit_route_redacts_token_values(rt: BenchRuntime) -> None:
    value = rt.tokens.create("lab-admin", label=None, by="lab-admin").value
    # The writer scrubs at write time only what it knows. This value is unknown when the
    # record is written and registered afterwards, so only the read-time redact can hide it.
    late = "late-secret-value-123"
    rt.audit.append(AuditKind.SYSTEM, event=f"saw {late} and {value}")
    rt.audit.flush()
    on_disk = "".join(p.read_text() for p in (rt.data_dir / "audit").glob("audit-*.jsonl"))
    assert late in on_disk
    rt.audit.add_secret(late)
    with client(rt) as c:
        text = c.get("/admin/audit", headers=bearer(admin_token(rt))).text
    assert late not in text and value not in text
    assert "saw " in text
    json.loads(text)


def test_audit_limit_bounds(rt: BenchRuntime) -> None:
    with client(rt) as c:
        h = bearer(admin_token(rt))
        assert c.get("/admin/audit?limit=0", headers=h).status_code == 400
        assert c.get("/admin/audit?limit=501", headers=h).status_code == 400
        assert c.get("/admin/audit?limit=500", headers=h).status_code == 200
        assert c.get("/admin/audit?after=x", headers=h).status_code == 400
    with pytest.raises(ServiceError):
        ConsoleService(rt, AdminService(rt)).audit("lab-admin", limit=0)


def test_audit_refuses_a_negative_after(rt: BenchRuntime) -> None:
    """A6."""
    with pytest.raises(ServiceError) as exc:
        ConsoleService(rt, AdminService(rt)).audit("lab-admin", after=-1)
    assert exc.value.code.value == "INVALID_PARAMS"
    with client(rt) as c:
        r = c.get("/admin/audit?after=-5", headers=bearer(admin_token(rt)))
    assert r.status_code == 400 and r.json()["code"] == "INVALID_PARAMS"


def test_audit_last_seq_moves_past_records_the_run_filter_skips(rt: BenchRuntime) -> None:
    """A7: a page shorter than the limit scanned the log to its head, so the next call starts
    there and never scans the records of other runs again."""
    svc = ConsoleService(rt, AdminService(rt))
    rt.audit.append(AuditKind.SYSTEM, event="mine", run_id="run_0000abcd")
    for _ in range(3):
        rt.audit.append(AuditKind.SYSTEM, event="other", run_id="run_0000ffff")
    head = rt.audit.head[0]
    page = svc.audit("lab-admin", run_id="run_0000abcd")
    assert [r["event"] for r in page["records"]] == ["mine"]
    assert page["last_seq"] == head
    assert svc.audit("lab-admin", after=head, run_id="run_0000abcd") == {
        "records": [],
        "last_seq": head,
    }
    full = svc.audit("lab-admin", limit=1)  # a full page: the last record returned
    assert full["last_seq"] == full["records"][0]["seq"] < head

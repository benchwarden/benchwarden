"""ConsoleService.events and GET /admin/events: the console's server-sent stream."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from benchwarden.clock import FakeClock
from benchwarden.core.audit import AuditCursor, AuditKind
from benchwarden.errors import ReasonCode
from benchwarden.serve import build_http_app
from benchwarden.services.admin import AdminService
from benchwarden.services.bench import BenchRuntime, ServiceError
from benchwarden.services.console import ConsoleService
from tests.integration.conftest import make_project, start
from tests.mcp_server.test_http_app import admin_token, agent_token, bearer


@pytest.fixture
def rt(tmp_path: Path) -> Iterator[BenchRuntime]:
    runtime = start(make_project(tmp_path), tmp_path / "data")
    yield runtime
    runtime.shutdown()


class Stop(Exception):
    pass


def drive(
    rt: BenchRuntime,
    token: str,
    ticks: int,
    on_tick: Callable[[int], None] | None = None,
) -> list[str]:
    """Run the stream for `ticks` sleeps on the runtime's FakeClock; return the frames."""
    clock = rt.clock
    assert isinstance(clock, FakeClock)
    actor = rt.tokens.lookup(token)
    assert actor is not None
    svc = ConsoleService(rt, AdminService(rt))
    count = 0

    async def sleep(seconds: float) -> None:
        nonlocal count
        count += 1
        clock.advance(seconds)
        if on_tick:
            on_tick(count)
        if count >= ticks:
            raise Stop

    frames: list[str] = []

    async def run() -> None:
        try:
            async for frame in svc.events(actor, token, sleep=sleep):
                frames.append(frame)
        except Stop:
            pass

    asyncio.run(run())
    return frames


def kinds(frames: list[str], name: str) -> list[dict[str, Any]]:
    prefix = f"event: {name}\ndata: "
    return [json.loads(f[len(prefix) :]) for f in frames if f.startswith(prefix)]


def test_events_sends_status_once_until_change(rt: BenchRuntime) -> None:
    frames = drive(rt, admin_token(rt), 3)
    assert len(kinds(frames, "status")) == 1


def test_events_status_resent_after_change(rt: BenchRuntime) -> None:
    current = rt.status()["mode"]
    other = "observe" if current != "observe" else "assisted"

    def change(n: int) -> None:
        if n == 1:
            AdminService(rt).mode_set("lab-admin", other)

    frames = drive(rt, admin_token(rt), 3, change)
    modes = [s["mode"] for s in kinds(frames, "status")]
    assert modes == [current, other]


def test_events_sends_new_audit_records(rt: BenchRuntime) -> None:
    def add(n: int) -> None:
        if n == 1:
            rt.audit.append(AuditKind.SYSTEM, event="fresh")

    frames = drive(rt, admin_token(rt), 3, add)
    sent = [r for batch in kinds(frames, "audit") for r in batch["records"]]
    assert [r["event"] for r in sent] == ["fresh"]
    assert len(kinds(frames, "audit")) == 1


def test_events_approval_from_audit(rt: BenchRuntime) -> None:
    def add(n: int) -> None:
        if n == 1:
            rt.audit.append(AuditKind.APPROVAL, event="approved", approval_id="apr_missing")

    frames = drive(rt, admin_token(rt), 2, add)
    assert kinds(frames, "approval") == [{"id": "apr_missing", "status": "unknown"}]


def test_events_skips_unknown_run(rt: BenchRuntime) -> None:
    def add(n: int) -> None:
        if n == 1:
            rt.audit.append(AuditKind.RUN, event="queued", run_id="run_0000abcd")

    frames = drive(rt, admin_token(rt), 2, add)
    assert kinds(frames, "run") == []
    assert len(kinds(frames, "audit")) == 1


def test_events_ping_every_15_seconds(rt: BenchRuntime) -> None:
    frames = drive(rt, admin_token(rt), 31)
    assert frames.count(": ping\n\n") == 2


def test_events_end_when_token_revoked(rt: BenchRuntime) -> None:
    token = rt.tokens.lookup(admin_token(rt))
    assert token is not None
    issued = rt.tokens.create("lab-admin", label="temp", by="lab-admin")
    ticks_after_revoke: list[int] = []

    def revoke(n: int) -> None:
        if n == 2:
            rt.tokens.revoke(issued.id, by="lab-admin")
        elif n > 2:
            ticks_after_revoke.append(n)

    frames = drive(rt, issued.value, 50, revoke)
    assert ticks_after_revoke == []  # the stream ended on the tick after the revoke
    assert len(kinds(frames, "status")) == 1


def test_events_needs_admin(rt: BenchRuntime) -> None:
    with TestClient(build_http_app(rt, "127.0.0.1", 7341), base_url="http://127.0.0.1:7341") as c:
        assert c.get("/admin/events").status_code == 401
        assert c.get("/admin/events", headers=bearer("nope")).status_code == 401
        assert c.get("/admin/events", headers=bearer(agent_token(rt))).status_code == 403


def test_events_do_not_touch_the_token_after_start(
    rt: BenchRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = admin_token(rt)
    calls: list[str] = []
    original = rt.store.touch_token

    def spy(token_id: str, at: Any) -> bool:
        calls.append(token_id)
        return original(token_id, at)

    monkeypatch.setattr(rt.store, "touch_token", spy)
    frames = drive(rt, token, 4)  # drive() authenticates once itself
    assert len(calls) == 1
    assert len(kinds(frames, "status")) == 1


def test_events_failed_tick_sends_one_error_frame_and_ends(
    rt: BenchRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(self: ConsoleService, *args: Any) -> Any:
        raise RuntimeError("secret internal detail")

    monkeypatch.setattr(ConsoleService, "_tick", boom)
    frames = drive(rt, admin_token(rt), 5)
    assert frames == ['event: error\ndata: {"message": "The event stream stopped."}\n\n']


def test_events_read_only_the_new_audit_bytes_each_tick(
    rt: BenchRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stream keeps one cursor: after the first tick, a tick reads only what was
    appended since the last one, never the whole day file again."""
    reads: list[int] = []
    cursors: list[AuditCursor] = []
    original = AuditCursor.read

    def spy(self: AuditCursor, limit: int, filt: Any = None) -> list[dict[str, Any]]:
        if self not in cursors:
            cursors.append(self)
        before = self.bytes_read
        out = original(self, limit, filt)
        reads.append(self.bytes_read - before)
        return out

    sizes: list[int] = []

    def add(n: int) -> None:
        if n == 2:
            rt.audit.flush()
            path = cursors[0].path
            assert path is not None
            sizes.append(path.stat().st_size)
            rt.audit.append(AuditKind.SYSTEM, event="fresh")
            rt.audit.flush()
            sizes.append(path.stat().st_size)

    monkeypatch.setattr(AuditCursor, "read", spy)
    frames = drive(rt, admin_token(rt), 4, add)
    assert len(cursors) == 1  # one cursor for the whole stream
    assert reads[0] > 0  # the first tick finds its place in the day file
    assert reads[1] == 0  # nothing new
    assert reads[2] == sizes[1] - sizes[0]  # only the appended record
    assert reads[3] == 0
    sent = [r for batch in kinds(frames, "audit") for r in batch["records"]]
    assert [r["event"] for r in sent] == ["fresh"]


def test_events_run_frame_from_a_real_run(rt: BenchRuntime) -> None:
    """A14: a run that really ran gives a `run` frame with its status and counters."""
    from tests.unit.cli.test_cli_runs import one_run

    ran: list[str] = []

    def run(n: int) -> None:
        if n == 1:
            ran.append(one_run(rt))

    frames = drive(rt, admin_token(rt), 3, run)
    [run_id] = ran
    updates = [f for f in kinds(frames, "run") if f["id"] == run_id]
    assert updates and updates[-1]["status"] == "completed"
    assert set(updates[-1]) == {"id", "status", "counters"}
    assert updates[-1]["counters"]


def test_events_end_with_one_error_frame_when_the_role_is_gone(
    rt: BenchRuntime, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A13: the principal is no admin any more (a policy reload changed its role). The stream
    sends one error frame and ends; the log says so at info, without a traceback."""
    gone: list[bool] = []
    require = AdminService.require_admin

    def downgraded(self: AdminService, who: str) -> None:
        if gone:
            raise ServiceError(ReasonCode.ROLE_FORBIDS, f"{who} is not a human admin.")
        require(self, who)

    def downgrade(n: int) -> None:
        if n == 1:
            gone.append(True)

    monkeypatch.setattr(AdminService, "require_admin", downgraded)
    caplog.set_level(logging.INFO, logger="benchwarden.services.console")
    frames = drive(rt, admin_token(rt), 10, downgrade)
    assert frames[-1] == 'event: error\ndata: {"message": "The event stream stopped."}\n\n'
    assert len(kinds(frames, "error")) == 1 and len(kinds(frames, "status")) == 1
    [logged] = [r for r in caplog.records if r.name == "benchwarden.services.console"]
    assert logged.levelno == logging.INFO and logged.exc_info is None
    assert "not a human admin" in logged.getMessage()


def test_events_route_headers(rt: BenchRuntime, monkeypatch: pytest.MonkeyPatch) -> None:
    """A15: an event stream, never cached, never buffered by a proxy."""

    async def one(self: ConsoleService, actor: Any, token: Any = None) -> AsyncIterator[str]:
        yield ": ping\n\n"

    monkeypatch.setattr(ConsoleService, "events", one)
    with TestClient(build_http_app(rt, "127.0.0.1", 7341), base_url="http://127.0.0.1:7341") as c:
        r = c.get("/admin/events", headers=bearer(admin_token(rt)))
    assert r.status_code == 200 and r.text == ": ping\n\n"
    assert r.headers["content-type"].startswith("text/event-stream")
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["x-accel-buffering"] == "no"

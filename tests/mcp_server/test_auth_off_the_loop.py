"""The bearer checks of MCP and the admin API run on a worker thread (Ruling 42). A token
lookup records the token's use, a state.db write with fsync. A slow one must not stall the
event loop that serves every other request. The move must keep the checks as strict."""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import pytest

from benchwarden.core.store import Store
from benchwarden.serve import build_http_app
from benchwarden.services.bench import BenchRuntime
from tests.mcp_server.helpers import ADMIN, OTHER, new_runtime, serve_http


@dataclass
class Live:
    base: str
    rt: BenchRuntime


@pytest.fixture
def live(tmp_path: Path) -> Iterator[Live]:
    rt = new_runtime(tmp_path)
    try:
        with serve_http(lambda port: build_http_app(rt, "127.0.0.1", port)) as base:
            yield Live(base, rt)
    finally:
        rt.shutdown()


def _get(url: str, token: str, timeout: float) -> int:
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})  # noqa: S310
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - loopback
            return int(resp.status)
    except urllib.error.HTTPError as exc:
        return int(exc.code)


def _mcp_ping(base: str, token: str, timeout: float) -> int:
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode("utf-8")
    req = urllib.request.Request(  # noqa: S310 - loopback URL of the test server
        f"{base}/mcp",
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            return int(resp.status)
    except urllib.error.HTTPError as exc:
        return int(exc.code)


def test_a_slow_token_write_on_mcp_does_not_stall_other_requests(
    live: Live, monkeypatch: pytest.MonkeyPatch
) -> None:
    slow = live.rt.tokens.create(OTHER, label="slow", by="system")
    other = live.rt.tokens.create(OTHER, label="other", by="system")
    admin = live.rt.tokens.create(ADMIN, label="admin", by="system")
    entered, release = threading.Event(), threading.Event()
    real = Store.touch_token

    def touch_token(self: Store, token_id: str, at: datetime) -> bool:
        if token_id == slow.id:  # one request's bookkeeping write hangs (a slow fsync, say)
            entered.set()
            release.wait(30)
        return real(self, token_id, at)

    monkeypatch.setattr(Store, "touch_token", touch_token)
    statuses: list[int] = []
    stuck = threading.Thread(
        target=lambda: statuses.append(_mcp_ping(live.base, slow.value, 60)), daemon=True
    )
    stuck.start()
    try:
        assert entered.wait(10), "the slow request never reached its token write"
        t0 = time.monotonic()
        assert _mcp_ping(live.base, other.value, 10) != 401  # MCP still answers
        assert _get(f"{live.base}/admin/status", admin.value, 10) == 200  # and the admin API
        assert time.monotonic() - t0 < 10
        assert stuck.is_alive()  # the slow request is still waiting meanwhile
    finally:
        release.set()
        stuck.join(30)
    assert statuses and statuses[0] != 401  # the slow request passed auth once released


def test_a_revoked_token_gets_401_on_admin_and_mcp(live: Live) -> None:
    admin = live.rt.tokens.create(ADMIN, label="admin", by="system")
    agent = live.rt.tokens.create(OTHER, label="agent", by="system")
    assert _get(f"{live.base}/admin/status", admin.value, 10) == 200
    assert _mcp_ping(live.base, agent.value, 10) != 401
    live.rt.tokens.revoke(admin.id, by="system")
    live.rt.tokens.revoke(agent.id, by="system")
    assert _get(f"{live.base}/admin/status", admin.value, 10) == 401
    assert _mcp_ping(live.base, agent.value, 10) == 401
    assert _get(f"{live.base}/admin/status", "bw_not_a_token", 10) == 401

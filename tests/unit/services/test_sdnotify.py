"""systemd sd_notify (EXE-8): READY/WATCHDOG/STOPPING to a mocked notify socket; a no-op
outside systemd."""

from __future__ import annotations

import socket
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from benchwarden.serve import attach_systemd
from benchwarden.services.bench import BenchRuntime
from benchwarden.services.sdnotify import SdNotify
from tests.integration.conftest import make_project, start

pytestmark = pytest.mark.posix_only


@pytest.fixture
def systemd() -> Iterator[tuple[str, socket.socket]]:
    """A datagram socket standing in for systemd's notify socket (short path for AF_UNIX)."""
    with tempfile.TemporaryDirectory(prefix="bw") as d:
        path = str(Path(d) / "n")
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        sock.bind(path)
        sock.settimeout(2)
        yield path, sock
        sock.close()


def received(sock: socket.socket) -> list[str]:
    out = []
    sock.settimeout(0.2)
    try:
        while True:
            out.append(sock.recv(256).decode())
    except TimeoutError:
        return out


def test_no_systemd_no_notifier() -> None:
    assert SdNotify.from_env({}) is None
    n = SdNotify.from_env({"NOTIFY_SOCKET": "/x", "WATCHDOG_USEC": "abc"})
    assert n is not None and n.watchdog_s is None


def test_abstract_namespace_and_watchdog_owner() -> None:
    n = SdNotify.from_env({"NOTIFY_SOCKET": "@bw", "WATCHDOG_USEC": "4000000"}, pid=7)
    assert n is not None and n.address == "\0bw" and n.watchdog_s == 4.0
    other = SdNotify.from_env(
        {"NOTIFY_SOCKET": "/x", "WATCHDOG_USEC": "4000000", "WATCHDOG_PID": "1"}, pid=7
    )
    assert other is not None and other.watchdog_s is None  # the watchdog is another process's
    mine = SdNotify.from_env(
        {"NOTIFY_SOCKET": "/x", "WATCHDOG_USEC": "4000000", "WATCHDOG_PID": "7"}, pid=7
    )
    assert mine is not None and mine.watchdog_s == 4.0


def test_ready_watchdog_stopping(systemd: tuple[str, socket.socket]) -> None:
    path, sock = systemd
    n = SdNotify.from_env({"NOTIFY_SOCKET": path, "WATCHDOG_USEC": "2000000"})
    assert n is not None
    assert n.ready()
    assert n.watchdog_tick(100.0)  # first tick pings
    assert not n.watchdog_tick(100.5)  # under half the 2 s interval
    assert n.watchdog_tick(101.0)
    assert n.stopping()
    assert received(sock) == ["READY=1", "WATCHDOG=1", "WATCHDOG=1", "STOPPING=1"]


def test_a_failing_socket_never_raises(caplog: pytest.LogCaptureFixture) -> None:
    n = SdNotify("/nonexistent/notify", 1.0)
    assert not n.ready() and not n.stopping()
    assert len([r for r in caplog.records if "sd_notify" in r.message]) == 1  # warned once
    assert not SdNotify("/x", None).watchdog_tick(1.0)


def test_the_lease_watchdog_pings_systemd(
    tmp_path: Path, systemd: tuple[str, socket.socket]
) -> None:
    path, sock = systemd
    rt: BenchRuntime = start(make_project(tmp_path), tmp_path / "data")
    try:
        n = attach_systemd(rt, {"NOTIFY_SOCKET": path, "WATCHDOG_USEC": "1000000"})
        assert n is not None
        rt.watchdog.check_once()  # one watchdog tick
        rt.clock.advance(0.6)  # type: ignore[attr-defined]  # FakeClock
        rt.watchdog.check_once()
        assert received(sock) == ["WATCHDOG=1", "WATCHDOG=1"]
        assert attach_systemd(rt, {}) is None
    finally:
        rt.shutdown()

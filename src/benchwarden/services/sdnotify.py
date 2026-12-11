"""systemd `sd_notify` support (EXE-8, ADR-0021). Stdlib only; a no-op outside systemd.

Under a `Type=notify` unit, systemd sets `NOTIFY_SOCKET` (a datagram socket path, `@` for the
abstract namespace) and, with `WatchdogSec=`, `WATCHDOG_USEC` (and `WATCHDOG_PID`). BenchWarden
sends:

- `READY=1` once the server listens;
- `WATCHDOG=1` from the **lease watchdog thread** at half the watchdog interval, so a hung
  watchdog (the thread that turns an abandoned, energized bench safe) stops the pings and
  systemd restarts the service, which boots into safe-state (safe-on-boot);
- `STOPPING=1` when the shutdown sequence starts.

Sending never raises: a failure is logged once and the server carries on. This is local IPC on a
Unix socket, not a network connection (SEC-5).
"""

from __future__ import annotations

import logging
import os
import socket
from collections.abc import Mapping

log = logging.getLogger(__name__)


class SdNotify:
    """Messages to the systemd notify socket. Build it with `SdNotify.from_env()`."""

    def __init__(self, address: str, watchdog_s: float | None) -> None:
        self.address = address
        self.watchdog_s = watchdog_s
        self._last_ping: float | None = None
        self._warned = False

    @classmethod
    def from_env(
        cls, env: Mapping[str, str] | None = None, *, pid: int | None = None
    ) -> SdNotify | None:
        """The notifier for this process, or None when not started by systemd (or on a
        platform without Unix datagram sockets)."""
        env = os.environ if env is None else env
        path = env.get("NOTIFY_SOCKET", "")
        if not path or not hasattr(socket, "AF_UNIX"):
            return None
        address = "\0" + path[1:] if path.startswith("@") else path
        watchdog_s: float | None = None
        usec = env.get("WATCHDOG_USEC", "")
        owner = env.get("WATCHDOG_PID", "")
        mine = owner == "" or owner == str(os.getpid() if pid is None else pid)
        if usec.isdigit() and int(usec) > 0 and mine:
            watchdog_s = int(usec) / 1_000_000
        return cls(address, watchdog_s)

    def notify(self, state: str) -> bool:
        """Send one state line (e.g. `READY=1`). Returns whether it was sent; never raises."""
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
                sock.connect(self.address)
                sock.sendall(state.encode("utf-8"))
        except OSError as exc:
            if not self._warned:
                log.warning("sd_notify: could not send %s to systemd (%s)", state, exc)
                self._warned = True
            return False
        return True

    def ready(self) -> bool:
        return self.notify("READY=1")

    def stopping(self) -> bool:
        return self.notify("STOPPING=1")

    def watchdog_tick(self, now: float) -> bool:
        """Called on every lease-watchdog tick with the monotonic time: pings at half the
        interval. Returns whether it pinged."""
        if self.watchdog_s is None:
            return False
        if self._last_ping is not None and now - self._last_ping < self.watchdog_s / 2:
            return False
        self._last_ping = now
        return self.notify("WATCHDOG=1")

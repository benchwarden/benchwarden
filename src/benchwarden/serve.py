"""`benchwarden serve`: process composition and transports (ARCHITECTURE §3, §12; MCP-1, MCP-8).

- **stdio**: MCP over stdin/stdout for the configured principal; the admin API still listens on
  127.0.0.1:7341 (or the next free port). Stdin EOF (the agent went away) expires the
  principal's lease at once (SES-5): safe-state if it held an energized bench, then the shutdown
  sequence, then exit. Nothing but MCP JSON-RPC ever goes to stdout (NFR-OBS-1).
- **http**: one Starlette app with the MCP Streamable HTTP endpoint at `/mcp` (stateless, JSON
  responses; sessions are BenchWarden's, keyed by principal, ADR-0003) behind the bearer
  middleware, and the admin API at `/admin`. Default bind 127.0.0.1:7341. A non-loopback bind
  needs `--tls-cert/--tls-key` or `--insecure-lan` (a loud warning and an audit record).
  DNS-rebinding protection stays on, with allowed hosts derived from the bind address; the same
  Host allow-list and a 1 MiB request body cap guard every route, /admin included, and the
  stdio-mode admin listener (`http_guards`).
- SIGINT/SIGTERM (and Ctrl+Break on Windows) stop the transports; then the runtime's shutdown
  runs (safe-state, audit flush). uvicorn's own signal capture is disabled because it would
  re-raise the signal and kill the process before the safe-state.
- `<data_dir>/run/server.json` tells the CLI where the admin API is; it is removed on exit.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import logging
import os
import signal
import socket
import sys
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import anyio
import uvicorn
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.routing import Mount

from benchwarden import __version__
from benchwarden.admin.api import build_admin_app
from benchwarden.disclaimer import DISCLAIMER
from benchwarden.http_guards import guards
from benchwarden.mcp_server.auth import BearerAuth
from benchwarden.mcp_server.server import build_server, http_principal, stdio_principal
from benchwarden.private_fs import make_private_dir, write_private_text
from benchwarden.services.bench import BenchRuntime, StartupError
from benchwarden.services.sdnotify import SdNotify

log = logging.getLogger(__name__)

DEFAULT_PORT = 7341
PORT_TRIES = 20


# ------------------------------------------------------------------ logging (NFR-OBS-1)
class JsonFormatter(logging.Formatter):
    """One JSON object per line: ts, level, logger, msg (and exc)."""

    def format(self, record: logging.LogRecord) -> str:
        out: dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created))
            + f".{int(record.msecs):03d}Z",
            "level": record.levelname.lower(),
            "logger": record.name,
            "msg": record.getMessage(),
        }
        if record.exc_info:
            out["exc"] = self.formatException(record.exc_info)
        return json.dumps(out, ensure_ascii=False)


def configure_logging(level: str = "info") -> None:
    """JSON logs to stderr only. Call before anything else logs (the MCP SDK configures logging
    on first use and leaves an already configured root logger alone)."""
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    for old in list(root.handlers):
        root.removeHandler(old)
    root.addHandler(handler)
    root.setLevel(level.upper())


def banner(transport: str, where: str) -> None:
    """The startup banner with the disclaimer (CLI-6): JSON lines on stderr, whatever the log
    level, so stderr stays machine-readable (NFR-OBS-1)."""
    formatter = JsonFormatter()
    for text in (f"BenchWarden {__version__} serving over {transport} ({where}).", DISCLAIMER):
        record = logging.LogRecord(
            "benchwarden.banner", logging.INFO, __file__, 0, text, None, None
        )
        sys.stderr.write(formatter.format(record) + "\n")
    sys.stderr.flush()


# ------------------------------------------------------------------ server.json
def server_info_path(data_dir: Path) -> Path:
    return data_dir / "run" / "server.json"


def write_server_info(data_dir: Path, info: dict[str, Any]) -> None:
    """Write `<data_dir>/run/server.json` (0600 in a 0700 directory on POSIX)."""
    path = server_info_path(data_dir)
    make_private_dir(path.parent)
    write_private_text(path, json.dumps(info, indent=2))


def remove_server_info(data_dir: Path) -> None:
    with contextlib.suppress(OSError):
        server_info_path(data_dir).unlink()


# ------------------------------------------------------------------ network helpers
def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def bind_socket(host: str, port: int, tries: int = 1) -> socket.socket:
    """A listening socket on host:port (or the next free port, `tries` ports in total)."""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    last: OSError | None = None
    for candidate in range(port, port + tries):
        sock = socket.socket(family, socket.SOCK_STREAM)
        if os.name == "posix":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host, candidate))
        except OSError as exc:
            sock.close()
            last = exc
            continue
        sock.listen(128)
        return sock
    raise StartupError(f"no free port from {port} on {host}: {last}")


def transport_security(host: str, port: int) -> TransportSecuritySettings:
    """DNS-rebinding protection with the hosts a client can legitimately use."""
    names = {"127.0.0.1", "localhost", "[::1]"}
    if not is_loopback(host):
        names.add(host if ":" not in host else f"[{host}]")
        if host in ("0.0.0.0", "::"):  # noqa: S104 - an explicit, guarded LAN bind
            names.add(socket.gethostname())
            with contextlib.suppress(OSError):
                names.update(socket.gethostbyname_ex(socket.gethostname())[2])
    hosts = [f"{n}:{port}" for n in sorted(names)] + sorted(names)
    origins = [f"{s}://{h}" for s in ("http", "https") for h in hosts]
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True, allowed_hosts=hosts, allowed_origins=origins
    )


class Uvicorn(uvicorn.Server):
    """uvicorn without its own signal capture: BenchWarden stops it and then runs safe-state."""

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


def _on_signals(stop: Callable[[str], None]) -> None:
    """Call stop(reason) on SIGINT/SIGTERM (and SIGBREAK on Windows), from the main thread."""
    sigs = [signal.SIGINT, signal.SIGTERM] + (
        [signal.SIGBREAK] if hasattr(signal, "SIGBREAK") else []
    )
    for sig in sigs:
        signal.signal(sig, lambda s, _f: stop(f"signal {signal.Signals(s).name}"))


# ------------------------------------------------------------------ systemd (EXE-8)
def attach_systemd(runtime: BenchRuntime, env: dict[str, str] | None = None) -> SdNotify | None:
    """The systemd notifier when started by systemd (else None). With `WatchdogSec=`, the lease
    watchdog thread pings systemd, so a hung watchdog gets the service restarted."""
    notifier = SdNotify.from_env(env)
    if notifier is not None and notifier.watchdog_s is not None:
        runtime.watchdog.add_check(lambda: notifier.watchdog_tick(runtime.clock.monotonic()))
    return notifier


# ------------------------------------------------------------------ stdio
@dataclass
class _Stop:
    reason: str = "stdio EOF"
    requested: bool = False


def build_admin_listener(runtime: BenchRuntime, host: str, port: int) -> Starlette:
    """The stdio mode's admin listener: the admin API at /admin behind the same Host
    allow-list and body cap as the HTTP transport (`http_guards`)."""
    return Starlette(
        routes=[Mount("/admin", build_admin_app(runtime))],
        middleware=guards(transport_security(host, port).allowed_hosts),
    )


def serve_stdio(
    runtime: BenchRuntime,
    principal: str,
    *,
    admin_host: str = "127.0.0.1",
    admin_port: int = DEFAULT_PORT,
) -> str:
    """Serve MCP over stdio until EOF or a signal; then expire the lease and shut down.
    Returns the stop reason."""
    runtime.principal(principal)  # an unknown principal fails before anything is served
    sock = bind_socket(admin_host, admin_port, PORT_TRIES)
    admin_port_actual = sock.getsockname()[1]
    admin_url = f"http://{admin_host}:{admin_port_actual}/admin"
    stop = _Stop()

    async def main() -> None:
        mcp = build_server(
            runtime,
            principal_of=stdio_principal(principal),
            kind="stdio",
            default_principal=principal,
        )
        admin = build_admin_listener(runtime, admin_host, admin_port_actual)
        uv = Uvicorn(uvicorn.Config(admin, log_config=None, lifespan="off", access_log=False))
        async with anyio.create_task_group() as tg:
            tg.start_soon(uv.serve, [sock])
            with anyio.CancelScope() as scope:
                loop = asyncio.get_running_loop()

                def request_stop(reason: str) -> None:
                    stop.reason, stop.requested = reason, True
                    loop.call_soon_threadsafe(scope.cancel)

                with contextlib.suppress(ValueError):  # not the main thread (tests)
                    _on_signals(request_stop)
                await mcp.run_stdio_async()
            uv.should_exit = True

    write_server_info(
        runtime.data_dir,
        {
            "pid": os.getpid(),
            "transport": "stdio",
            "admin_url": admin_url,
            "principal": principal,
            "bench": runtime.bench.name,
            "version": __version__,
        },
    )
    banner("stdio", f"principal {principal}, admin API {admin_url}")
    systemd = attach_systemd(runtime)
    if systemd is not None:
        systemd.ready()
    try:
        anyio.run(main)
    finally:
        if systemd is not None:
            systemd.stopping()
        expire_stdio_session(runtime, principal)
        runtime.shutdown(stop.reason)
        remove_server_info(runtime.data_dir)
    return stop.reason


def expire_stdio_session(runtime: BenchRuntime, principal: str) -> None:
    """Stdio EOF = immediate lease expiry (SES-5): safe-state first if the session held an
    energized bench, then the lease record."""
    session = runtime.sessions.expire_now(principal)
    if session is None:
        return
    runtime._on_lease_expired(session)
    runtime.sessions.record_expiry(session)


# ------------------------------------------------------------------ http
def check_bind(host: str, tls: bool, insecure_lan: bool) -> None:
    """The LAN guard (MCP-8). Raises StartupError for an unprotected non-loopback bind."""
    if is_loopback(host) or tls:
        return
    if not insecure_lan:
        raise StartupError(
            f"Binding to {host} exposes the bench on the network, so it needs TLS.",
            hint="Pass --tls-cert and --tls-key, or --insecure-lan if you accept plain HTTP.",
        )


def build_http_app(runtime: BenchRuntime, host: str, port: int) -> Starlette:
    """MCP at /mcp (behind the bearer middleware) and the admin API at /admin, both behind the
    Host allow-list and the request body cap (`http_guards`)."""
    mcp = build_server(runtime, principal_of=http_principal, kind="http")
    security = transport_security(host, port)
    mcp_app = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        json_response=True,
        transport_security=security,
        host=host,
    )

    def role_of(name: str) -> str | None:
        entry = runtime.policy.principals.get(name)
        return None if entry is None else str(entry.role)

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        async with mcp.session_manager.run():
            yield

    return Starlette(
        routes=[Mount("/admin", build_admin_app(runtime)), Mount("/", mcp_app)],
        middleware=[
            *guards(security.allowed_hosts),
            Middleware(BearerAuth, verify=runtime.tokens.verify, role_of=role_of),
        ],
        lifespan=lifespan,
    )


def serve_http(
    runtime: BenchRuntime,
    *,
    host: str = "127.0.0.1",
    port: int = DEFAULT_PORT,
    tls_cert: Path | None = None,
    tls_key: Path | None = None,
    insecure_lan: bool = False,
) -> str:
    """Serve MCP + admin over HTTP(S) until a signal; then shut down. Returns the stop reason."""
    tls = tls_cert is not None and tls_key is not None
    if (tls_cert is None) != (tls_key is None):
        raise StartupError("--tls-cert and --tls-key must be given together.")
    check_bind(host, tls, insecure_lan)
    if insecure_lan and not tls and not is_loopback(host):
        log.warning("INSECURE: serving plain HTTP on %s; bearer tokens travel unencrypted", host)
        runtime.record_system("insecure_lan", {"host": host, "port": port})
    sock = bind_socket(host, port)
    actual = sock.getsockname()[1]
    scheme = "https" if tls else "http"
    local = "127.0.0.1" if not is_loopback(host) and ":" not in host else host
    app = build_http_app(runtime, host, actual)
    uv = Uvicorn(
        uvicorn.Config(
            app,
            log_config=None,
            ssl_certfile=str(tls_cert) if tls_cert else None,
            ssl_keyfile=str(tls_key) if tls_key else None,
            access_log=False,
        )
    )
    stop = {"reason": "stopped"}

    def request_stop(reason: str) -> None:
        stop["reason"] = reason
        uv.should_exit = True

    with contextlib.suppress(ValueError):  # not the main thread (tests)
        _on_signals(request_stop)
    write_server_info(
        runtime.data_dir,
        {
            "pid": os.getpid(),
            "transport": "http",
            "mcp_url": f"{scheme}://{local}:{actual}/mcp",
            "admin_url": f"{scheme}://{local}:{actual}/admin",
            "bench": runtime.bench.name,
            "version": __version__,
        },
    )
    banner("http", f"{scheme}://{host}:{actual}/mcp")
    systemd = attach_systemd(runtime)
    if systemd is not None:
        systemd.ready()
    try:
        anyio.run(uv.serve, [sock])
    finally:
        if systemd is not None:
            systemd.stopping()
        runtime.shutdown(stop["reason"])
        remove_server_info(runtime.data_dir)
    return stop["reason"]

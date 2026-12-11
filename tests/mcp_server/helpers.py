"""In-memory MCP client helpers over a BenchRuntime on the simulator (FakeClock, no threads)."""

from __future__ import annotations

import threading
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, TypeVar

import anyio
import uvicorn
from mcp import Client
from mcp.server import MCPServer
from mcp.types import CallToolResult

from benchwarden.mcp_server.server import build_server, stdio_principal
from benchwarden.serve import Uvicorn, bind_socket
from benchwarden.services.bench import BenchRuntime
from tests.integration.conftest import make_project, start

AGENT = "stdio-agent"
OTHER = "claude-agent"
ADMIN = "lab-admin"
T = TypeVar("T")


def server_for(rt: BenchRuntime, principal: str = AGENT) -> MCPServer:
    return build_server(
        rt, principal_of=stdio_principal(principal), kind="stdio", default_principal=principal
    )


def with_client(server: MCPServer, body: Callable[[Client], Awaitable[T]]) -> T:
    async def main() -> T:
        async with Client(server, mode="legacy") as client:
            return await body(client)

    return anyio.run(main)


def call(server: MCPServer, tool: str, args: dict[str, Any] | None = None) -> CallToolResult:
    return with_client(server, lambda c: c.call_tool(tool, args or {}))


def calls(server: MCPServer, steps: list[tuple[str, dict[str, Any]]]) -> list[CallToolResult]:
    async def body(c: Client) -> list[CallToolResult]:
        return [await c.call_tool(name, args) for name, args in steps]

    return with_client(server, body)


def text(result: CallToolResult) -> str:
    first = result.content[0]
    return str(getattr(first, "text", ""))


def env(result: CallToolResult) -> dict[str, Any]:
    assert result.structured_content is not None, text(result)
    return dict(result.structured_content)


def new_runtime(tmp_path: Path, **kw: Any) -> BenchRuntime:
    return start(make_project(tmp_path), tmp_path / "data", **kw)


@contextmanager
def serve_http(make_app: Callable[[int], Any]) -> Iterator[str]:
    """Serve `make_app(port)` with uvicorn on a free loopback port in a thread. Yields the base
    URL (`http://127.0.0.1:<port>`); stops the server on exit."""
    sock = bind_socket("127.0.0.1", 0)
    port = int(sock.getsockname()[1])
    config = uvicorn.Config(
        make_app(port), log_config=None, access_log=False, timeout_graceful_shutdown=2
    )
    server = Uvicorn(config)
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(10)

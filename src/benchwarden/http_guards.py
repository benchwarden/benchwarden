"""ASGI guards in front of every HTTP listener (/mcp and /admin): Host allow-list, body cap.

- **Host allow-list** (DNS rebinding): a browser page on `evil.example` that re-resolves its own
  name to 127.0.0.1 sends `Host: evil.example`. Only the hosts a client can legitimately use
  (the same list as the MCP transport security, `serve.transport_security`) are let through;
  anything else gets 421 before routing, auth or redirects, so `/admin/ui/` can never redirect
  to the attacker's host.
- **Body cap**: request bodies above `MAX_REQUEST_BODY_BYTES` get 413 before the app reads
  them, so a huge tool argument never reaches validation, the services or the audit.

Both are pure ASGI middlewares (no `BaseHTTPMiddleware`), so streaming responses are untouched.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable

from mcp.server.transport_security import RequestBodyLimitMiddleware
from starlette.datastructures import Headers
from starlette.middleware import Middleware
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

log = logging.getLogger(__name__)

MAX_REQUEST_BODY_BYTES = 1024 * 1024


class HostAllowList:
    """Answer 421 to any HTTP request whose Host header is not in `allowed_hosts`."""

    def __init__(self, app: ASGIApp, allowed_hosts: Iterable[str]) -> None:
        self.app = app
        self.allowed = frozenset(h.lower() for h in allowed_hosts)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        host = Headers(scope=scope).get("host", "").lower()
        if host in self.allowed:
            await self.app(scope, receive, send)
            return
        log.warning("refused a request with an unexpected Host header")  # value is untrusted
        response = JSONResponse(
            {
                "error": "The request's Host header is not one this server answers to.",
                "code": "INVALID_HOST",
                "hint": "Connect with the address the server was started on, e.g. 127.0.0.1.",
            },
            status_code=421,
        )
        await response(scope, receive, send)


def guards(allowed_hosts: Iterable[str]) -> list[Middleware]:
    """The outermost middlewares of an HTTP app: Host allow-list, then the body cap."""
    return [
        Middleware(HostAllowList, allowed_hosts=list(allowed_hosts)),
        Middleware(RequestBodyLimitMiddleware, max_body_size=MAX_REQUEST_BODY_BYTES),
    ]

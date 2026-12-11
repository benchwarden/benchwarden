"""HTTP bearer authentication in front of the MCP app (MCP-8, SES-1, ARCHITECTURE §12).

A pure ASGI middleware checks `Authorization: Bearer <token>` on every request under the MCP
path *before* the MCP app sees it:
- missing, malformed, unknown or revoked token → 401 (with `WWW-Authenticate: Bearer`)
- a token whose principal is no longer in the policy → 401
- a token of an `admin`-role principal → 403: admin tokens are for the admin API only
Otherwise the principal name is put into the request state (`request.state.principal`) and into
a context variable for handlers that get no request (resources). The token itself is never
logged or echoed.
"""

from __future__ import annotations

import contextvars
import json
import logging
from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any

import anyio

log = logging.getLogger(__name__)

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

CURRENT_PRINCIPAL: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "benchwarden_principal", default=None
)

Verify = Callable[[str], str | None]  # token -> principal name
RoleOf = Callable[[str], str | None]  # principal name -> role, None if not in the policy


async def _deny(send: Send, status: int, message: str) -> None:
    body = json.dumps({"error": message}).encode("utf-8")
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode("ascii")),
    ]
    if status == 401:
        headers.append((b"www-authenticate", b'Bearer realm="benchwarden"'))
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


def bearer_token(scope: Scope) -> str | None:
    """The bearer token of a request, or None."""
    headers: list[tuple[bytes, bytes]] = list(scope.get("headers") or [])
    for name, value in headers:
        if name.lower() == b"authorization":
            scheme, _, token = value.decode("latin-1").partition(" ")
            if scheme.lower() == "bearer" and token.strip():
                return token.strip()
    return None


class BearerAuth:
    """ASGI middleware: authenticate requests whose path starts with `prefix`."""

    def __init__(self, app: ASGIApp, *, verify: Verify, role_of: RoleOf, prefix: str = "/mcp"):
        self._app = app
        self._verify = verify
        self._role_of = role_of
        self._prefix = prefix

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not str(scope.get("path", "")).startswith(self._prefix):
            await self._app(scope, receive, send)
            return
        token = bearer_token(scope)
        # verify reads the token store and records the use (a state.db write with fsync): on a
        # worker thread, so a slow disk or a busy store lock never stalls the event loop
        principal: str | None = (
            await anyio.to_thread.run_sync(self._verify, token) if token else None
        )
        role: str | None = self._role_of(principal) if principal else None
        if principal is None or role is None:
            await _deny(send, 401, "A valid bearer token is required.")
            return
        if role == "admin":
            await _deny(
                send, 403, "Admin tokens are for the admin API only; use an agent token on /mcp."
            )
            return
        scope.setdefault("state", {})["principal"] = principal
        reset = CURRENT_PRINCIPAL.set(principal)
        try:
            await self._app(scope, receive, send)
        finally:
            CURRENT_PRINCIPAL.reset(reset)

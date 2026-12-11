"""The admin API: Starlette routes under /admin (ARCHITECTURE §13, EXE-9, APR-2, CFG-8).

Every endpoint requires `Authorization: Bearer <token>` of a *human admin* principal; anything
else gets 401 (no or bad token) or 403 (not a human admin). Bodies and responses are JSON.
Errors are `{"error": <sentence>, "code": <reason code>, "hint": ...}` with a 4xx status;
`AuditUnavailable` is 503 (fail closed: nothing was changed). Every response carries
`Cache-Control: no-store` (unless it sets its own) and `X-Content-Type-Options: nosniff`.

The endpoints only call `services.admin.AdminService`; there is no MCP route to any of them
(INV-5). `/admin/ui` is the admin console (APR-7, ADR-0023): a static page whose data calls use
the same API and the admin token the human pastes into it (kept in the browser tab's session
storage only). Its CSS, JS and fonts come from `/admin/ui/static/<name>` (an allow-list, no
token: they hold no data), so the page's CSP needs no inline script or style.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import MutableHeaders
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from benchwarden.admin.assets import read_static
from benchwarden.errors import AuditUnavailable, BenchWardenError, ReasonCode
from benchwarden.services.admin import AdminService, ApprovalError
from benchwarden.services.bench import BenchRuntime, ServiceError
from benchwarden.services.boards import BoardsService
from benchwarden.services.console import ConsoleService, parse_days, parse_since
from benchwarden.services.tokens import TokenError

log = logging.getLogger(__name__)

UI_FILE = Path(__file__).parent / "ui" / "dist" / "index.html"
# The web console is not part of the open-source build (it ships with BenchWarden pilots). Without
# its files, /admin/ui says so; the admin API and the CLI work the same either way.
NO_CONSOLE_PAGE = """<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>BenchWarden admin</title></head>
<body>
<h1>BenchWarden admin</h1>
<p>The web console is not part of this open-source build of BenchWarden.</p>
<p>Everything it does is available through the command line (for example
<code>benchwarden status</code>, <code>benchwarden approvals approve</code>,
<code>benchwarden reset</code>) and through the admin API under <code>/admin</code>,
described in docs/ADMIN_API.md.</p>
<p>The console comes with BenchWarden pilots: <a href="https://benchwarden.dev/">benchwarden.dev</a>.</p>
</body>
</html>
"""
UI_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; img-src 'self'; "
    "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)
_STATUS = {
    ReasonCode.ROLE_FORBIDS: 403,
    ReasonCode.APPROVAL_INVALID: 404,
    ReasonCode.INVALID_PARAMS: 400,
    ReasonCode.NOT_ALLOWED: 409,
}

REPORT_CSP = "default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:"

Handler = Callable[[Request, str], Awaitable[Any]]


class SecurityHeaders:
    """Add `Cache-Control: no-store` and `X-Content-Type-Options: nosniff` to every admin
    response that does not set them itself (errors and 404s included): admin responses carry
    approvals, run data and freshly created tokens, which no cache may keep."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers.setdefault("cache-control", "no-store")
                headers.setdefault("x-content-type-options", "nosniff")
            await send(message)

        await self.app(scope, receive, send_with_headers)


def _error(status: int, message: str, code: str, hint: str | None = None) -> JSONResponse:
    return JSONResponse({"error": message, "code": code, "hint": hint}, status_code=status)


def build_admin_app(runtime: BenchRuntime) -> Starlette:
    """The /admin Starlette app for one runtime (mount it at /admin)."""
    admin = AdminService(runtime)
    boards = BoardsService(runtime, admin)
    console = ConsoleService(runtime, admin, boards)

    def endpoint(handler: Handler) -> Callable[[Request], Awaitable[Response]]:
        async def run(request: Request) -> Response:
            token = _bearer(request)
            # off the loop: the lookup records the use (a state.db write with fsync)
            actor = await run_in_threadpool(runtime.tokens.lookup, token) if token else None
            if actor is None:
                return _error(401, "A valid admin token is required.", "UNAUTHENTICATED")
            request.state.actor = actor
            principal = actor.principal
            try:
                result = await handler(request, principal)
            except AuditUnavailable as exc:
                return _error(503, exc.message, exc.code.value, exc.hint)
            except (ServiceError, ApprovalError, BenchWardenError) as exc:
                status = _STATUS.get(exc.code, 409) if isinstance(exc.code, ReasonCode) else 409
                return _error(status, exc.message, exc.code.value, exc.hint)
            except TokenError as exc:
                return _error(400, exc.message, exc.code.value, exc.hint)
            except ValueError as exc:
                return _error(400, str(exc), ReasonCode.INVALID_PARAMS.value)
            if isinstance(result, Response):  # a file (a board's report)
                return result
            return JSONResponse(result)

        return run

    async def body(request: Request) -> dict[str, Any]:
        raw = await request.body()
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except ValueError:
            raise ValueError("The request body is not valid JSON.") from None
        if not isinstance(data, dict):
            raise ValueError("The request body must be a JSON object.")
        return data

    async def status(request: Request, who: str) -> Any:
        return admin.status(who)

    async def bench(request: Request, who: str) -> Any:
        # model_available may load the Anthropic SDK and read the .env file: off the loop
        return await run_in_threadpool(console.bench, who)

    async def overview(request: Request, who: str) -> Any:
        # it reads the audit log and every board's results: off the loop that serves MCP too
        since = parse_since(request.query_params.get("since"))
        return await run_in_threadpool(console.overview, who, since)

    async def insights(request: Request, who: str) -> Any:
        # it reads the audit log of the window and every board's jobs: off the event loop
        days = parse_days(request.query_params.get("days"))
        return await run_in_threadpool(console.insights, who, days)

    async def audit(request: Request, who: str) -> Any:
        # flushes (fsync) and reads the audit files: off the loop that serves MCP too
        q = request.query_params
        return await run_in_threadpool(
            console.audit,
            who,
            after=int(q.get("after", "0")),
            limit=int(q.get("limit", "200")),
            run_id=q.get("run") or None,
        )

    async def approvals(request: Request, who: str) -> Any:
        return admin.list_approvals(who, request.query_params.get("status"))

    async def approval(request: Request, who: str) -> Any:
        return admin.show_approval(who, request.path_params["id"])

    async def approve(request: Request, who: str) -> Any:
        return admin.approve(who, request.path_params["id"], (await body(request)).get("note"))

    async def deny(request: Request, who: str) -> Any:
        return admin.deny(who, request.path_params["id"], (await body(request)).get("note"))

    async def reset(request: Request, who: str) -> Any:
        # waits on the safety mutex, writes the store and a synced audit record: off the loop
        force = bool((await body(request)).get("force", False))
        return await run_in_threadpool(lambda: admin.reset(who, force=force))

    async def safe_state(request: Request, who: str) -> Any:
        # drives every device to its safe state (up to its timeout): off the event loop
        reason = str((await body(request)).get("reason") or f"manual safe-state by {who}")
        return await run_in_threadpool(admin.safe_state, who, reason)

    async def mode(request: Request, who: str) -> Any:
        return admin.mode_set(who, str((await body(request)).get("mode", "")))

    async def policy_reload(request: Request, who: str) -> Any:
        # reads and checks the policy YAML from disk: off the event loop
        return await run_in_threadpool(admin.policy_reload, who)

    async def lock_release(request: Request, who: str) -> Any:
        return admin.lock_release(who)

    async def runs(request: Request, who: str) -> Any:
        return admin.runs(who, request.query_params.get("status"))

    async def run(request: Request, who: str) -> Any:
        return admin.run_status(who, request.path_params["id"])

    async def abort(request: Request, who: str) -> Any:
        reason = str((await body(request)).get("reason") or f"aborted by {who}")
        return admin.abort_run(who, request.path_params["id"], reason)

    async def report(request: Request, who: str) -> Any:
        # renders the run report from the audit log and writes it: off the event loop
        return await run_in_threadpool(admin.report, who, request.path_params["id"])

    async def tokens(request: Request, who: str) -> Any:
        return admin.token_list(who, request.query_params.get("all") == "1")

    async def token_create(request: Request, who: str) -> Any:
        data = await body(request)
        return admin.token_create(who, str(data.get("principal", "")), data.get("label"))

    async def token_revoke(request: Request, who: str) -> Any:
        return admin.token_revoke(who, request.path_params["id"])

    # Boards: the validator from the console (ADR-0031). Jobs run on worker threads. Every
    # board handler reads files (documents, job folders, results): off the event loop.
    async def boards_list(request: Request, who: str) -> Any:
        return await run_in_threadpool(boards.list, who)

    async def boards_register(request: Request, who: str) -> Any:
        # resolves a user path, makes a link and reads the board's files: off the event loop
        path = str((await body(request)).get("path", ""))
        return await run_in_threadpool(boards.register, who, path)

    async def boards_example(request: Request, who: str) -> Any:
        # waits on the board lock (a sign-off renders and syncs): off the event loop
        return await run_in_threadpool(boards.import_example, who)

    async def board(request: Request, who: str) -> Any:
        return await run_in_threadpool(boards.get, who, request.path_params["id"])

    async def board_validate(request: Request, who: str) -> Any:
        data = await body(request)
        revision = data.get("revision")
        if revision is not None and not isinstance(revision, str):
            raise ValueError("revision must be a string (a revision label).")
        fake = bool(data.get("fake", False))
        # reads the revision's documents and may switch the simulator: off the event loop
        return await run_in_threadpool(
            boards.validate, who, request.path_params["id"], fake=fake, revision=revision
        )

    async def board_revisions(request: Request, who: str) -> Any:
        # reads every revision's stored results: off the loop that serves MCP too
        return await run_in_threadpool(boards.revisions, who, request.path_params["id"])

    async def board_findings(request: Request, who: str) -> Any:
        # reads the results of every earlier revision: off the loop that serves MCP too
        revision = request.query_params.get("revision") or None
        return await run_in_threadpool(boards.findings, who, request.path_params["id"], revision)

    async def board_decision(request: Request, who: str) -> Any:
        # the finding id holds a ":" (criterion:kind) and may hold a "/" (a path convertor);
        # the path is matched after percent-decoding
        data = await body(request)
        revision = data.get("revision")
        if revision is not None and not isinstance(revision, str):
            raise ValueError("revision must be a string (a revision label).")
        # waits on the board lock (a sign-off renders and syncs): off the event loop
        return await run_in_threadpool(
            lambda: boards.decide(
                request.state.actor,
                request.path_params["id"],
                request.path_params["finding_id"],
                data.get("reason"),
                revision=revision or None,
                decision=data.get("decision", "accept_known"),
                expected=data.get("expected"),
            )
        )

    async def board_sign(request: Request, who: str) -> Any:
        # renders the report to freeze it: off the loop that serves MCP too
        data = await body(request)
        return await run_in_threadpool(
            lambda: boards.sign(
                request.state.actor,
                request.path_params["id"],
                request.path_params["label"],
                data.get("role"),
                job_id=data.get("job_id"),
            )
        )

    async def board_job(request: Request, who: str) -> Any:
        # reads the job's log, state and folder: off the event loop
        since = request.query_params.get("since", "0")
        return await run_in_threadpool(
            boards.job,
            who,
            request.path_params["id"],
            request.path_params["job"],
            int(since) if since.isdigit() else 0,
        )

    async def board_report(request: Request, who: str) -> Any:
        fmt = request.query_params.get("format", "html")
        content, media = await run_in_threadpool(
            boards.report, who, request.path_params["id"], request.path_params["job"], fmt
        )
        return Response(
            content,
            media_type=media,
            headers={
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": REPORT_CSP,
            },
        )

    def download(content: bytes, media: str, name: str | None) -> Response:
        """A report file: HTML is shown under the report CSP, anything else is an attachment.
        `name` is built from checked ids only (services.boards.download_name)."""
        headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
        if media.startswith("text/html"):
            headers["Content-Security-Policy"] = REPORT_CSP
        if name is not None:
            headers["Content-Disposition"] = f'attachment; filename="{name}"'
        return Response(content, media_type=media, headers=headers)

    async def board_revision_report(request: Request, who: str) -> Any:
        # renders from every job of the board's revisions: off the loop that serves MCP too
        content, media, name = await run_in_threadpool(
            boards.revision_report,
            who,
            request.path_params["id"],
            request.path_params["label"],
            request.query_params.get("format", "html"),
        )
        return download(content, media, name)

    async def board_ticket(request: Request, who: str) -> Any:
        content, media, name = await run_in_threadpool(
            boards.ticket,
            who,
            request.path_params["id"],
            request.path_params["job"],
            request.path_params["requirement_id"],
        )
        return download(content, media, name)

    async def events(request: Request) -> Response:
        token = _bearer(request)
        actor = await run_in_threadpool(runtime.tokens.lookup, token) if token else None
        if actor is None:
            return _error(401, "A valid admin token is required.", "UNAUTHENTICATED")
        try:
            admin.require_admin(actor.principal)
        except ServiceError as exc:
            return _error(403, exc.message, exc.code.value, exc.hint)
        return StreamingResponse(
            console.events(actor, token),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    async def ui(request: Request) -> Response:
        page = UI_FILE.read_text(encoding="utf-8") if UI_FILE.is_file() else NO_CONSOLE_PAGE
        return HTMLResponse(
            page,
            headers={
                "Content-Security-Policy": UI_CSP,
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    async def ui_static(request: Request) -> Response:
        found = read_static(request.path_params["name"])
        if found is None:
            return _error(404, "There is no such console file.", "NOT_FOUND")
        content, media_type = found
        return Response(
            content,
            media_type=media_type,
            headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"},
        )

    routes = [
        Route("/status", endpoint(status), methods=["GET"]),
        Route("/bench", endpoint(bench), methods=["GET"]),
        Route("/overview", endpoint(overview), methods=["GET"]),
        Route("/insights", endpoint(insights), methods=["GET"]),
        Route("/audit", endpoint(audit), methods=["GET"]),
        Route("/events", events, methods=["GET"]),
        Route("/approvals", endpoint(approvals), methods=["GET"]),
        Route("/approvals/{id}", endpoint(approval), methods=["GET"]),
        Route("/approvals/{id}/approve", endpoint(approve), methods=["POST"]),
        Route("/approvals/{id}/deny", endpoint(deny), methods=["POST"]),
        Route("/reset", endpoint(reset), methods=["POST"]),
        Route("/safe-state", endpoint(safe_state), methods=["POST"]),
        Route("/mode", endpoint(mode), methods=["POST"]),
        Route("/policy/reload", endpoint(policy_reload), methods=["POST"]),
        Route("/lock/release", endpoint(lock_release), methods=["POST"]),
        Route("/runs", endpoint(runs), methods=["GET"]),
        Route("/runs/{id}", endpoint(run), methods=["GET"]),
        Route("/runs/{id}/abort", endpoint(abort), methods=["POST"]),
        Route("/runs/{id}/report", endpoint(report), methods=["POST"]),
        Route("/tokens", endpoint(tokens), methods=["GET"]),
        Route("/tokens", endpoint(token_create), methods=["POST"]),
        Route("/tokens/{id}/revoke", endpoint(token_revoke), methods=["POST"]),
        Route("/boards", endpoint(boards_list), methods=["GET"]),
        Route("/boards", endpoint(boards_register), methods=["POST"]),
        Route("/boards/example", endpoint(boards_example), methods=["POST"]),
        Route("/boards/{id}", endpoint(board), methods=["GET"]),
        Route("/boards/{id}/validate", endpoint(board_validate), methods=["POST"]),
        Route("/boards/{id}/revisions", endpoint(board_revisions), methods=["GET"]),
        Route("/boards/{id}/findings", endpoint(board_findings), methods=["GET"]),
        Route(
            "/boards/{id}/findings/{finding_id:path}/decision",
            endpoint(board_decision),
            methods=["POST"],
        ),
        Route("/boards/{id}/jobs/{job}", endpoint(board_job), methods=["GET"]),
        Route("/boards/{id}/jobs/{job}/report", endpoint(board_report), methods=["GET"]),
        Route(
            "/boards/{id}/jobs/{job}/tickets/{requirement_id:path}",
            endpoint(board_ticket),
            methods=["GET"],
        ),
        Route(
            "/boards/{id}/revisions/{label}/report",
            endpoint(board_revision_report),
            methods=["GET"],
        ),
        Route("/boards/{id}/revisions/{label}/sign", endpoint(board_sign), methods=["POST"]),
        Route("/ui", ui, methods=["GET"]),
        Route("/ui/static/{name}", ui_static, methods=["GET"]),
    ]
    return Starlette(routes=routes, middleware=[Middleware(SecurityHeaders)])


def _bearer(request: Request) -> str | None:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    return token.strip() or None if scheme.lower() == "bearer" else None

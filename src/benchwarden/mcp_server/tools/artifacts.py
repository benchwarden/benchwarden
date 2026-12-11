"""Artifact and audit tools (MCP_INTERFACE §2.6)."""

from typing import Annotated, Any, Literal

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.types import CallToolResult
from pydantic import Field

from benchwarden.mcp_server.envelope import DataBase, envelope_model
from benchwarden.mcp_server.tools.bounds import CursorStr, IdStr, PathStr
from benchwarden.mcp_server.tools.common import READ, UNTRUSTED_TEXT, Adapter


class ListData(DataBase):
    items: list[dict[str, Any]] | None = None


class ReadData(DataBase):
    device_text: str | None = None
    hex: str | None = None
    eof: bool | None = None
    next_offset: int | None = None


class TraceData(DataBase):
    """`benchwarden.analysis` summary (schemas/analysis/summary.schema.json)."""

    schema_version: int | None = None
    duration_s: float | None = None
    frames: int | None = None
    per_id: list[dict[str, Any]] | None = None
    error_frames: int | None = None
    gaps: list[dict[str, Any]] | None = None
    truncated: bool | None = None
    omitted: dict[str, int] | None = None


class TailData(DataBase):
    records: list[dict[str, Any]] | None = None


LIST = (
    "List saved artifacts (run outputs and captures) with size, sha256 and media type, newest "
    "last. Pass next_cursor as cursor to get the next page."
)
READ_ARTIFACT = (
    "Read part of an artifact under runs/ or captures/ (paths are relative to the data "
    "directory; nothing else is reachable). Up to length bytes (≤ 32768) from offset, as text "
    "or hex; follow next_offset for more. " + UNTRUSTED_TEXT
)
TRACE = (
    "Summarise a CAN trace artifact (.asc or .blf): duration, frame counts and rates per "
    "channel and id, smallest and largest gaps, error frames, and the gaps in which frames went "
    "missing (judged against the id's usual period)."
)
TAIL = (
    "Show the last n (≤ 200) audit records in compact form: yours (scope mine) or everyone's "
    "(scope all), optionally one kind or decision outcome. The audit never contains secrets."
)


def register(server: MCPServer, a: Adapter) -> None:
    async def artifact_list(
        ctx: Context,
        run_id: Annotated[IdStr | None, Field(description="Only artifacts of this run.")] = None,
        cursor: Annotated[CursorStr | None, Field(description="next_cursor of a listing.")] = None,
    ) -> Annotated[CallToolResult, envelope_model("artifact_list", ListData)]:
        return await a.data(
            ctx,
            lambda who: a.agent.artifact_list(who, run_id, cursor),
            lambda d: f"{len(d['items'])} artifacts",
            cursor_key="next_cursor",
        )

    async def artifact_read(
        path: Annotated[PathStr, Field(description="e.g. captures/<you>/can0-....asc")],
        ctx: Context,
        offset: Annotated[int, Field(strict=True, ge=0)] = 0,
        length: Annotated[int, Field(strict=True, ge=1, le=32768)] = 16384,
        mode: Literal["text", "hex"] = "text",
    ) -> Annotated[CallToolResult, envelope_model("artifact_read", ReadData)]:
        return await a.data(
            ctx,
            lambda who: a.agent.artifact_read(who, path, offset, length, mode),
            lambda d: f"{path} from {offset}, eof={d['eof']}",
        )

    async def can_trace_summary(
        path: Annotated[PathStr, Field(description="A CAN trace artifact (.asc or .blf).")],
        ctx: Context,
    ) -> Annotated[CallToolResult, envelope_model("can_trace_summary", TraceData)]:
        return await a.data(
            ctx,
            lambda who: a.agent.can_trace_summary(who, path),
            lambda d: f"{path}: {d['frames']} frames over {d['duration_s']} s",
        )

    async def audit_tail(
        ctx: Context,
        n: Annotated[int, Field(strict=True, ge=1, le=200)] = 20,
        scope: Literal["mine", "all"] = "mine",
        kind: Annotated[IdStr | None, Field(description="e.g. decision, safe_state.")] = None,
        outcome: Literal["allow", "deny", "approval_required"] | None = None,
    ) -> Annotated[CallToolResult, envelope_model("audit_tail", TailData)]:
        return await a.data(
            ctx,
            lambda who: a.agent.audit_tail(who, n, scope, kind, outcome),
            lambda d: f"{len(d['records'])} audit records",
        )

    server.add_tool(artifact_list, description=LIST, annotations=READ, structured_output=True)
    server.add_tool(
        artifact_read, description=READ_ARTIFACT, annotations=READ, structured_output=True
    )
    server.add_tool(can_trace_summary, description=TRACE, annotations=READ, structured_output=True)
    server.add_tool(audit_tail, description=TAIL, annotations=READ, structured_output=True)

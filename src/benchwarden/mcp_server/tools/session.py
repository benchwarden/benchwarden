"""Session and safety tools (MCP_INTERFACE §2.4).

There is deliberately no MCP tool to approve, deny, reset a latch, change the mode or reload
the policy (INV-5); those exist only in the admin API for human admins.
"""

from typing import Annotated, Any

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.types import CallToolResult
from pydantic import Field

from benchwarden.mcp_server.envelope import DataBase, envelope_model
from benchwarden.mcp_server.tools.bounds import IdStr
from benchwarden.mcp_server.tools.common import ACT, READ, Adapter


class HeartbeatData(DataBase):
    lease_expires_in_s: float | None = None


class ReleaseData(DataBase):
    released_lock: bool | None = None
    safe_state: dict[str, Any] | None = None
    warnings: list[dict[str, Any]] | None = None


class SafeStateData(DataBase):
    safety_state: str | None = None
    steps: list[dict[str, Any]] | None = None
    confirmed: bool | None = None


class ApprovalData(DataBase):
    approval_id: str | None = None
    status: str | None = None
    kind: str | None = None
    summary: dict[str, Any] | None = None
    expires_at: str | None = None
    decided_by: str | None = None
    decision_note: str | None = None


HEARTBEAT = (
    "Renew your session lease without doing anything else. Use it during long reasoning while "
    "you hold the bench; if your lease runs out while you hold an energized bench, it is put "
    "into its safe state."
)
RELEASE = (
    "End your session and release the control lock. With safe_state: true the bench is first "
    "put into its declared safe state (not latching). Without it an energized bench stays "
    "energized, and the result says so."
)
SAFE_STATE = (
    "Emergency stop: put the bench into its declared safe state immediately. The bench stays "
    "latched until a human resets it. Use when something looks wrong."
)
APPROVAL = (
    "Show the status of an approval you requested (pending, approved, denied, expired, used). "
    "Approving, denying, resetting a latch and changing the mode are for humans only and are "
    "not available here."
)


def register(server: MCPServer, a: Adapter) -> None:
    async def session_heartbeat(
        ctx: Context,
    ) -> Annotated[CallToolResult, envelope_model("session_heartbeat", HeartbeatData)]:
        return await a.data(
            ctx,
            a.agent.session_heartbeat,
            lambda d: f"lease expires in {d['lease_expires_in_s']} s",
        )

    async def session_release(
        ctx: Context,
        safe_state: Annotated[bool, Field(strict=True)] = False,
    ) -> Annotated[CallToolResult, envelope_model("session_release", ReleaseData)]:
        return await a.data(
            ctx,
            lambda who: a.agent.session_release(who, safe_state),
            lambda d: f"session released, lock released={d['released_lock']}",
        )

    async def bench_safe_state(
        reason: Annotated[str, Field(max_length=500, description="Why you stop the bench.")],
        ctx: Context,
    ) -> Annotated[CallToolResult, envelope_model("bench_safe_state", SafeStateData)]:
        return await a.data(
            ctx,
            lambda who: a.agent.bench_safe_state(who, reason),
            lambda d: f"safe state {d['safety_state']}, confirmed={d['confirmed']}",
        )

    async def approval_status(
        approval_id: Annotated[IdStr, Field(description="The approval_id you were given.")],
        ctx: Context,
    ) -> Annotated[CallToolResult, envelope_model("approval_status", ApprovalData)]:
        return await a.data(
            ctx,
            lambda who: a.agent.approval_status(who, approval_id),
            lambda d: f"approval {approval_id} {d['status']}",
        )

    server.add_tool(
        session_heartbeat, description=HEARTBEAT, annotations=READ, structured_output=True
    )
    server.add_tool(session_release, description=RELEASE, annotations=ACT, structured_output=True)
    server.add_tool(
        bench_safe_state, description=SAFE_STATE, annotations=ACT, structured_output=True
    )
    server.add_tool(approval_status, description=APPROVAL, annotations=READ, structured_output=True)

"""Discovery and status tools: bench_describe, bench_status, policy_check (MCP_INTERFACE §2.1)."""

from typing import Annotated, Any, Literal

import anyio
from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.types import CallToolResult
from pydantic import Field

from benchwarden.errors import BenchWardenError
from benchwarden.mcp_server import envelope
from benchwarden.mcp_server.envelope import DataBase, envelope_model
from benchwarden.mcp_server.tools.bounds import IdStr, Params
from benchwarden.mcp_server.tools.common import READ, Adapter
from benchwarden.services.agent import FailedClosed

CallableOp = Literal[
    "psu.set",
    "psu.output",
    "psu.measure",
    "relay.set",
    "can.send",
    "can.periodic_start",
    "can.periodic_stop",
    "can.read",
    "serial.write",
    "serial.read",
    "dmm.measure",
    "action.run",
]


class DescribeData(DataBase):
    bench: dict[str, Any] | None = None
    mode: str | None = None
    safety_state: str | None = None
    you: dict[str, Any] | None = None
    devices: list[dict[str, Any]] | None = None
    connections: list[dict[str, Any]] | None = None
    effective_rules: dict[str, Any] | None = None
    interlocks: list[dict[str, Any]] | None = None
    safe_state: dict[str, Any] | None = None
    session: dict[str, Any] | None = None
    runs: dict[str, Any] | None = None
    time_windows: list[dict[str, Any]] | None = None


class StatusData(DataBase):
    safety_state: str | None = None
    latch: dict[str, Any] | None = None
    energized: bool | None = None
    control_lock: dict[str, Any] | None = None
    state: dict[str, Any] | None = None
    active_runs: list[dict[str, Any]] | None = None
    your_session: dict[str, Any] | None = None
    your_pending_approvals: list[dict[str, Any]] | None = None
    warnings: list[dict[str, Any]] | None = None


class CheckData(DataBase):
    decision: str | None = None
    reasons: list[dict[str, Any]] | None = None
    would_need_approval: bool | None = None


DESCRIBE = (
    "Describe this test bench: devices, how they are connected, current mode, and the exact "
    "limits and rules you must stay within. Call this first. Limits are enforced by BenchWarden; "
    "requests outside them are denied, never adjusted."
)
STATUS = (
    "Show the bench's live status: safety state and latch, whether it is energized, who holds "
    "the control lock, every state value (with unknown flags), your session's remaining lease "
    "and your pending approvals. Every call also renews your lease."
)
CHECK = (
    "Ask whether a command would be allowed right now, without executing it: no device is "
    "touched and no rate-limit token is used (the check is audited). Returns the decision, the "
    "reasons with their rules, and whether a human approval would be needed."
)


def register(server: MCPServer, a: Adapter) -> None:
    async def bench_describe(
        ctx: Context,
    ) -> Annotated[CallToolResult, envelope_model("bench_describe", DescribeData)]:
        return await a.data(ctx, a.agent.describe, lambda d: f"bench {d['bench']['name']}")

    async def bench_status(
        ctx: Context,
    ) -> Annotated[CallToolResult, envelope_model("bench_status", StatusData)]:
        return await a.data(
            ctx,
            a.agent.status,
            lambda d: (
                f"{d['safety_state']}, energized={d['energized']}, "
                f"lock={d['control_lock']['holder']}"
            ),
        )

    async def policy_check(
        op: Annotated[CallableOp, Field(description="The operation, e.g. psu.set.")],
        device: Annotated[IdStr, Field(description="The device id, e.g. psu1.")],
        params: Annotated[Params, Field(description="The command's parameters, as for its tool.")],
        ctx: Context,
        channel: Annotated[
            IdStr | None, Field(description="Channel (merged into params), e.g. ch1.")
        ] = None,
    ) -> Annotated[CallToolResult, envelope_model("policy_check", CheckData)]:
        try:
            who = a.who(ctx)
            result = await anyio.to_thread.run_sync(
                lambda: a.agent.policy_check(who, op, device, params, channel),
                abandon_on_cancel=True,
            )
        except FailedClosed as exc:
            result = exc.result
        except BenchWardenError as exc:
            return a._error(exc)
        if result.error_code == "AUDIT_UNAVAILABLE" and result.audit_seq is None:
            env, _ = envelope.from_execution(result, "")
            return envelope.to_result(env, envelope.text_line(env, ""), a.max_bytes)
        data = {
            "decision": result.outcome.value,
            "reasons": [r.to_dict() for r in result.reasons],
            "would_need_approval": result.would_need_approval,
        }
        env, text = envelope.from_data(data, f"check: {op} on {device} would be {data['decision']}")
        env["audit_seq"] = result.audit_seq
        return envelope.to_result(env, text, a.max_bytes)

    server.add_tool(bench_describe, description=DESCRIBE, annotations=READ, structured_output=True)
    server.add_tool(bench_status, description=STATUS, annotations=READ, structured_output=True)
    server.add_tool(policy_check, description=CHECK, annotations=READ, structured_output=True)

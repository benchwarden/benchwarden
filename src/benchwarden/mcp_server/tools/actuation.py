"""Actuation tools (policy-checked; may require approval) and action_status (§2.3)."""

from typing import Annotated, Any, Literal

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.types import CallToolResult
from pydantic import Field

from benchwarden.mcp_server.envelope import DataBase, envelope_model
from benchwarden.mcp_server.tools.bounds import DurationStr, IdStr, Params
from benchwarden.mcp_server.tools.common import (
    ACT,
    ACT_IDEMPOTENT,
    ACTUATION_TEXT,
    READ,
    UNTRUSTED_TEXT,
    Adapter,
)

ApprovalId = Annotated[
    IdStr | None,
    Field(description="An approval a human granted for exactly this request (approval_id)."),
]
# Finite only: NaN compares False with every limit, so it must never get to the policy.
Volts = Annotated[float, Field(strict=True, allow_inf_nan=False, description="Volts.")]
Amps = Annotated[float, Field(strict=True, allow_inf_nan=False, description="Amperes.")]
CanIdArg = Annotated[int, Field(strict=True, ge=0, description="CAN id.")]
HexData = Annotated[
    str, Field(max_length=192, description="Payload as hex, e.g. '02 10 01' (≤ 64 bytes).")
]


class SetData(DataBase):
    applied: dict[str, float] | None = None


class OutputData(DataBase):
    output: bool | None = None


class RelayData(DataBase):
    state: str | None = None


class SentData(DataBase):
    sent_at: str | None = None


class PeriodicStartData(DataBase):
    task_id: str | None = None


class PeriodicStopData(DataBase):
    stopped: bool | None = None


class WrittenData(DataBase):
    bytes_written: int | None = None


class ActionData(DataBase):
    action_id: str | None = None
    status: str | None = None
    exit_code: int | None = None
    duration_ms: int | None = None
    output_artifact: dict[str, Any] | None = None
    device_text: str | None = None


def _desc(what: str) -> str:
    return f"{what} {ACTUATION_TEXT}"


def register(server: MCPServer, a: Adapter) -> None:
    async def psu_set(
        device: Annotated[IdStr, Field(description="Power supply id, e.g. psu1.")],
        channel: Annotated[IdStr, Field(description="Channel id, e.g. ch1.")],
        voltage: Volts,
        current_limit: Amps,
        ctx: Context,
        approval_id: ApprovalId = None,
    ) -> Annotated[CallToolResult, envelope_model("psu_set", SetData)]:
        return await a.command(
            ctx,
            lambda who: a.agent.psu_set(who, device, channel, voltage, current_limit, approval_id),
            lambda r: f"{device}.{channel} set {voltage} V / {current_limit} A",
        )

    async def psu_output(
        device: Annotated[IdStr, Field(description="Power supply id, e.g. psu1.")],
        channel: Annotated[IdStr, Field(description="Channel id, e.g. ch1.")],
        enabled: Annotated[bool, Field(strict=True, description="true = output on.")],
        ctx: Context,
        approval_id: ApprovalId = None,
    ) -> Annotated[CallToolResult, envelope_model("psu_output", OutputData)]:
        return await a.command(
            ctx,
            lambda who: a.agent.psu_output(who, device, channel, enabled, approval_id),
            lambda r: f"{device}.{channel} output {'ON' if enabled else 'OFF'}",
        )

    async def relay_set(
        device: Annotated[IdStr, Field(description="Relay board id, e.g. relays.")],
        relay: Annotated[IdStr, Field(description="Relay id, e.g. K1.")],
        state: Literal["open", "closed"],
        ctx: Context,
        approval_id: ApprovalId = None,
    ) -> Annotated[CallToolResult, envelope_model("relay_set", RelayData)]:
        return await a.command(
            ctx,
            lambda who: a.agent.relay_set(who, device, relay, state, approval_id),
            lambda r: f"{device}.{relay} {state}",
        )

    async def can_send(
        bus: Annotated[IdStr, Field(description="CAN bus id, e.g. can0.")],
        id: CanIdArg,
        data: HexData,
        ctx: Context,
        extended: Annotated[bool, Field(strict=True)] = False,
        fd: Annotated[bool, Field(strict=True)] = False,
        brs: Annotated[bool, Field(strict=True)] = False,
        approval_id: ApprovalId = None,
    ) -> Annotated[CallToolResult, envelope_model("can_send", SentData)]:
        params = {"id": id, "data": data, "extended": extended, "fd": fd, "brs": brs}
        return await a.command(
            ctx,
            lambda who: a.agent.can_send(who, bus, approval_id, **params),
            lambda r: f"{bus} sent 0x{id:X} [{data}]",
        )

    async def can_periodic_start(
        bus: Annotated[IdStr, Field(description="CAN bus id, e.g. can0.")],
        id: CanIdArg,
        data: HexData,
        period_ms: Annotated[int, Field(strict=True, gt=0)],
        ctx: Context,
        duration: Annotated[
            DurationStr | None, Field(description="Auto-stop after this long, e.g. '30s'.")
        ] = None,
        extended: Annotated[bool, Field(strict=True)] = False,
        fd: Annotated[bool, Field(strict=True)] = False,
        approval_id: ApprovalId = None,
    ) -> Annotated[CallToolResult, envelope_model("can_periodic_start", PeriodicStartData)]:
        params: dict[str, Any] = {
            "id": id,
            "data": data,
            "period_ms": period_ms,
            "extended": extended,
            "fd": fd,
        }
        if duration is not None:
            params["duration"] = duration
        return await a.command(
            ctx,
            lambda who: a.agent.can_periodic_start(who, bus, approval_id, **params),
            lambda r: f"{bus} periodic 0x{id:X} every {period_ms} ms ({r.data.get('task_id')})",
        )

    async def can_periodic_stop(
        bus: Annotated[IdStr, Field(description="CAN bus id, e.g. can0.")],
        task_id: Annotated[IdStr, Field(description="The task_id from can_periodic_start.")],
        ctx: Context,
        approval_id: ApprovalId = None,
    ) -> Annotated[CallToolResult, envelope_model("can_periodic_stop", PeriodicStopData)]:
        return await a.command(
            ctx,
            lambda who: a.agent.can_periodic_stop(who, bus, task_id, approval_id),
            lambda r: f"{bus} periodic {task_id} stopped={r.data.get('stopped')}",
        )

    async def serial_write(
        port: Annotated[IdStr, Field(description="Serial port id, e.g. dut_console.")],
        data: Annotated[str, Field(max_length=4096, description="Text to send (≤ 4 KiB).")],
        ctx: Context,
        newline: Annotated[bool, Field(strict=True)] = True,
        approval_id: ApprovalId = None,
    ) -> Annotated[CallToolResult, envelope_model("serial_write", WrittenData)]:
        return await a.command(
            ctx,
            lambda who: a.agent.serial_write(who, port, data, newline, approval_id),
            lambda r: f"{port} wrote {r.data.get('bytes_written')} bytes",
        )

    async def action_run(
        name: Annotated[IdStr, Field(description="A declared action, e.g. flash_ecu.")],
        ctx: Context,
        params: Annotated[
            Params | None, Field(description="The action's declared parameters.")
        ] = None,
        wait_s: Annotated[float, Field(strict=True, ge=0, le=60)] = 30,
        approval_id: ApprovalId = None,
    ) -> Annotated[CallToolResult, envelope_model("action_run", ActionData)]:
        return await a.command(
            ctx,
            lambda who: a.agent.action_run(who, name, params, wait_s, approval_id),
            lambda r: (
                f"action {name} {r.data.get('status')} (exit {r.data.get('exit_code')}, "
                f"{(r.data.get('duration_ms') or 0) / 1000:.1f} s)"
            ),
        )

    async def action_status(
        action_id: Annotated[IdStr, Field(description="The action_id from action_run.")],
        ctx: Context,
    ) -> Annotated[CallToolResult, envelope_model("action_status", ActionData)]:
        return await a.data(
            ctx,
            lambda who: a.agent.action_status(who, action_id),
            lambda d: f"action {action_id} {d.get('status')}",
        )

    tools: list[tuple[Any, str, Any]] = [
        (psu_set, _desc("Set a power-supply channel's voltage and current limit."), ACT_IDEMPOTENT),
        (psu_output, _desc("Switch a power-supply channel's output on or off."), ACT_IDEMPOTENT),
        (relay_set, _desc("Open or close one relay."), ACT_IDEMPOTENT),
        (can_send, _desc("Send one CAN frame."), ACT),
        (
            can_periodic_start,
            _desc("Start sending a CAN frame periodically (stops at duration, or on stop)."),
            ACT,
        ),
        (can_periodic_stop, _desc("Stop a periodic CAN frame."), ACT_IDEMPOTENT),
        (serial_write, _desc("Write text to a serial port."), ACT),
        (
            action_run,
            _desc("Run a declared bench action (e.g. flashing) and wait up to wait_s (≤ 60).")
            + " "
            + UNTRUSTED_TEXT,
            ACT,
        ),
        (
            action_status,
            "Show the status and the last output of an action started with action_run. "
            + UNTRUSTED_TEXT,
            READ,
        ),
    ]
    for fn, description, annotations in tools:
        server.add_tool(
            fn, description=description, annotations=annotations, structured_output=True
        )

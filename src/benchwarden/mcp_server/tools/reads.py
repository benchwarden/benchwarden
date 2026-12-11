"""Device reads: psu_measure, dmm_measure, can_read, serial_read (MCP_INTERFACE §2.2)."""

from typing import Annotated, Any, Literal

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.types import CallToolResult
from pydantic import BaseModel, ConfigDict, Field

from benchwarden.mcp_server.envelope import DataBase, envelope_model
from benchwarden.mcp_server.tools.bounds import MAX_ID_LIST, IdStr
from benchwarden.mcp_server.tools.common import READ, UNTRUSTED_TEXT, Adapter

Int = Annotated[int, Field(strict=True)]


class IdRange(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    from_: Annotated[int, Field(strict=True, alias="from", ge=0)]
    to: Annotated[int, Field(strict=True, ge=0)]


class MeasureData(DataBase):
    voltage: float | None = None
    current: float | None = None
    ts: str | None = None


class DmmMeasureData(DataBase):
    point: str | None = None
    quantity: str | None = None
    value: float | None = None
    unit: str | None = None


class CanReadData(DataBase):
    frames: list[dict[str, Any]] | None = None
    count_total: int | None = None
    per_id: dict[str, int] | None = None
    artifact: dict[str, Any] | None = None


class SerialReadData(DataBase):
    device_text: str | None = None
    bytes: int | None = None
    matched: bool | None = None


MEASURE = (
    "Measure the voltage and current of a power-supply channel. A read: it goes through the "
    "policy (reads may be restricted) but never changes the bench."
)
DMM_MEASURE = (
    "Measure the DC voltage at a named test point with a multimeter (it reaches the point "
    "through its scanner). Use a point the meter declares (bench_describe lists them); others are "
    "denied. A read: policy-checked and audited, it never changes the bench. Returns point, "
    "quantity, value and unit (V)."
)
CAN_READ = (
    "Listen on a CAN bus for up to duration_ms (at most the policy's max_read_duration) and "
    "return up to max_frames frames (≤ 500), optionally only some ids, plus counts per id. With "
    "save_artifact the frames are also saved as an ASC trace you can summarise. " + UNTRUSTED_TEXT
)
SERIAL_READ = (
    "Read from a serial port for up to duration_ms, at most max_bytes (≤ 65536), optionally "
    "until a regex pattern (≤ 200 characters) matches. " + UNTRUSTED_TEXT
)


def register(server: MCPServer, a: Adapter) -> None:
    async def psu_measure(
        device: Annotated[IdStr, Field(description="Power supply id, e.g. psu1.")],
        channel: Annotated[IdStr, Field(description="Channel id, e.g. ch1.")],
        ctx: Context,
    ) -> Annotated[CallToolResult, envelope_model("psu_measure", MeasureData)]:
        return await a.command(
            ctx,
            lambda who: a.agent.psu_measure(who, device, channel),
            lambda r: f"{device}.{channel} {r.data.get('voltage')} V {r.data.get('current')} A",
        )

    async def dmm_measure(
        device: Annotated[IdStr, Field(description="Multimeter id, e.g. dmm1.")],
        point: Annotated[IdStr, Field(description="Test point id, e.g. TP_3V3.")],
        quantity: Annotated[
            Literal["dc_voltage"], Field(description="What to measure: dc_voltage (V).")
        ],
        ctx: Context,
    ) -> Annotated[CallToolResult, envelope_model("dmm_measure", DmmMeasureData)]:
        return await a.command(
            ctx,
            lambda who: a.agent.dmm_measure(who, device, point, quantity),
            lambda r: f"{device}.{point} {r.data.get('value')} {r.data.get('unit')}",
        )

    async def can_read(
        bus: Annotated[IdStr, Field(description="CAN bus id, e.g. can0.")],
        ctx: Context,
        duration_ms: Annotated[int, Field(strict=True, gt=0, description="Listen time.")] = 1000,
        max_frames: Annotated[int, Field(strict=True, gt=0, le=500)] = 50,
        ids: Annotated[
            list[Int | IdRange] | None,
            Field(
                max_length=MAX_ID_LIST,
                description="Only these ids: integers or {from, to} ranges (≤ 256 entries).",
            ),
        ] = None,
        save_artifact: Annotated[bool, Field(strict=True)] = False,
    ) -> Annotated[CallToolResult, envelope_model("can_read", CanReadData)]:
        wanted = (
            None
            if ids is None
            else [i.model_dump(by_alias=True) if isinstance(i, IdRange) else i for i in ids]
        )
        return await a.command(
            ctx,
            lambda who: a.agent.can_read(
                who,
                bus,
                duration_ms=duration_ms,
                max_frames=max_frames,
                ids=wanted,
                save_artifact=save_artifact,
            ),
            lambda r: (
                f"{bus} {len(r.data.get('frames', []))} frames ({r.data.get('count_total')} seen)"
            ),
        )

    async def serial_read(
        port: Annotated[IdStr, Field(description="Serial port id, e.g. dut_console.")],
        ctx: Context,
        duration_ms: Annotated[int, Field(strict=True, gt=0)] = 1000,
        max_bytes: Annotated[int, Field(strict=True, gt=0, le=65536)] = 4096,
        pattern: Annotated[str | None, Field(max_length=200)] = None,
    ) -> Annotated[CallToolResult, envelope_model("serial_read", SerialReadData)]:
        return await a.command(
            ctx,
            lambda who: a.agent.serial_read(
                who, port, duration_ms=duration_ms, max_bytes=max_bytes, pattern=pattern
            ),
            lambda r: f"{port} {r.data.get('bytes')} bytes, matched={r.data.get('matched')}",
        )

    server.add_tool(psu_measure, description=MEASURE, annotations=READ, structured_output=True)
    server.add_tool(dmm_measure, description=DMM_MEASURE, annotations=READ, structured_output=True)
    server.add_tool(can_read, description=CAN_READ, annotations=READ, structured_output=True)
    server.add_tool(serial_read, description=SERIAL_READ, annotations=READ, structured_output=True)

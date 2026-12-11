"""The bench as the agent sees it: an MCP client for BenchWarden and a typed view of
`bench_describe`.

Every bench interaction of the validator goes through BenchWarden's MCP tools as an agent
principal: describe, plan_validate, run_start, run_status, run_report, run_failures. The validator
never talks to an instrument.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import anyio

# How long one bench tool call may wait for its answer (Ruling 42). The pipeline's
# Options.call_timeout_s defaults to this; change the default here, nowhere else.
DEFAULT_CALL_TIMEOUT_S = 60.0


class BenchError(Exception):
    """A BenchWarden tool call failed or returned something unexpected."""


class BenchTimeout(BenchError):
    """A BenchWarden tool call got no answer within the call timeout."""


@dataclass(frozen=True)
class ToolResult:
    ok: bool
    text: str
    envelope: dict[str, Any]

    @property
    def data(self) -> dict[str, Any]:
        data = self.envelope.get("data")
        return dict(data) if isinstance(data, dict) else {}


class BenchClient:
    """Thin async wrapper over an MCP client session (one per pipeline run).

    Every call waits at most `timeout_s` for its answer, then raises BenchTimeout. The bound is
    an anyio cancel scope around the whole call, so it holds wherever the call stalls: the
    write, the HTTP request or the wait for the response. The MCP client then cancels the
    abandoned request, and the session stays usable."""

    def __init__(self, session: Any, timeout_s: float = DEFAULT_CALL_TIMEOUT_S) -> None:
        self._s = session
        self.timeout_s = timeout_s

    async def call(self, tool: str, args: dict[str, Any] | None = None) -> ToolResult:
        """Raises BenchTimeout when no answer comes in time, and BenchError when the MCP
        session fails the request (for example, the connection closed)."""
        from mcp import MCPError

        result: Any = None
        try:
            with anyio.move_on_after(self.timeout_s):
                result = await self._s.call_tool(tool, args or {})
        except MCPError as exc:
            raise BenchError(f"{tool} failed: {exc}") from None
        if result is None:
            raise BenchTimeout(f"The bench did not answer {tool} within {self.timeout_s:g} s.")
        content = result.structured_content
        text = ""
        if result.content:
            text = str(getattr(result.content[0], "text", ""))
        envelope = dict(content) if isinstance(content, dict) else {}
        return ToolResult(not bool(result.is_error), text, envelope)

    async def expect(self, tool: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        """Call a tool that must succeed; return its `data`. Raises BenchError."""
        r = await self.call(tool, args)
        if not r.ok:
            raise BenchError(f"{tool} failed: {r.text or r.envelope.get('reasons')}")
        return r.data


@asynccontextmanager
async def connect(
    mcp_url: str, token: str, *, timeout_s: float = DEFAULT_CALL_TIMEOUT_S
) -> AsyncIterator[BenchClient]:
    """An MCP session over Streamable HTTP with the agent's bearer token. The connection
    handshake and each tool call wait at most `timeout_s` for an answer; then BenchTimeout.

    The session lives in its own task, so the handshake can be bounded: a cancel scope can't
    wrap only the entry of a context manager that opens a task group."""
    import httpx2
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client

    headers = {"Authorization": f"Bearer {token}"}
    # The httpx timeout is only a backstop, so it must fire after the per-call timeout: an
    # httpx timeout does not fail one call, it ends the whole MCP session with an error group.
    http_timeout = max(120.0, timeout_s + 30.0)
    ready, done = anyio.Event(), anyio.Event()
    sessions: list[Any] = []

    async def session() -> None:
        async with (
            httpx2.AsyncClient(headers=headers, timeout=http_timeout) as http,
            Client(streamable_http_client(mcp_url, http_client=http)) as client,
        ):
            sessions.append(client)
            ready.set()
            await done.wait()

    async with anyio.create_task_group() as tg:
        tg.start_soon(session)
        with anyio.move_on_after(timeout_s):
            await ready.wait()
        timed_out = not ready.is_set()
        if timed_out:
            tg.cancel_scope.cancel()  # raised below, outside the group: not wrapped in one
        else:
            try:
                yield BenchClient(sessions[0], timeout_s)
            finally:
                done.set()
    if timed_out:
        raise BenchTimeout(
            f"The bench did not answer the connection handshake within {timeout_s:g} s."
        )


# ------------------------------------------------------------------ bench_describe, typed
@dataclass(frozen=True)
class Device:
    id: str
    type: str
    driver: str
    channels: tuple[str, ...] = ()
    points: tuple[str, ...] = ()
    labels: dict[str, str] = field(default_factory=dict)
    disabled: str | None = None


@dataclass(frozen=True)
class OpLimits:
    allow: bool
    voltage_min: float | None = None
    voltage_max: float | None = None
    current_limit_min: float | None = None
    current_limit_max: float | None = None
    approval: str | None = None
    rate_limit: str | None = None


@dataclass
class BenchInfo:
    """What the plan may use: devices, their channels/points, and the policy's psu.set limits."""

    name: str
    description: str
    devices: dict[str, Device]
    rules: dict[str, dict[str, OpLimits]]
    connections: list[dict[str, Any]]
    raw: dict[str, Any]

    def of_type(self, kind: str) -> list[Device]:
        return [d for d in self.devices.values() if d.type == kind and not d.disabled]

    def psu_limits(self, device: str) -> OpLimits | None:
        return self.rules.get(device, {}).get("psu.set")

    def op_allowed(self, device: str, op: str) -> bool:
        rule = self.rules.get(device, {}).get(op)
        return bool(rule and rule.allow)

    def summary(self) -> str:
        """A compact plain-text description for the model."""
        lines = [f"Bench {self.name}: {self.description.strip()}"]
        for d in self.devices.values():
            extra = []
            if d.channels:
                extra.append("channels " + ", ".join(d.channels))
            if d.points:
                extra.append("test points " + ", ".join(d.points))
            ops = [
                op + (f" (rate limit {r.rate_limit})" if r.rate_limit else "")
                for op, r in sorted(self.rules.get(d.id, {}).items())
                if r.allow
            ]
            if ops:
                extra.append("allowed ops " + ", ".join(ops))
            state = f" (DISABLED: {d.disabled})" if d.disabled else ""
            lines.append(f"- {d.id}: type {d.type}, driver {d.driver}; {'; '.join(extra)}{state}")
            for key, label in d.labels.items():
                lines.append(f"    {key}: {label}")
        for dev, dev_rules in self.rules.items():
            lim = dev_rules.get("psu.set")
            if lim and lim.allow:
                lines.append(
                    f"- policy limits {dev} psu.set: voltage "
                    f"{lim.voltage_min}..{lim.voltage_max} V, current_limit "
                    f"{lim.current_limit_min}..{lim.current_limit_max} A"
                )
        for c in self.connections:
            lines.append(f"- connection {c.get('from')} -> {c.get('to')}: {c.get('note', '')}")
        return "\n".join(lines)


def _names(value: Any) -> tuple[str, ...]:
    if isinstance(value, dict):
        return tuple(str(k) for k in value)
    if isinstance(value, list):
        out = []
        for item in value:
            if isinstance(item, dict):
                out.append(str(item.get("id") or item.get("name") or item.get("point") or ""))
            else:
                out.append(str(item))
        return tuple(x for x in out if x)
    return ()


def _labels(value: Any) -> dict[str, str]:
    labels: dict[str, str] = {}
    if isinstance(value, dict):
        for k, v in value.items():
            if isinstance(v, dict) and v.get("label"):
                labels[str(k)] = str(v["label"])
            elif isinstance(v, str):
                labels[str(k)] = v
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, dict):
                key = str(item.get("id") or item.get("name") or item.get("point") or "")
                if key and item.get("label"):
                    labels[key] = str(item["label"])
    return labels


def _num(value: Any) -> float | None:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def parse_describe(data: dict[str, Any]) -> BenchInfo:
    """Turn `bench_describe` data into BenchInfo. Tolerant of extra fields."""
    bench = data.get("bench") or {}
    devices: dict[str, Device] = {}
    for d in data.get("devices") or []:
        if not isinstance(d, dict) or not d.get("id"):
            continue
        dtype = str(d.get("type") or "")
        if dtype == "" and str(d.get("driver", "")).startswith("sim.ecu"):
            dtype = "sim"
        labels = {
            **_labels(d.get("channels")),
            **_labels(d.get("points")),
            **_labels(d.get("relays")),
        }
        devices[str(d["id"])] = Device(
            id=str(d["id"]),
            type=dtype,
            driver=str(d.get("driver") or ""),
            channels=_names(d.get("channels")),
            points=_names(d.get("points")),
            labels=labels,
            disabled=str(d.get("disabled_reason") or "disabled") if d.get("disabled") else None,
        )
    rules: dict[str, dict[str, OpLimits]] = {}
    for dev, ops in (data.get("effective_rules") or {}).items():
        if not isinstance(ops, dict):
            continue
        for op, rule in ops.items():
            if not isinstance(rule, dict):
                continue
            limits = rule.get("limits") or {}
            volt = limits.get("voltage") or {}
            cur = limits.get("current_limit") or {}
            approval = rule.get("approval")
            rate = rule.get("rate_limit") or {}
            rules.setdefault(str(dev), {})[str(op)] = OpLimits(
                allow=bool(rule.get("allow")),
                voltage_min=_num(volt.get("min")),
                voltage_max=_num(volt.get("max")),
                current_limit_min=_num(cur.get("min")),
                current_limit_max=_num(cur.get("max")),
                approval=str(approval) if approval else None,
                rate_limit=f"{rate['max']} per {rate['per']}" if rate.get("max") else None,
            )
    return BenchInfo(
        name=str(bench.get("name") or "bench"),
        description=str(bench.get("description") or ""),
        devices=devices,
        rules=rules,
        connections=[c for c in data.get("connections") or [] if isinstance(c, dict)],
        raw=data,
    )

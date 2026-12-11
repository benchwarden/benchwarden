"""The tool result envelope, text lines and output bounding (MCP_INTERFACE §1, MCP-4, MCP-5).

Every tool returns `structuredContent` = the envelope
`{ok, decision, reasons, approval_id, audit_seq, data, truncated, next_cursor}` plus one short
text line. `isError` is true exactly when `ok` is false (denials, approval required, execution
errors); these are never protocol errors.

Bounding: the serialized envelope must fit `limits.max_tool_output_bytes`. If it doesn't, the
largest list or string inside `data` is cut (lists keep their first items, `device_text` keeps
its *last* characters) until it fits, and `truncated` is set. If cutting `data` is not enough,
the reasons are cut too (details, then messages). The text line is capped at the same size.
Nothing is ever cut silently.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime
from typing import Any, Literal

from mcp.types import CallToolResult, TextContent
from pydantic import BaseModel, ConfigDict, Field, create_model

from benchwarden.services.agent import ExecutionResult

Decision = Literal["allow", "deny", "approval_required"]


class ReasonOut(BaseModel):
    """One reason: a code, a sentence, the rule it comes from and details (hint, values)."""

    code: str
    message: str
    rule_id: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)


class DataBase(BaseModel):
    """Base of the per-tool `data` models: documented fields, extra keys allowed."""

    model_config = ConfigDict(extra="allow")


def envelope_model(tool: str, data_model: type[DataBase]) -> type[BaseModel]:
    """The output schema of one tool: the envelope with its `data` model."""
    name = "".join(part.capitalize() for part in tool.split("_")) + "Result"
    model: type[BaseModel] = create_model(
        name,
        ok=(bool, ...),
        decision=(Decision | None, None),
        reasons=(list[ReasonOut], Field(default_factory=list)),
        approval_id=(str | None, None),
        audit_seq=(int | None, None),
        data=(data_model, Field(default_factory=data_model)),
        truncated=(bool, False),
        next_cursor=(str | None, None),
    )
    return model


# ------------------------------------------------------------------ building results
def from_execution(result: ExecutionResult, summary: str) -> tuple[dict[str, Any], str]:
    """Envelope and text line for a command that went through the executor."""
    reasons = [dict(r.to_dict()) for r in result.reasons]
    if result.ok is False and result.outcome.value == "allow" and result.error_code:
        # Allowed but failed while executing (driver error, action failed, cancelled).
        reasons = [
            {"code": result.error_code, "message": result.error_message or "", "details": {}}
        ]
    env: dict[str, Any] = {
        "ok": result.ok,
        "decision": result.outcome.value,
        "reasons": reasons,
        "approval_id": result.approval_id,
        "audit_seq": result.audit_seq,
        "data": dict(result.data),
        "truncated": False,
        "next_cursor": None,
    }
    return env, text_line(env, summary)


def from_data(
    data: Mapping[str, Any], summary: str, *, next_cursor: str | None = None
) -> tuple[dict[str, Any], str]:
    """Envelope and text line for a tool that touches no device (decision null)."""
    env: dict[str, Any] = {
        "ok": True,
        "decision": None,
        "reasons": [],
        "approval_id": None,
        "audit_seq": None,
        "data": dict(data),
        "truncated": False,
        "next_cursor": next_cursor,
    }
    return env, f"OK {summary}"


def from_error(code: str, message: str, hint: str | None = None) -> tuple[dict[str, Any], str]:
    """Envelope and text line for a request the service refused (bad path, unknown id...)."""
    reason = {
        "code": code,
        "message": message,
        "rule_id": None,
        "details": {"hint": hint} if hint else {},
    }
    env: dict[str, Any] = {
        "ok": False,
        "decision": None,
        "reasons": [reason],
        "approval_id": None,
        "audit_seq": None,
        "data": {},
        "truncated": False,
        "next_cursor": None,
    }
    text = f"ERROR {code}: {message.rstrip('.')}"
    return env, text + (f" (hint: {hint.rstrip('.')})" if hint else "")


def text_line(env: Mapping[str, Any], summary: str, expires: datetime | None = None) -> str:
    """The §1.2 text line for clients that only show text."""
    seq = env.get("audit_seq")
    audit = f" (audit #{seq})" if seq is not None else ""
    decision = env.get("decision")
    reasons = env.get("reasons") or []
    first = reasons[0] if reasons else {}
    if decision == "approval_required":
        aid = env.get("approval_id")
        when = f" (expires {expires:%H:%M} UTC)" if expires else ""
        return (
            f"APPROVAL REQUIRED {aid}{when}. Ask a human to run: benchwarden approvals approve "
            f"{aid}, then call this tool again with the same arguments plus "
            f'approval_id="{aid}".'
        )
    if decision == "deny":
        rule = f" (rule {first['rule_id']})" if first.get("rule_id") else ""
        return f"DENIED {first.get('code')}: {str(first.get('message', '')).rstrip('.')}{rule}"
    if not env.get("ok"):
        return f"ERROR {first.get('code')}: {str(first.get('message', '')).rstrip('.')}{audit}"
    return f"OK {summary}{audit}"


def to_result(env: dict[str, Any], text: str, max_bytes: int) -> CallToolResult:
    """The CallToolResult (bounded): structured envelope + one text line."""
    bounded = bound(env, max_bytes)
    return CallToolResult(
        content=[TextContent(type="text", text=bound_text(text, max_bytes))],
        structured_content=bounded,
        is_error=not bounded["ok"],
    )


# ------------------------------------------------------------------ bounding (MCP-5)
def _size(env: Mapping[str, Any]) -> int:
    return len(json.dumps(env, ensure_ascii=False, default=str).encode("utf-8"))


def _largest(data: dict[str, Any]) -> tuple[dict[str, Any], str] | None:
    """(container, key) of the largest list or string in `data`, one level deep."""
    best: tuple[dict[str, Any], str] | None = None
    best_size = 0
    candidates: list[tuple[dict[str, Any], str]] = [(data, k) for k in data]
    for v in data.values():
        if isinstance(v, dict):
            candidates += [(v, kk) for kk in v]
    for container, key in candidates:
        value = container[key]
        if isinstance(value, list | str) and len(value) > 0:
            size = len(json.dumps(value, ensure_ascii=False, default=str))
            if size > best_size:
                best, best_size = (container, key), size
    return best


def _shrink_reasons(reasons: list[dict[str, Any]]) -> bool:
    """One step of cutting the reasons; False when there is nothing left to cut."""
    if not reasons:
        return False
    largest = max(reasons, key=lambda r: len(json.dumps(r, ensure_ascii=False, default=str)))
    if largest.get("details"):
        largest["details"] = {}  # values and hints are echoes of the request: drop them first
        return True
    for key in ("message", "rule_id", "code"):
        value = largest.get(key)
        if isinstance(value, str) and value:
            largest[key] = value[: len(value) // 2]
            return True
    if len(reasons) > 1:
        reasons.pop()
        return True
    return False


def bound(env: dict[str, Any], max_bytes: int) -> dict[str, Any]:
    """Cut the envelope until it fits `max_bytes`; set `truncated` if anything was cut.

    `data` is cut first (largest list or string first); if that is not enough, `data` is
    emptied and the reasons are cut (details first, then messages, then extra reasons), so an
    oversized message or echoed value can never push the result past the cap. Pure.
    """
    if _size(env) <= max_bytes:
        return env
    out: dict[str, Any] = json.loads(json.dumps(env, ensure_ascii=False, default=str))
    out["truncated"] = True
    data = out["data"]
    while _size(out) > max_bytes:
        target = _largest(data)
        if target is None:
            break
        container, key = target
        value = container[key]
        if isinstance(value, str):
            cut = len(value) // 2
            # device text: the most recent output is the useful part
            container[key] = value[-cut:] if key == "device_text" and cut else value[:cut]
        else:
            container[key] = value[: len(value) // 2]
    if _size(out) > max_bytes:
        out["data"] = {}
    while _size(out) > max_bytes and _shrink_reasons(out["reasons"]):
        pass
    return out


def bound_text(text: str, max_bytes: int) -> str:
    """The text line cut to `max_bytes` UTF-8 bytes (with a trailing "…" when cut). Pure."""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    return raw[: max(max_bytes - 3, 0)].decode("utf-8", errors="ignore") + "…"

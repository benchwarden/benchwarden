"""Envelope building, text lines and bounding (MCP-4, MCP-5)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from benchwarden.mcp_server.envelope import bound, from_data, from_error, text_line, to_result


def size(env: dict[str, Any]) -> int:
    return len(json.dumps(env).encode())


def test_small_results_are_untouched() -> None:
    env, text = from_data({"a": 1}, "fine")
    assert bound(env, 1000) is env and text == "OK fine"


def test_lists_are_cut_from_the_end_and_flagged() -> None:
    env, _ = from_data({"frames": [{"i": i, "pad": "x" * 50} for i in range(200)]}, "")
    out = bound(env, 2000)
    assert out["truncated"] and size(out) <= 2000
    assert out["data"]["frames"][0]["i"] == 0  # the first items are kept
    assert not env["truncated"]  # the original is not modified


def test_device_text_keeps_its_end() -> None:
    env, _ = from_data({"device_text": "a" * 5000 + "THE END"}, "")
    out = bound(env, 1000)
    assert out["truncated"] and out["data"]["device_text"].endswith("THE END")


def test_nested_lists_are_cut() -> None:
    env, _ = from_data({"inner": {"rows": ["y" * 100] * 100}}, "")
    out = bound(env, 1500)
    assert out["truncated"] and size(out) <= 1500


def test_data_that_cannot_shrink_is_dropped() -> None:
    env, _ = from_data({"n": 1}, "")
    out = bound({**env, "reasons": [{"code": "X", "message": "m" * 3000}]}, 500)
    assert out["data"] == {} and out["truncated"]


def test_text_lines() -> None:
    env, text = from_error("INVALID_PARAMS", "Bad path.", "Use runs/.")
    assert text == "ERROR INVALID_PARAMS: Bad path (hint: Use runs/)"
    assert from_error("X", "No hint.")[1] == "ERROR X: No hint"
    approval = {"decision": "approval_required", "approval_id": "apr_1", "ok": False}
    line = text_line(approval, "", datetime(2026, 10, 3, 18, 17, tzinfo=UTC))
    assert line.startswith("APPROVAL REQUIRED apr_1 (expires 18:17 UTC).")
    assert text_line(approval, "").startswith("APPROVAL REQUIRED apr_1.")
    deny = {"decision": "deny", "ok": False, "reasons": [{"code": "LOCKED", "message": "m."}]}
    assert text_line(deny, "") == "DENIED LOCKED: m"
    result = to_result({**env}, text, 10_000)
    assert result.is_error and result.structured_content == env

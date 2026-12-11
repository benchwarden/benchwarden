"""Argument caps on every tool and an envelope that always fits (SEC-4, MCP-5).

An oversized argument is refused by the SDK's argument validation before the tool runs, so it
never reaches the services or the audit; and whatever a result holds, the envelope (reasons
included) and the text line fit `limits.max_tool_output_bytes`.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from benchwarden.core.audit import iter_records
from benchwarden.mcp_server.envelope import bound, bound_text, from_error, to_result
from benchwarden.mcp_server.tools.bounds import MAX_ID_LENGTH
from benchwarden.services.bench import BenchRuntime
from tests.integration.conftest import make_project, start
from tests.mcp_server.helpers import call, env, server_for, text

BIG = "x" * 300_000
LONG_ID = "d" * (MAX_ID_LENGTH + 1)


@pytest.fixture
def rt(tmp_path: Path) -> Iterator[BenchRuntime]:
    runtime = start(make_project(tmp_path), tmp_path / "data")
    yield runtime
    runtime.shutdown()


def audit_bytes(rt: BenchRuntime) -> int:
    return sum(len(json.dumps(r)) for r in iter_records(rt.data_dir / "audit"))


OVERSIZE: list[tuple[str, dict[str, Any]]] = [
    ("psu_set", {"device": LONG_ID, "channel": "ch1", "voltage": 1.0, "current_limit": 1.0}),
    ("psu_set", {"device": "psu1", "channel": BIG, "voltage": 1.0, "current_limit": 1.0}),
    (
        "psu_set",
        {
            "device": "psu1",
            "channel": "ch1",
            "voltage": 1.0,
            "current_limit": 1.0,
            "approval_id": BIG,
        },
    ),
    ("psu_output", {"device": BIG, "channel": "ch1", "enabled": False}),
    ("relay_set", {"device": "relays", "relay": BIG, "state": "open"}),
    ("can_send", {"bus": BIG, "id": 1, "data": "00"}),
    (
        "can_periodic_start",
        {"bus": "can0", "id": 1, "data": "00", "period_ms": 10, "duration": BIG},
    ),
    ("can_periodic_stop", {"bus": "can0", "task_id": BIG}),
    ("serial_write", {"port": BIG, "data": "x"}),
    ("action_run", {"name": BIG}),
    ("action_run", {"name": "flash_ecu", "params": {"image": BIG}}),
    ("action_run", {"name": "flash_ecu", "params": {f"k{i}": 1 for i in range(40)}}),
    ("action_run", {"name": "flash_ecu", "params": {"k": [[[[[1]]]]]}}),
    ("action_status", {"action_id": BIG}),
    ("psu_measure", {"device": BIG, "channel": "ch1"}),
    ("dmm_measure", {"device": BIG, "point": "TP_3V3", "quantity": "dc_voltage"}),
    ("dmm_measure", {"device": "dmm1", "point": LONG_ID, "quantity": "dc_voltage"}),
    ("dmm_measure", {"device": "dmm1", "point": "TP_3V3", "quantity": BIG}),
    ("can_read", {"bus": BIG}),
    ("can_read", {"bus": "can0", "ids": list(range(300))}),
    ("serial_read", {"port": BIG}),
    ("policy_check", {"op": "psu.set", "device": BIG, "params": {}}),
    ("policy_check", {"op": "psu.set", "device": "psu1", "params": {"voltage": BIG}}),
    ("policy_check", {"op": "psu.set", "device": "psu1", "params": {"x": ["a" * 4000] * 5}}),
    ("policy_check", {"op": "psu.set", "device": "psu1", "params": {}, "channel": BIG}),
    ("bench_safe_state", {"reason": BIG}),
    ("approval_status", {"approval_id": BIG}),
    ("plan_validate", {"plan_file": BIG}),
    ("plan_validate", {"plan_file": "plans/x.yaml", "deadline": BIG}),
    ("run_start", {"plan_file": BIG}),
    ("run_status", {"run_id": BIG}),
    ("run_list", {"status": BIG}),
    ("run_list", {"cursor": BIG}),
    ("run_abort", {"run_id": "run_00000001", "reason": BIG}),
    ("run_report", {"run_id": BIG}),
    ("run_failures", {"run_id": "run_00000001", "cursor": BIG}),
    ("run_compare", {"run_id": "run_00000001", "baseline_run_id": BIG}),
    ("artifact_list", {"run_id": BIG}),
    ("artifact_read", {"path": BIG}),
    ("can_trace_summary", {"path": BIG}),
    ("audit_tail", {"kind": BIG}),
]


@pytest.mark.parametrize(
    ("tool", "args"), OVERSIZE, ids=[f"{t}-{i}" for i, (t, _) in enumerate(OVERSIZE)]
)
def test_oversized_arguments_are_invalid_and_never_audited(
    rt: BenchRuntime, tool: str, args: dict[str, Any]
) -> None:
    before = audit_bytes(rt)
    r = call(server_for(rt), tool, args)
    assert r.is_error
    assert r.structured_content is None  # refused by argument validation, not by a service
    assert "validation error" in text(r)
    assert audit_bytes(rt) - before < 10_000  # nothing of the argument reached the audit
    assert BIG not in json.dumps([dict(x) for x in iter_records(rt.data_dir / "audit")])


def test_ids_at_the_cap_still_reach_the_policy(rt: BenchRuntime) -> None:
    longest = "d" * MAX_ID_LENGTH
    r = call(
        server_for(rt),
        "psu_set",
        {"device": longest, "channel": "ch1", "voltage": 1.0, "current_limit": 1.0},
    )
    assert r.is_error and env(r)["decision"] == "deny"  # an unknown device: an audited deny
    assert env(r)["audit_seq"] is not None


# ------------------------------------------------------------------ bound()
def _size(e: dict[str, Any]) -> int:
    return len(json.dumps(e, ensure_ascii=False).encode("utf-8"))


@pytest.mark.parametrize("cap", [400, 1000, 4096])
def test_huge_reasons_are_cut_to_fit(cap: int) -> None:
    env_, _ = from_error("INVALID_PARAMS", "m" * 200_000, "h" * 50_000)
    env_["reasons"] += [
        {"code": "UNKNOWN_DEVICE", "message": "é" * 9000, "rule_id": "r" * 5000, "details": {}}
    ]
    env_["data"] = {"items": ["z" * 1000] * 50}
    out = bound(env_, cap)
    assert _size(out) <= cap and out["truncated"]
    assert out["reasons"] and out["reasons"][0]["code"] == "INVALID_PARAMS"
    assert out["ok"] is False


def test_to_result_bounds_the_text_line_too() -> None:
    env_, line = from_error("INVALID_PARAMS", "m" * 100_000)
    result = to_result(env_, line, 2048)
    assert result.structured_content is not None
    assert _size(dict(result.structured_content)) <= 2048
    first = result.content[0]
    assert len(getattr(first, "text", "").encode("utf-8")) <= 2048
    assert bound_text("short", 10) == "short"
    cut = bound_text("ä" * 100, 11)
    assert cut.endswith("…") and len(cut.encode("utf-8")) <= 11

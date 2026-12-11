"""Shared fixtures for policy engine tests: the sim bench, variants, states and a runner."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from benchwarden.clock import FakeClock
from benchwarden.core.commands import Command, Origin
from benchwarden.core.policy import (
    CompiledPolicy,
    EvalContext,
    Evaluation,
    Principal,
    RateState,
    evaluate,
)
from benchwarden.core.state import BenchState, safe_projection
from tests.sim_project import (
    bench_from,
    policy_from,
    sim_bench,
    sim_bench_data,
    sim_policy,
    sim_policy_data,
)

# Thursday 2026-10-01 12:00 in Berlin (CEST): inside lab_hours, outside nights_and_weekends.
T_NOON = datetime(2026, 10, 1, 10, 0, tzinfo=UTC)
T_EVENING = datetime(2026, 10, 1, 18, 0, tzinfo=UTC)  # 20:00 Berlin
HASH = "sha256:" + "ab" * 32

POLICY = CompiledPolicy.compile(sim_policy(), sim_bench())
LAYOUT = POLICY.layout

SAFE = safe_projection(LAYOUT, T_NOON)
# K1 closed, setpoints known, output off.
READY = SAFE.with_commanded(
    {"psu1.ch1.voltage": 12.0, "psu1.ch1.current_limit": 2.0, "relays.K1": "closed"}, T_NOON
)
POWERED = READY.with_commanded({"psu1.ch1.output": True}, T_NOON)

Edit = Callable[[dict[str, Any]], None]


def variant(policy_edit: Edit | None = None, bench_edit: Edit | None = None) -> CompiledPolicy:
    """The sim policy/bench with edits applied to their YAML data."""
    p, b = sim_policy_data(), sim_bench_data()
    if policy_edit:
        policy_edit(p)
    if bench_edit:
        bench_edit(b)
    return CompiledPolicy.compile(policy_from(p), bench_from(b))


def with_viewer(p: dict[str, Any]) -> None:
    p["principals"]["viewer"] = {"kind": "human", "role": "observer"}


def principal(name: str, policy: CompiledPolicy = POLICY) -> Principal:
    entry = policy.policy.principals.get(name)
    if entry is None:
        return Principal(name, "agent", "operator")
    return Principal(name, entry.kind, entry.role)


def run(
    op: str,
    device: str | None,
    params: dict[str, Any] | None = None,
    *,
    state: BenchState = READY,
    who: str = "claude-agent",
    ctx: EvalContext | None = None,
    policy: CompiledPolicy = POLICY,
    rate: RateState | None = None,
    at: datetime = T_NOON,
    mono: float = 1000.0,
) -> Evaluation:
    command = Command(op, device, params or {}, origin=Origin.INTERACTIVE, principal=who)
    return evaluate(
        command,
        state,
        policy,
        principal(who, policy),
        ctx or EvalContext(),
        FakeClock(at, mono=mono),
        rate or {},
    )


def psu_set(voltage: float = 12.0, current: float = 2.0, channel: str = "ch1") -> dict[str, Any]:
    return {"channel": channel, "voltage": voltage, "current_limit": current}

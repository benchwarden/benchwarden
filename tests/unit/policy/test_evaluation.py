"""Evaluation semantics beyond the case table: rate buckets per eval mode (POL-5, POL-15),
decision fields, would_need_approval and the absence of side effects (POL-1)."""

from __future__ import annotations

import copy
from datetime import UTC, datetime

import pytest

from benchwarden.clock import FakeClock
from benchwarden.config.canonical import document_hash
from benchwarden.core.commands import Command, Energy
from benchwarden.core.policy import (
    Bucket,
    CompiledPolicy,
    EvalContext,
    EvalMode,
    Outcome,
    ResolvedApproval,
    RunContext,
    evaluate,
)
from benchwarden.core.policy.decision import Reason, format_utc
from benchwarden.errors import ReasonCode
from tests.sim_project import sim_bench, sim_policy
from tests.unit.policy.helpers import (
    POLICY,
    POWERED,
    READY,
    T_EVENING,
    T_NOON,
    principal,
    psu_set,
    run,
)

KEY = ("claude-agent", "psu1", "psu.set")


def test_execute_allow_returns_bucket_update_without_storing_it() -> None:
    rate: dict[tuple[str, str, str], Bucket] = {}
    result = run("psu.set", "psu1", psu_set(), rate=rate, mono=42.0)
    assert result.decision.allowed
    # Fresh bucket: capacity 60, one token taken, at the evaluation's monotonic time.
    assert result.rate_update == (KEY, Bucket(tokens=59.0, updated=42.0))
    assert rate == {}  # the snapshot is untouched; the executor commits


def test_check_mode_takes_no_token() -> None:
    result = run("psu.set", "psu1", psu_set(), ctx=EvalContext(eval_mode=EvalMode.CHECK))
    assert result.decision.allowed and result.rate_update is None


def test_preflight_takes_no_token() -> None:
    result = run(
        "psu.set",
        "psu1",
        psu_set(),
        ctx=EvalContext(eval_mode=EvalMode.PREFLIGHT, run=RunContext("r", unattended=True)),
    )
    assert result.decision.allowed and result.rate_update is None


def test_denied_or_pending_command_takes_no_token() -> None:
    denied = run("psu.set", "psu1", psu_set(24.0))
    assert denied.rate_update is None
    # relay.set has no rate limit; use a CAN frame that needs approval (can.send is limited).
    pending = run("can.send", "can0", {"id": 0x7E0, "data": "02 11 01"})
    assert pending.decision.outcome is Outcome.APPROVAL_REQUIRED
    assert pending.rate_update is None


def test_run_uses_its_own_bucket_key() -> None:
    result = run("psu.set", "psu1", psu_set(), ctx=EvalContext(run=RunContext("run_7", False)))
    assert result.rate_update is not None
    assert result.rate_update[0] == ("run:run_7", "psu1", "psu.set")


def test_refill_over_time_allows_again() -> None:
    empty = {KEY: Bucket(tokens=0.0, updated=1000.0)}
    assert not run("psu.set", "psu1", psu_set(), rate=empty, mono=1000.5).decision.allowed
    assert run("psu.set", "psu1", psu_set(), rate=empty, mono=1001.0).decision.allowed


def test_decision_fields() -> None:
    result = run("psu.set", "psu1", psu_set(24.0), at=T_EVENING)
    decision = result.decision
    assert decision.policy_hash == document_hash(sim_policy())
    assert decision.policy_hash.startswith("sha256:")
    assert decision.evaluated_at == T_EVENING
    assert decision.to_dict()["evaluated_at"] == "2026-10-01T18:00:00.000000Z"
    assert set(decision.to_dict()) == {"outcome", "reasons", "policy_hash", "evaluated_at"}


def test_context_at_moves_windows_not_evaluated_at() -> None:
    result = run(
        "psu.set", "psu1", psu_set(), ctx=EvalContext(eval_mode=EvalMode.PREFLIGHT, at=T_EVENING)
    )
    assert result.decision.evaluated_at == T_NOON


def test_explicit_policy_hash() -> None:
    compiled = CompiledPolicy.compile(sim_policy(), sim_bench(), policy_hash="sha256:x")
    assert compiled.policy_hash == "sha256:x"


def test_would_need_approval_even_with_valid_approval() -> None:
    k4 = {"relay": "K4", "state": "closed"}
    approved = run("relay.set", "relays", k4, ctx=EvalContext(approval=ResolvedApproval("a", True)))
    assert approved.decision.allowed and approved.would_need_approval
    plain = run("psu.set", "psu1", psu_set())
    assert plain.decision.allowed and not plain.would_need_approval
    denied = run("relay.set", "relays", k4, state=POWERED)
    assert not denied.would_need_approval  # denied before the approval step


def test_approval_invalid_without_problem_text() -> None:
    result = run(
        "psu.set", "psu1", psu_set(), ctx=EvalContext(approval=ResolvedApproval("apr_9", False))
    )
    (reason,) = result.decision.reasons
    assert reason.message == "Approval apr_9 cannot be used: it is not valid for this request"


@pytest.mark.parametrize(
    ("op", "device", "params", "energy"),
    [
        ("psu.output", "psu1", {"channel": "ch1", "enabled": True}, Energy.ENERGIZING),
        ("psu.set", "psu1", psu_set(), Energy.NEUTRAL),
        ("psu.measure", "psu1", {"channel": "ch1"}, Energy.READ),
        ("psu.set", "psu1", {"channel": "ch1"}, None),  # params invalid: not classified
    ],
)
def test_energy_is_reported(
    op: str, device: str, params: dict[str, object], energy: object
) -> None:
    assert run(op, device, params).energy == energy


def test_inputs_are_not_mutated() -> None:
    params = psu_set(5.0)
    snapshot = copy.deepcopy(params)
    state = POWERED
    entries_before = dict(state.entries)
    rate = {KEY: Bucket(tokens=3.0, updated=1.0)}
    run("psu.set", "psu1", params, state=state, rate=rate)
    assert params == snapshot
    assert dict(state.entries) == entries_before
    assert rate == {KEY: Bucket(tokens=3.0, updated=1.0)}


def test_reason_details_are_read_only() -> None:
    r = Reason(ReasonCode.NOT_ALLOWED, "m", "x", {"a": 1})
    with pytest.raises(TypeError):
        r.details["a"] = 2  # type: ignore[index]  # proving the mapping is read-only


def test_format_utc_normalizes_offsets() -> None:
    from datetime import timedelta, timezone

    at = datetime(2026, 10, 1, 20, 0, tzinfo=timezone(timedelta(hours=2)))
    assert format_utc(at) == "2026-10-01T18:00:00.000000Z"


def test_reads_clock_once() -> None:
    class CountingClock(FakeClock):
        calls = 0

        def now_utc(self) -> datetime:
            CountingClock.calls += 1
            return super().now_utc()

    clock = CountingClock(datetime(2026, 10, 1, 10, tzinfo=UTC))
    evaluate(
        Command("psu.set", "psu1", psu_set()),
        READY,
        POLICY,
        principal("claude-agent"),
        EvalContext(),
        clock,
        {},
    )
    assert CountingClock.calls == 1


# ---------------------------------------------------------------------------- fail closed
def _other_bench_state() -> object:
    """A state whose layout differs from the policy's bench (no K4, ch7 instead of ch1, can1)."""
    from benchwarden.core.state import BenchLayout, safe_projection
    from tests.sim_project import bench_from, sim_bench_data

    data = sim_bench_data()
    del data["devices"]["ecu"]
    del data["devices"]["relays"]["relays"]["K4"]
    data["devices"]["psu1"]["channels"] = {"ch7": {"label": "x"}}
    data["devices"]["can1"] = data["devices"].pop("can0")
    data["safe_state"]["steps"] = [{"op": "relay.set_safe", "device": "relays"}]
    data["connections"] = []
    return safe_projection(BenchLayout.from_bench(bench_from(data)))


def test_state_from_another_layout_fails_closed() -> None:
    other = _other_bench_state()
    # max_step: the output key is missing, so it counts as unknown.
    on = run("psu.set", "psu1", psu_set(), state=other)  # type: ignore[arg-type]
    assert [r.code for r in on.decision.reasons] == [ReasonCode.UNKNOWN_STATE]
    # Interlocks: the command cannot be projected onto a state that lacks the relay.
    # De-energizing needs no projection; K4's `approval: always` still applies.
    k4 = run("relay.set", "relays", {"relay": "K4", "state": "open"}, state=other)  # type: ignore[arg-type]
    assert k4.decision.outcome is Outcome.APPROVAL_REQUIRED
    k4 = run(
        "relay.set",
        "relays",
        {"relay": "K4", "state": "closed"},
        state=other,  # type: ignore[arg-type]
        ctx=EvalContext(approval=ResolvedApproval("a", True)),
    )
    assert [(r.code, r.rule_id) for r in k4.decision.reasons] == [
        (ReasonCode.UNKNOWN_STATE, "runtime.state")
    ]
    # Periodic tasks: the counter key is missing, so max_tasks cannot be checked.
    start = run(
        "can.periodic_start",
        "can0",
        {"id": 0x200, "data": "00", "period_ms": 100},
        state=other,  # type: ignore[arg-type]
    )
    assert [r.rule_id for r in start.decision.reasons] == [
        "devices.can0.can.periodic_start.max_tasks"
    ]


def test_windows_without_timezone_are_never_active() -> None:
    from tests.unit.policy.helpers import variant

    def edit(p: dict[str, object]) -> None:
        p["devices"]["dut_console"]["serial.write"]["windows"] = ["lab_hours"]  # type: ignore[index]
        del p["time_windows"]

    result = run("serial.write", "dut_console", {"data": "x"}, policy=variant(edit))
    assert [r.code for r in result.decision.reasons] == [ReasonCode.OUTSIDE_TIME_WINDOW]


def test_interlock_on_value_of_wrong_type_fails_closed() -> None:
    from tests.unit.policy.helpers import variant

    def edit(p: dict[str, object]) -> None:
        p["interlocks"].append(  # type: ignore[attr-defined]
            {"id": "hv", "forbid": {"all": [{"state": "psu1.ch1.voltage", "gt": 13.0}]}}
        )

    state = READY.with_commanded({"psu1.ch1.voltage": "high"}, T_NOON)
    result = run(
        "psu.output", "psu1", {"channel": "ch1", "enabled": True}, state=state, policy=variant(edit)
    )
    (reason,) = result.decision.reasons
    assert reason.code is ReasonCode.UNKNOWN_STATE
    assert (
        reason.message == "Interlock hv cannot be checked because a state value has the wrong type"
    )


def test_interlock_without_description() -> None:
    from tests.unit.policy.helpers import variant

    def edit(p: dict[str, object]) -> None:
        p["interlocks"][0]["description"] = ""  # type: ignore[index]

    k4 = {"relay": "K4", "state": "closed"}
    (reason,) = run("relay.set", "relays", k4, state=POWERED, policy=variant(edit)).decision.reasons
    assert reason.message == "Interlock no-short-while-powered would be violated by this relay.set"


def test_unknown_interlock_keys_are_listed() -> None:
    state = POWERED.mark_unknown(["relays.K4", "psu1.ch1.output"], T_NOON)
    (reason,) = run("can.send", "can0", {"id": 0x200, "data": "00"}, state=state).decision.reasons
    assert reason.message == (
        "Interlock no-short-while-powered cannot be checked because relays.K4, psu1.ch1.output "
        "are unknown"
    )


@pytest.mark.parametrize(
    "params",
    [
        {"channel": "ch1", "voltage": float("nan"), "current_limit": 1.0},
        {"channel": "x" * 100, "voltage": 1.0, "current_limit": 1.0},
        {"channel": ["ch1"], "voltage": 1.0, "current_limit": 1.0},
    ],
)
def test_invalid_input_echo_is_bounded_and_json_safe(params: dict[str, object]) -> None:
    (reason,) = run("psu.set", "psu1", params).decision.reasons
    assert reason.code is ReasonCode.INVALID_PARAMS
    assert "requested" not in reason.details

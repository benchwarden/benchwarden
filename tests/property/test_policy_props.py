"""Property tests for the policy engine.

- POL-1 determinism
- T-INV3-prop default deny (allow ⇒ an explicit matching rule exists and the checks pass)
- T-INV4-prop deny, never clamp (engine level)
- POL-7 observe mode never allows actuation or run.start
- POL-6 no allowed command sequence reaches a state that violates a forbid interlock
- T-INV10-unknown: unknown state never lets an interlock or max_step check pass; de-energizing
  commands are still allowed past them

The oracle below re-derives what an allow requires straight from the policy data. It does not
call the engine's helpers, so a bug shared by both would not hide itself.
"""

from __future__ import annotations

import copy
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from benchwarden.clock import FakeClock
from benchwarden.config.bench import Bench
from benchwarden.config.ops import OPS, OpClass
from benchwarden.core.commands import Command, Energy
from benchwarden.core.policy import (
    CompiledPolicy,
    EvalContext,
    Evaluation,
    Outcome,
    Principal,
    ResolvedApproval,
    evaluate,
)
from benchwarden.core.state import BenchState, safe_projection
from benchwarden.errors import ReasonCode
from tests.property.strategies import (
    BENCH,
    BENCH_LAYOUT,
    PRINCIPALS,
    SAFE_POSITION,
    commands,
    compiled,
    contexts,
    interlock,
    policy_data,
    principals,
    states,
)
from tests.sim_project import policy_from, sim_policy_data

T_NOON = datetime(2026, 10, 1, 10, 0, tzinfo=UTC)  # Thu 12:00 Berlin: lab_hours only
# Example counts come from the Hypothesis profile (tests/conftest.py: default/ci/nightly).
PROPS = settings(deadline=None, suppress_health_check=[HealthCheck.too_slow])


def _principal(name: str) -> Principal:
    entry = PRINCIPALS.get(name, {"kind": "agent", "role": "operator"})
    return Principal(name, entry["kind"], entry["role"])


def _eval(
    policy: CompiledPolicy,
    op: str,
    device: str | None,
    params: dict[str, Any],
    who: str = "agent",
    ctx: EvalContext | None = None,
    state: BenchState | None = None,
) -> Evaluation:
    return evaluate(
        Command(op, device, params),
        state if state is not None else safe_projection(policy.layout),
        policy,
        _principal(who),
        ctx or EvalContext(),
        FakeClock(T_NOON, mono=100.0),
        {},
    )


def sim_data(mode: str = "autonomous") -> dict[str, Any]:
    """The sim policy with the test principals (agent/viewer/boss) and the given mode."""
    data = sim_policy_data()
    data["principals"] = PRINCIPALS
    data["mode"] = mode
    return data


def _is_actuation(op: str) -> bool:
    spec = OPS.get(op)
    return spec is None or spec.op_class is not OpClass.READ


# ---------------------------------------------------------------------------- POL-1
@PROPS
@given(data=policy_data(), cmd=commands(), who=principals, ctx=contexts, state=states())
def test_determinism(
    data: dict[str, Any],
    cmd: tuple[str, str | None, dict[str, Any]],
    who: str,
    ctx: EvalContext,
    state: BenchState,
) -> None:
    op, device, params = cmd
    first = _eval(compiled(data), op, device, params, who, ctx, state)
    second = _eval(
        compiled(copy.deepcopy(data)), op, device, copy.deepcopy(params), who, ctx, state
    )
    assert first == second


# ---------------------------------------------------------------------------- T-INV3-prop
def _num(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _bytes(data: Any) -> bytes:
    """CAN data as written in YAML/JSON: a hex string ("02 10") or a list of ints."""
    return bytes.fromhex(data.replace(" ", "")) if isinstance(data, str) else bytes(data)


def _in_ids(can_id: int, ids: list[Any]) -> bool:
    return any(can_id == i if isinstance(i, int) else i["from"] <= can_id <= i["to"] for i in ids)


def _de_energizing(op: str, params: dict[str, Any]) -> bool:
    """A valid de-energizing command: output off, a relay to its safe position, stopping periodic
    frames. It stays allowed on a disabled device (ADR-0017 D2, POLICY_SPEC §7); mirrors
    `core.commands.classify` on this bench."""
    if op == "can.periodic_stop":
        return True
    if op == "psu.output":
        return params.get("enabled") is False
    if op == "relay.set":
        return SAFE_POSITION.get(str(params.get("relay"))) == params.get("state")
    return False


def _oracle_problems(
    data: dict[str, Any],
    op: str,
    device: str | None,
    params: dict[str, Any],
    who: str,
    ctx: EvalContext,
) -> list[str]:
    """Everything an allow requires, from the raw policy data. Empty list = may be allowed."""
    problems: list[str] = []
    entry = PRINCIPALS.get(who)
    if entry is None:
        return ["principal not declared"]
    actuation = _is_actuation(op)
    if actuation and entry["role"] != "operator":
        problems.append("role")
    if actuation and data["mode"] == "observe":
        problems.append("mode")
    if actuation and ctx.safety_state.value != "NORMAL":
        problems.append("safety state")
    if op not in OPS or OPS[op].op_class in (OpClass.SAFE_STATE_ONLY, OpClass.PLAN_ONLY):
        return [*problems, "op not agent-callable"]
    if op == "run.start":
        if device != "bench":
            problems.append("device")
        if not data["runs"]["allow"]:
            problems.append("runs.allow")
        return problems
    on_bench = device in BENCH.devices and BENCH.device_type(device) == OPS[op].device_type
    if not on_bench and (device, op) != ("actions", "action.run"):
        return [*problems, "device"]
    rule = data["devices"].get(device, {}).get(op)
    if rule is None or rule.get("allow") is not True:
        return [*problems, "no allow rule"]
    if device in ctx.disabled_devices and not _de_energizing(op, params):
        problems.append("disabled")  # switching a disabled device off stays possible
    if op.startswith("psu."):
        if params.get("channel") != "ch1":
            problems.append("channel not on bench")
        if "channels" in rule and params.get("channel") not in rule["channels"]:
            problems.append("channel not allowed")
    if op == "relay.set":
        sub = (rule.get("relays") or {}).get(params.get("relay"))
        if sub is None or sub.get("allow") is not True:
            problems.append("relay not allowed")
    if op == "action.run":
        sub = (rule.get("actions") or {}).get(params.get("name"))
        if params.get("name") != "flash_ecu" or sub is None or sub.get("allow") is not True:
            problems.append("action not allowed")
        if params.get("params", {}).get("image") != "firmware/fw.hex":
            problems.append("action param")
    if op in ("can.send", "can.periodic_start"):
        if not rule.get("ids") or not _in_ids(params["id"], rule["ids"]):
            problems.append("can id")
        if params.get("extended") and not rule.get("extended"):
            problems.append("extended")
        if params.get("fd") and not rule.get("fd"):
            problems.append("fd")
        for pr in rule.get("payload_rules", []):
            prefix = _bytes(pr["data_prefix"])
            if pr["id"] == params["id"] and _bytes(params["data"]).startswith(prefix):
                if pr.get("allow") is False:
                    problems.append("payload rule")
                break
    for name, rng in rule.get("limits", {}).items():
        value = params.get(name)
        if not _num(value):
            problems.append(f"{name} not a number")
            continue
        if "min" in rng and value < rng["min"]:
            problems.append(f"{name} below min")
        if "max" in rng and value > rng["max"]:
            problems.append(f"{name} above max")
    if op in ("can.read", "serial.read") and params.get("duration_ms", 0) > 10_000:
        problems.append("read duration")
    windows = rule.get("windows", [])
    if windows and "lab_hours" not in windows:  # at T_NOON only lab_hours is active
        problems.append("window")
    if ctx.run is not None and ctx.run.unattended and rule.get("unattended") == "deny":
        problems.append("unattended")
    return problems


@PROPS
@given(data=policy_data(), cmd=commands(), who=principals, ctx=contexts, state=states())
def test_inv3_default_deny(
    data: dict[str, Any],
    cmd: tuple[str, str | None, dict[str, Any]],
    who: str,
    ctx: EvalContext,
    state: BenchState,
) -> None:
    """T-INV3-prop: allow ⇒ an explicit rule allows device + op + entity and all checks pass."""
    op, device, params = cmd
    result = _eval(compiled(data), op, device, params, who, ctx, state)
    if result.decision.outcome is Outcome.ALLOW:
        assert _oracle_problems(data, op, device, params, who, ctx) == []
        assert not result.decision.reasons


SIM_AUTONOMOUS: dict[str, Any] = {}


def _sim_autonomous() -> tuple[dict[str, Any], CompiledPolicy]:
    if not SIM_AUTONOMOUS:
        data = sim_data()
        SIM_AUTONOMOUS["data"], SIM_AUTONOMOUS["policy"] = data, compiled(data)
    return SIM_AUTONOMOUS["data"], SIM_AUTONOMOUS["policy"]


@PROPS
@given(cmd=commands(), who=principals, ctx=contexts, state=states())
def test_inv3_default_deny_on_sim_policy(
    cmd: tuple[str, str | None, dict[str, Any]], who: str, ctx: EvalContext, state: BenchState
) -> None:
    """T-INV3-prop on the permissive reference policy, where many commands are allowed."""
    data, policy = _sim_autonomous()
    op, device, params = cmd
    result = _eval(policy, op, device, params, who, ctx, state)
    if result.decision.outcome is Outcome.ALLOW:
        assert _oracle_problems(data, op, device, params, who, ctx) == []


ONE_ALLOWED_PER_OP = [
    ("psu.set", "psu1", {"channel": "ch1", "voltage": 12.0, "current_limit": 1.0}),
    ("psu.output", "psu1", {"channel": "ch1", "enabled": True}),
    ("psu.measure", "psu1", {"channel": "ch1"}),
    ("relay.set", "relays", {"relay": "K1", "state": "closed"}),
    ("can.send", "can0", {"id": 0x200, "data": [1, 2]}),
    ("can.periodic_start", "can0", {"id": 0x200, "data": [1], "period_ms": 100}),
    ("can.periodic_stop", "can0", {"task_id": "t1"}),
    ("can.read", "can0", {"duration_ms": 500}),
    ("serial.write", "dut_console", {"data": "help"}),
    ("serial.read", "dut_console", {"duration_ms": 500}),
    ("action.run", "actions", {"name": "flash_ecu", "params": {"image": "firmware/fw.hex"}}),
    ("run.start", "bench", {"plan_hash": "sha256:" + "cd" * 32}),
]
# Ops the reference sim bench has no device for. Their non-vacuity case runs on a bench that has
# one, in the test right below (and is required here, so a new op can never go unchecked).
OTHER_BENCH_OPS = {"dmm.measure"}


def test_oracle_agrees_on_allowed_commands() -> None:
    """Non-vacuity: every agent-callable op can be allowed, and the oracle accepts each one."""
    data, policy = _sim_autonomous()
    ctx = EvalContext(approval=ResolvedApproval("apr", valid=True))
    assert {op for op, _, _ in ONE_ALLOWED_PER_OP} | OTHER_BENCH_OPS == {
        n for n, s in OPS.items() if s.op_class in (OpClass.ACTUATION, OpClass.READ)
    }
    for op, device, params in ONE_ALLOWED_PER_OP:
        result = _eval(policy, op, device, params, ctx=ctx)
        assert result.decision.outcome is Outcome.ALLOW, (op, result.decision.reasons)
        assert _oracle_problems(data, op, device, params, "agent", ctx) == []


def test_oracle_agrees_on_dmm_measure() -> None:
    """Non-vacuity for the ops of OTHER_BENCH_OPS, on the sensor-node example bench: an allow
    needs the explicit rule, a declared point and a point inside `points` (ADR-0025)."""
    root = Path(__file__).resolve().parents[2] / "examples" / "sensor-node-bench"
    bench = Bench.model_validate(yaml.safe_load((root / "bench.yaml").read_text("utf-8")))
    data = yaml.safe_load((root / "policy.yaml").read_text("utf-8"))
    data["principals"] = PRINCIPALS
    data["mode"] = "autonomous"
    seen: set[bool] = set()
    for points in (None, ["TP_3V3"]):
        if points is not None:
            data["devices"]["dmm1"]["dmm.measure"]["points"] = points
        policy = CompiledPolicy.compile(policy_from(data), bench)
        for point in ("TP_VIN", "TP_3V3", "TP_CLK"):
            params = {"point": point, "quantity": "dc_voltage"}
            for device in ("dmm1", "psu1", "snb", "dmm9"):
                evaluation = evaluate(
                    Command("dmm.measure", device, params),
                    safe_projection(policy.layout),
                    policy,
                    _principal("agent"),
                    EvalContext(),
                    FakeClock(T_NOON, mono=100.0),
                    {},
                )
                allowed = (
                    device == "dmm1"
                    and point in bench.devices["dmm1"].points  # type: ignore[union-attr]
                    and (points is None or point in points)
                )
                assert (evaluation.decision.outcome is Outcome.ALLOW) is allowed, (
                    device,
                    point,
                    points,
                )
                seen.add(allowed)
    assert seen == {True, False}


@PROPS
@given(data=policy_data(), cmd=commands(), who=principals)
def test_inv3_unknown_entities_denied(
    data: dict[str, Any], cmd: tuple[str, str | None, dict[str, Any]], who: str
) -> None:
    op, _, params = cmd
    policy = compiled(data)
    for device in ("psu9", "ecu", None):
        if op == "wait":
            continue
        assert _eval(policy, op, device, params, who).decision.outcome is Outcome.DENY
    assert _eval(policy, "psu.frobnicate", "psu1", params, who).decision.outcome is Outcome.DENY


# ---------------------------------------------------------------------------- T-INV4-prop
@PROPS
@given(
    data=policy_data(mode="autonomous"),
    voltage=st.floats(-5, 40, allow_nan=False, allow_infinity=False),
    current=st.floats(0.001, 6, allow_nan=False, allow_infinity=False),
    state=states(),
)
def test_inv4_out_of_range_denied_and_values_never_altered(
    data: dict[str, Any], voltage: float, current: float, state: BenchState
) -> None:
    params = {"channel": "ch1", "voltage": voltage, "current_limit": current}
    before = copy.deepcopy(params)
    result = _eval(compiled(data), "psu.set", "psu1", params, state=state)
    assert params == before  # the request is never modified
    limits = data["devices"].get("psu1", {}).get("psu.set", {}).get("limits", {})
    requested = {"voltage": voltage, "current_limit": current}
    out_of_range = (
        any(
            ("min" in rng and requested[n] < rng["min"])
            or ("max" in rng and requested[n] > rng["max"])
            for n, rng in limits.items()
        )
        or voltage < 0
    )
    if out_of_range:
        assert result.decision.outcome is Outcome.DENY
    for reason in result.decision.reasons:
        if reason.code is ReasonCode.LIMIT_EXCEEDED:
            # The reported value is exactly the requested one: nothing was rounded or clipped.
            assert reason.details["requested"] == requested[reason.details["param"]]


# ---------------------------------------------------------------------------- POL-7
@PROPS
@given(
    data=policy_data(mode="observe"), cmd=commands(), who=principals, ctx=contexts, state=states()
)
def test_observe_never_allows_actuation_or_run_start(
    data: dict[str, Any],
    cmd: tuple[str, str | None, dict[str, Any]],
    who: str,
    ctx: EvalContext,
    state: BenchState,
) -> None:
    op, device, params = cmd
    result = _eval(compiled(data), op, device, params, who, ctx, state)
    if _is_actuation(op):
        assert result.decision.outcome is not Outcome.ALLOW


@PROPS
@given(data=policy_data(mode="autonomous"), cmd=commands(), state=states())
def test_runtime_observe_mode_overrides_policy(
    data: dict[str, Any], cmd: tuple[str, str | None, dict[str, Any]], state: BenchState
) -> None:
    op, device, params = cmd
    result = _eval(compiled(data), op, device, params, ctx=EvalContext(mode="observe"), state=state)
    if _is_actuation(op):
        assert result.decision.outcome is not Outcome.ALLOW


# ---------------------------------------------------------------------------- POL-6
def _cond_true(cond: dict[str, Any], state: BenchState) -> bool | None:
    """Independent three-valued evaluation of one condition."""
    known, value = state.lookup(cond["state"])
    if not known:
        return None
    op = next(k for k in cond if k != "state")
    ref = cond[op]
    if op == "in":
        return (
            any(type(value) is type(r) and value == r for r in ref)
            if not _num(value)
            else (any(_num(r) and value == r for r in ref))
        )
    if op in ("eq", "ne"):
        same = (type(value) is type(ref) or (_num(value) and _num(ref))) and value == ref
        return same if op == "eq" else not same
    return {"lt": value < ref, "le": value <= ref, "gt": value > ref, "ge": value >= ref}[op]


def _forbid_satisfied(lock: dict[str, Any], state: BenchState) -> bool:
    """True if the state definitely satisfies every condition of a forbid interlock."""
    return all(_cond_true(c, state) is True for c in lock["forbid"]["all"])


# Conditions that only become true by energizing (a relay off its safe position, output on,
# periodic CAN running, a high setpoint): de-energizing commands can never make them true.
ENERGIZED_CONDITIONS = st.one_of(
    st.sampled_from(sorted(SAFE_POSITION)).map(
        lambda r: {"state": f"relays.{r}", "eq": "closed" if SAFE_POSITION[r] == "open" else "open"}
    ),
    st.just({"state": "psu1.ch1.output", "eq": True}),
    st.just({"state": "can0.periodic_tasks", "ge": 1}),
    st.integers(0, 140).map(lambda v: {"state": "psu1.ch1.voltage", "gt": v / 10}),
)

ACTIONS = st.one_of(
    st.builds(
        lambda r, s: ("relay.set", "relays", {"relay": r, "state": s}),
        st.sampled_from(["K1", "K2", "K4"]),
        st.sampled_from(["open", "closed"]),
    ),
    st.builds(lambda e: ("psu.output", "psu1", {"channel": "ch1", "enabled": e}), st.booleans()),
    st.builds(
        lambda v: ("psu.set", "psu1", {"channel": "ch1", "voltage": v, "current_limit": 1.0}),
        st.integers(0, 145).map(lambda x: x / 10),
    ),
    st.just(("can.periodic_start", "can0", {"id": 0x200, "data": "00", "period_ms": 100})),
    st.just(("can.periodic_stop", "can0", {"task_id": "t1"})),
)


@PROPS
@given(
    forbids=st.lists(
        st.lists(ENERGIZED_CONDITIONS, min_size=1, max_size=3), min_size=1, max_size=3
    ),
    sequence=st.lists(ACTIONS, min_size=1, max_size=25),
)
def test_no_allowed_sequence_reaches_a_forbidden_state(
    forbids: list[list[dict[str, Any]]], sequence: list[tuple[str, str, dict[str, Any]]]
) -> None:
    data = sim_data()
    data["interlocks"] = [{"id": f"f{i}", "forbid": {"all": c}} for i, c in enumerate(forbids)]
    policy = CompiledPolicy.compile(policy_from(data), BENCH)
    approved = EvalContext(approval=ResolvedApproval("apr", valid=True))  # approvals not in the way
    state = safe_projection(policy.layout)
    for op, device, params in sequence:
        result = _eval(policy, op, device, params, ctx=approved, state=state)
        if result.decision.outcome is Outcome.ALLOW:
            state = state.project(Command(op, device, params))
        for lock in data["interlocks"]:
            assert not _forbid_satisfied(lock, state), (lock, op, params)


@PROPS
@given(
    locks=st.lists(
        st.integers(0, 2**16).flatmap(lambda i: interlock(i)),
        min_size=1,
        max_size=3,
        unique_by=lambda d: d["id"],
    ),
    cmd=commands(),
    state=states(),
)
def test_allowed_non_de_energizing_command_never_violates_an_interlock(
    locks: list[dict[str, Any]], cmd: tuple[str, str | None, dict[str, Any]], state: BenchState
) -> None:
    """Per step, for arbitrary forbid and require interlocks (three-valued, incl. unknowns)."""
    data = sim_data()
    data["interlocks"] = locks
    policy = CompiledPolicy.compile(policy_from(data), BENCH)
    op, device, params = cmd
    result = _eval(
        policy,
        op,
        device,
        params,
        ctx=EvalContext(approval=ResolvedApproval("a", True)),
        state=state,
    )
    if result.decision.outcome is not Outcome.ALLOW:
        return
    if result.energy not in (Energy.ENERGIZING, Energy.NEUTRAL):
        return
    projected = state.project(Command(op, device, params))
    for lock in locks:
        if "forbid" in lock:
            values = [_cond_true(c, projected) for c in lock["forbid"]["all"]]
            assert False in values, lock  # definitely not all true
        else:
            when = [_cond_true(c, projected) for c in lock["require"]["when"]]
            then = [_cond_true(c, projected) for c in lock["require"]["then"]]
            assert False in when or all(v is True for v in then), lock


# ---------------------------------------------------------------------------- T-INV10-unknown
DE_ENERGIZING = st.one_of(
    st.just(("psu.output", "psu1", {"channel": "ch1", "enabled": False})),
    st.sampled_from(sorted(SAFE_POSITION)).map(
        lambda r: ("relay.set", "relays", {"relay": r, "state": SAFE_POSITION[r]})
    ),
    st.just(("can.periodic_stop", "can0", {"task_id": "t1"})),
)
SAFETY_CODES = {ReasonCode.UNKNOWN_STATE, ReasonCode.INTERLOCK, ReasonCode.STEP_EXCEEDED}


@PROPS
@given(
    cmd=DE_ENERGIZING,
    state=states(unknown_weight=1),
    locks=st.lists(
        st.integers(0, 2**16).flatmap(lambda i: interlock(i)),
        max_size=3,
        unique_by=lambda d: d["id"],
    ),
)
def test_inv10_de_energizing_never_blocked_by_unknown_or_interlocks(
    cmd: tuple[str, str, dict[str, Any]], state: BenchState, locks: list[dict[str, Any]]
) -> None:
    data = sim_data("assisted")
    data["interlocks"] = locks
    data["devices"]["relays"]["relay.set"]["relays"]["K3"] = {"allow": True}
    policy = CompiledPolicy.compile(policy_from(data), BENCH)
    op, device, params = cmd
    result = _eval(
        policy,
        op,
        device,
        params,
        ctx=EvalContext(approval=ResolvedApproval("a", True)),
        state=state,
    )
    assert not {r.code for r in result.decision.reasons} & SAFETY_CODES
    assert result.decision.outcome is Outcome.ALLOW


@PROPS
@given(voltage=st.integers(0, 145).map(lambda v: v / 10), state=states(unknown_weight=1))
def test_inv10_max_step_needs_known_state(voltage: float, state: BenchState) -> None:
    policy = CompiledPolicy.compile(policy_from(sim_data("assisted")), BENCH)
    params = {"channel": "ch1", "voltage": voltage, "current_limit": 1.0}
    result = _eval(policy, "psu.set", "psu1", params, state=state)
    out_known, out = state.lookup("psu1.ch1.output")
    v_known, current = state.lookup("psu1.ch1.voltage")
    if result.decision.outcome is Outcome.ALLOW:
        # Allowed means max_step was either not applicable (output definitely off) or checked
        # against a known setpoint.
        assert out_known
        if out is True:
            assert v_known and abs(voltage - current) <= 6.0 + 1e-9
    if not out_known or (out is True and not v_known):
        assert result.decision.outcome is Outcome.DENY
        assert ReasonCode.UNKNOWN_STATE in {r.code for r in result.decision.reasons}


def test_sequence_property_is_not_vacuous() -> None:
    """The POL-6 setup does allow energizing commands, so the property tests real sequences."""
    policy = CompiledPolicy.compile(policy_from(sim_data()), BENCH)
    approved = EvalContext(approval=ResolvedApproval("apr", valid=True))
    state = safe_projection(policy.layout)
    for op, device, params in [
        ("relay.set", "relays", {"relay": "K1", "state": "closed"}),
        ("psu.set", "psu1", {"channel": "ch1", "voltage": 12.0, "current_limit": 1.0}),
        ("psu.output", "psu1", {"channel": "ch1", "enabled": True}),
        ("can.periodic_start", "can0", {"id": 0x200, "data": "00", "period_ms": 100}),
    ]:
        result = _eval(policy, op, device, params, ctx=approved, state=state)
        assert result.decision.outcome is Outcome.ALLOW, result.decision.reasons
        state = state.project(Command(op, device, params))
    assert state.energized()


def test_layout_matches() -> None:
    assert CompiledPolicy.compile(policy_from(sim_policy_data()), BENCH).layout == BENCH_LAYOUT

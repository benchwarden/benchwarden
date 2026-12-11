"""dmm.measure in the policy engine (ADR-0025): default deny, per-device and per-point rules,
unknown points, quantities, gates and modes for a read."""

from __future__ import annotations

from datetime import UTC, datetime
from functools import cache
from pathlib import Path
from typing import Any

import pytest
import yaml
from hypothesis import given, settings
from hypothesis import strategies as st

from benchwarden.clock import FakeClock
from benchwarden.config.bench import Bench
from benchwarden.config.policy import Policy
from benchwarden.core.commands import Command, Energy
from benchwarden.core.policy import (
    CompiledPolicy,
    EvalContext,
    EvalMode,
    Evaluation,
    Principal,
    SafetyState,
    evaluate,
)
from benchwarden.core.state import safe_projection

ROOT = Path(__file__).resolve().parents[3]
SNB = ROOT / "examples" / "sensor-node-bench"
T = datetime(2026, 11, 7, 10, 0, tzinfo=UTC)
AGENT = Principal("claude-agent", "agent", "operator")
DECLARED = ["TP_VIN", "TP_5V0", "TP_3V3"]


def _data(name: str) -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load((SNB / name).read_text(encoding="utf-8"))
    return data


@cache
def _policy() -> CompiledPolicy:
    return _compile(_data("policy.yaml"))


def _compile(policy: dict[str, Any], bench: dict[str, Any] | None = None) -> CompiledPolicy:
    return CompiledPolicy.compile(
        Policy.model_validate(policy), Bench.model_validate(bench or _data("bench.yaml"))
    )


def measure(
    point: str = "TP_3V3",
    *,
    device: str | None = "dmm1",
    quantity: Any = "dc_voltage",
    policy: CompiledPolicy | None = None,
    ctx: EvalContext | None = None,
    who: Principal = AGENT,
    extra: dict[str, Any] | None = None,
) -> Evaluation:
    compiled = policy or _policy()
    params: dict[str, Any] = {"point": point, "quantity": quantity, **(extra or {})}
    return evaluate(
        Command("dmm.measure", device, params, principal=who.name),
        safe_projection(compiled.layout, T),
        compiled,
        who,
        ctx or EvalContext(),
        FakeClock(T, mono=10.0),
        {},
    )


def codes(ev: Evaluation) -> list[tuple[str, str]]:
    return [(r.code.value, r.rule_id) for r in ev.decision.reasons]


@pytest.mark.parametrize("point", ["TP_VIN", "TP_5V0", "TP_3V3"])
def test_declared_points_are_allowed_as_a_read(point: str) -> None:
    ev = measure(point)
    assert ev.decision.outcome.value == "allow"
    assert ev.energy is Energy.READ


def test_unknown_point_is_refused_with_a_clear_reason() -> None:
    ev = measure("TP_CLK")
    assert codes(ev) == [("UNKNOWN_DEVICE", "bench.devices.dmm1.points.TP_CLK")]
    assert ev.decision.reasons[0].message == "dmm1 has no test point TP_CLK"


def test_points_list_restricts_the_rule() -> None:
    data = _data("policy.yaml")
    data["devices"]["dmm1"]["dmm.measure"]["points"] = ["TP_VIN", "TP_5V0"]
    policy = _compile(data)
    assert measure("TP_5V0", policy=policy).decision.outcome.value == "allow"
    ev = measure("TP_3V3", policy=policy)
    assert codes(ev) == [("NOT_ALLOWED", "devices.dmm1.dmm.measure.points")]
    assert "TP_3V3" in ev.decision.reasons[0].message


def test_default_deny_without_a_rule() -> None:
    data = _data("policy.yaml")
    del data["devices"]["dmm1"]
    ev = measure(policy=_compile(data))
    assert codes(ev) == [("NOT_ALLOWED", "devices.dmm1")]


def test_allow_false_denies() -> None:
    data = _data("policy.yaml")
    data["devices"]["dmm1"]["dmm.measure"]["allow"] = False
    ev = measure(policy=_compile(data))
    assert codes(ev) == [("NOT_ALLOWED", "devices.dmm1.dmm.measure.allow")]


def test_rule_for_another_op_does_not_allow_measure() -> None:
    data = _data("policy.yaml")
    data["devices"]["dmm1"] = {}
    ev = measure(policy=_compile(data))
    assert codes(ev) == [("NOT_ALLOWED", "devices.dmm1.dmm.measure")]


@pytest.mark.parametrize("quantity", ["dc_current", "resistance", "", 1, None])
def test_unknown_quantity_is_invalid(quantity: Any) -> None:
    ev = measure(quantity=quantity)
    assert [c for c, _ in codes(ev)] == ["INVALID_PARAMS"]
    assert codes(ev)[0][1] == "catalogue.dmm.measure.quantity"


def test_missing_and_extra_params_are_invalid() -> None:
    compiled = _policy()
    ev = evaluate(
        Command("dmm.measure", "dmm1", {"point": "TP_3V3"}),
        safe_projection(compiled.layout, T),
        compiled,
        AGENT,
        EvalContext(),
        FakeClock(T, mono=10.0),
        {},
    )
    assert codes(ev) == [("INVALID_PARAMS", "catalogue.dmm.measure.quantity")]
    ev = measure(extra={"range": 10})
    assert codes(ev) == [("INVALID_PARAMS", "catalogue.dmm.measure.range")]


def test_wrong_device_type_and_unknown_device() -> None:
    assert codes(measure(device="psu1")) == [("UNKNOWN_OPERATION", "catalogue.dmm.measure")]
    assert codes(measure(device="snb")) == [("UNKNOWN_DEVICE", "bench.devices.snb")]
    assert codes(measure(device="dmm9")) == [("UNKNOWN_DEVICE", "bench.devices.dmm9")]


def test_psu_ops_are_not_dmm_ops() -> None:
    compiled = _policy()
    ev = evaluate(
        Command("psu.measure", "dmm1", {"channel": "ch1"}),
        safe_projection(compiled.layout, T),
        compiled,
        AGENT,
        EvalContext(),
        FakeClock(T, mono=10.0),
        {},
    )
    assert codes(ev) == [("UNKNOWN_OPERATION", "catalogue.psu.measure")]


@pytest.mark.parametrize(
    "state", [SafetyState.LATCHED, SafetyState.SAFING, SafetyState.SAFE_STATE_FAILED]
)
def test_a_read_passes_the_safety_gates(state: SafetyState) -> None:
    """Reads stay possible while latched or safing (POLICY_SPEC §7.1), like psu.measure."""
    assert measure(ctx=EvalContext(safety_state=state)).decision.outcome.value == "allow"


def test_disabled_meter_blocks_reads_unless_allowed() -> None:
    ctx = EvalContext(disabled_devices=frozenset({"dmm1"}))
    assert codes(measure(ctx=ctx)) == [("DEVICE_DISABLED", "runtime.device_disabled.dmm1")]
    bench = _data("bench.yaml")
    bench["devices"]["dmm1"]["allow_reads_when_disabled"] = True
    policy = _compile(_data("policy.yaml"), bench)
    assert measure(policy=policy, ctx=ctx).decision.outcome.value == "allow"


def test_observer_and_observe_mode_may_read() -> None:
    viewer = Principal("viewer", "human", "observer")
    data = _data("policy.yaml")
    data["principals"]["viewer"] = {"kind": "human", "role": "observer"}
    data["mode"] = "observe"
    assert measure(policy=_compile(data), who=viewer).decision.outcome.value == "allow"


def test_approval_always_on_a_read() -> None:
    data = _data("policy.yaml")
    data["devices"]["dmm1"]["dmm.measure"]["approval"] = "always"
    ev = measure(policy=_compile(data))
    assert ev.decision.outcome.value == "approval_required"


def test_check_and_preflight_modes() -> None:
    for mode in (EvalMode.CHECK, EvalMode.PREFLIGHT):
        assert measure(ctx=EvalContext(eval_mode=mode)).decision.outcome.value == "allow"
        assert codes(measure("TP_X", ctx=EvalContext(eval_mode=mode)))[0][0] == "UNKNOWN_DEVICE"


# ---------------------------------------------------------------------------- T-INV3 (dmm)
_NAMES = st.sampled_from(["TP_VIN", "TP_5V0", "TP_3V3", "TP_CLK", "TP_GND", "tp_3v3", "X"])


@settings(deadline=None, max_examples=100)
@given(point=_NAMES, allowed=st.none() | st.lists(st.sampled_from(DECLARED), unique=True))
def test_allow_implies_declared_and_allowed_point(point: str, allowed: list[str] | None) -> None:
    """Default deny for meter points (INV-3): allow ⇔ declared on the bench and in `points`."""
    data = _data("policy.yaml")
    if allowed is not None:
        data["devices"]["dmm1"]["dmm.measure"]["points"] = allowed
    outcome = measure(point, policy=_compile(data)).decision.outcome.value
    expected = point in DECLARED and (allowed is None or point in allowed)
    assert (outcome == "allow") is expected

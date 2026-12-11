"""Hypothesis strategies: random policies, commands, contexts and states for the sim bench."""

from __future__ import annotations

from typing import Any

from hypothesis import strategies as st

from benchwarden.core.commands import COMMANDS
from benchwarden.core.policy import (
    CompiledPolicy,
    EvalContext,
    ResolvedApproval,
    RunContext,
    SafetyState,
)
from benchwarden.core.state import BenchState, safe_projection
from tests.sim_project import policy_from, sim_bench, sim_policy_data

BENCH = sim_bench()
HASH = "sha256:" + "cd" * 32
RELAYS = ["K1", "K2", "K3", "K4"]
SAFE_POSITION = {"K1": "open", "K2": "open", "K3": "closed", "K4": "open"}
WINDOWS = sim_policy_data()["time_windows"]
PRINCIPALS = {
    "agent": {"kind": "agent", "role": "operator"},
    "viewer": {"kind": "human", "role": "observer"},
    "boss": {"kind": "human", "role": "admin"},
}
DEVICE_OPS = {
    "psu1": ["psu.set", "psu.output", "psu.measure"],
    "relays": ["relay.set"],
    "can0": ["can.send", "can.periodic_start", "can.periodic_stop", "can.read"],
    "dut_console": ["serial.write", "serial.read"],
    "actions": ["action.run"],
}
NATURAL_DEVICE = {op: dev for dev, ops in DEVICE_OPS.items() for op in ops} | {
    "relay.set_safe": "relays",
    "can.periodic_stop_all": "can0",
    "action.cancel_all": "actions",
    "run.start": "bench",
    "wait": None,
}
# Hypothesis favours early elements of sampled_from, so agent-callable ops come first and the
# ones that are always denied (safe-state-only, plan-only, unknown) last.
CALLABLE = [
    "psu.set", "psu.output", "relay.set", "can.send", "can.periodic_start", "can.periodic_stop",
    "psu.measure", "can.read", "serial.write", "serial.read", "action.run", "run.start",
]  # fmt: skip
OPS = [*CALLABLE, *sorted(set(COMMANDS) - set(CALLABLE)), "psu.frobnicate"]

tenths = st.integers(0, 300).map(lambda x: x / 10)  # 0.0 .. 30.0 V / A


def often(value: Any, other: st.SearchStrategy[Any], percent: int = 80) -> st.SearchStrategy[Any]:
    """`value` with the given probability, else a draw from `other`.

    The generators lean towards inputs that pass, so the "allow ⇒ ..." properties are tested on
    many allowed commands rather than holding vacuously; the deny paths stay well covered.
    """
    return st.integers(0, 99).flatmap(lambda x: st.just(value) if x < percent else other)


# ---------------------------------------------------------------------------- policies
@st.composite
def limit_range(draw: st.DrawFn, values: st.SearchStrategy[Any]) -> dict[str, Any]:
    a, b = sorted([draw(values), draw(values)])
    kind = draw(st.sampled_from(["min", "max", "both"]))
    return {"min": a} if kind == "min" else {"max": b} if kind == "max" else {"min": a, "max": b}


def sub_rules() -> st.SearchStrategy[dict[str, Any]]:
    return st.fixed_dictionaries(
        {},
        optional={
            "allow": often(True, st.just(False)),
            "approval": st.sampled_from(["never", "always"]),
            "unattended": st.sampled_from(["allow", "deny"]),
        },
    )


can_ids = st.lists(
    st.one_of(
        st.just({"from": 0, "to": 0x7FF}),
        st.integers(0, 0x7FF),
        st.tuples(st.integers(0, 0x7FF), st.integers(0, 0x7FF)).map(
            lambda t: {"from": min(t), "to": max(t)}
        ),
    ),
    max_size=3,
)


@st.composite
def rule_for(draw: st.DrawFn, op: str) -> dict[str, Any]:
    rule: dict[str, Any] = {"allow": draw(often(True, st.just(False)))}
    if draw(st.booleans()):
        rule["approval"] = draw(st.sampled_from(["never", "always"]))
    if draw(st.booleans()):
        rule["unattended"] = draw(st.sampled_from(["allow", "deny"]))
    if draw(st.integers(0, 4)) == 0:
        rule["windows"] = draw(
            st.lists(
                st.sampled_from(["lab_hours", "nights_and_weekends"]),
                min_size=1,
                max_size=2,
                unique=True,
            )
        )
    if op.startswith("psu.") and draw(st.booleans()):
        rule["channels"] = draw(st.sampled_from([["ch1"], []]))
    if op == "psu.set":
        limits = {}
        if draw(st.booleans()):
            limits["voltage"] = draw(limit_range(tenths))
        if draw(st.booleans()):
            limits["current_limit"] = draw(limit_range(tenths))
        rule["limits"] = limits
        if draw(st.booleans()):
            rule["max_step"] = {"voltage": draw(st.integers(1, 100).map(lambda x: x / 10))}
    if op == "relay.set" and draw(st.integers(0, 5)) > 0:
        rule["relays"] = draw(
            st.dictionaries(st.sampled_from(RELAYS), sub_rules(), min_size=2, max_size=4)
        )
    if op == "action.run" and draw(st.integers(0, 5)) > 0:
        rule["actions"] = draw(
            st.dictionaries(st.sampled_from(["flash_ecu", "other"]), sub_rules(), max_size=2)
        )
    if op in ("can.send", "can.periodic_start"):
        if draw(st.integers(0, 5)) > 0:
            rule["ids"] = draw(can_ids)
        rule["extended"] = draw(often(False, st.just(True), 70))
        rule["fd"] = draw(often(False, st.just(True), 70))
    if op == "can.send":
        if draw(st.booleans()):
            rule["max_dlc"] = draw(st.integers(0, 8))
        rule["payload_rules"] = draw(
            st.lists(
                st.fixed_dictionaries(
                    {
                        "id": st.integers(0, 0x7FF),
                        "data_prefix": st.lists(st.integers(0, 3), max_size=2),
                    },
                    optional={
                        "allow": st.booleans(),
                        "approval": st.sampled_from(["never", "always"]),
                    },
                ),
                max_size=2,
            )
        )
    if op == "can.periodic_start":
        rule["min_period_ms"] = draw(st.integers(1, 100))
        rule["max_tasks"] = draw(st.integers(1, 5))
    if op in ("can.read", "serial.read") and draw(st.booleans()):
        rule["limits"] = {"duration_ms": draw(limit_range(st.integers(1, 20000)))}
    if draw(st.integers(0, 3)) == 0:
        rule["rate_limit"] = {"max": draw(st.integers(1, 5)), "per": "10s"}
    return rule


STATE_KEYS: dict[str, st.SearchStrategy[Any]] = {
    "psu1.ch1.output": st.booleans(),
    "psu1.ch1.voltage": tenths,
    "can0.periodic_tasks": st.integers(0, 4),
    "bench.energized": st.booleans(),
    **{f"relays.{r}": st.sampled_from(["open", "closed"]) for r in RELAYS},
}


@st.composite
def condition(draw: st.DrawFn) -> dict[str, Any]:
    key = draw(st.sampled_from(sorted(STATE_KEYS)))
    numeric = key in ("psu1.ch1.voltage", "can0.periodic_tasks")
    ops = ["eq", "ne", "lt", "le", "gt", "ge"] if numeric else ["eq", "ne", "in"]
    op = draw(st.sampled_from(ops))
    value = draw(STATE_KEYS[key])
    if op == "in":
        return {"state": key, "in": [value]}
    return {"state": key, op: value}


@st.composite
def interlock(draw: st.DrawFn, index: int) -> dict[str, Any]:
    if draw(st.booleans()):
        return {
            "id": f"il{index}",
            "forbid": {"all": draw(st.lists(condition(), min_size=1, max_size=3))},
        }
    return {
        "id": f"il{index}",
        "require": {
            "when": draw(st.lists(condition(), min_size=1, max_size=2)),
            "then": draw(st.lists(condition(), min_size=1, max_size=2)),
        },
    }


@st.composite
def policy_data(draw: st.DrawFn, mode: str | None = None) -> dict[str, Any]:
    devices: dict[str, Any] = {}
    for dev, ops in DEVICE_OPS.items():
        if draw(st.integers(0, 7)) == 0:
            continue  # device absent from the policy
        devices[dev] = {op: draw(rule_for(op)) for op in ops if draw(st.integers(0, 6)) > 0}
    n = draw(st.integers(0, 3))
    return {
        "kind": "Policy",
        "version": 1,
        "name": "random",
        "mode": mode or draw(st.sampled_from(["autonomous", "assisted", "observe"])),
        "principals": PRINCIPALS,
        "time_windows": WINDOWS,
        "runs": {
            "allow": draw(st.booleans()),
            "unattended": draw(st.sampled_from(["allow", "deny"])),
            "approval": draw(st.sampled_from(["auto", "always"])),
            "windows": draw(st.sampled_from([[], ["nights_and_weekends"]])),
        },
        "devices": devices,
        "interlocks": [draw(interlock(i)) for i in range(n)],
    }


def compiled(data: dict[str, Any]) -> CompiledPolicy:
    return CompiledPolicy.compile(policy_from(data), BENCH)


# ---------------------------------------------------------------------------- commands
voltages = often(
    12.0,
    st.one_of(tenths, st.floats(-5, 40, allow_nan=False), st.integers(-5, 40), st.just("12")),
    30,
)


@st.composite
def params_for(draw: st.DrawFn, op: str) -> dict[str, Any]:
    channel = draw(often("ch1", st.just("ch2"), 90))
    can_id = draw(st.integers(0, 0x7FF) | st.integers(0x800, 0x900))
    data = draw(st.lists(st.integers(0, 3), max_size=8) | st.lists(st.integers(0, 3), max_size=10))
    gen: dict[str, Any] = {
        "psu.set": {
            "channel": channel,
            "voltage": draw(voltages),
            "current_limit": draw(often(1.0, st.floats(-1, 6, allow_nan=False), 40)),
        },
        "psu.output": {"channel": channel, "enabled": draw(st.booleans())},
        "psu.measure": {"channel": channel},
        "relay.set": {
            "relay": draw(st.sampled_from([*RELAYS, "K5"])),
            "state": draw(st.sampled_from(["open", "closed"])),
        },
        "relay.set_safe": {},
        "can.send": {
            "id": can_id,
            "data": data,
            "extended": draw(often(False, st.just(True))),
            "fd": draw(often(False, st.just(True))),
        },
        "can.periodic_start": {
            "id": can_id,
            "data": data[:8],
            "period_ms": draw(st.integers(1, 200)),
        },
        "can.periodic_stop": {"task_id": "t1"},
        "can.periodic_stop_all": {},
        "can.read": {"duration_ms": draw(often(500, st.integers(1, 20000), 50))},
        "serial.write": {"data": draw(st.text(max_size=8))},
        "serial.read": {"duration_ms": draw(often(500, st.integers(1, 20000), 50))},
        "action.run": {
            "name": draw(often("flash_ecu", st.sampled_from(["other", "nuke"]))),
            "params": {
                "image": draw(
                    often("firmware/fw.hex", st.sampled_from(["../fw.hex", "firmware/a.exe"]))
                )
            },
        },
        "action.cancel_all": {},
        # The reference sim bench has no meter: always a device mismatch there (INV-3).
        "dmm.measure": {"point": "TP_3V3", "quantity": "dc_voltage"},
        "run.start": {
            "plan_hash": HASH,
            "unattended": draw(st.booleans()),
            "deadline": draw(st.sampled_from(["1h", "20h"])),
        },
        "wait": {"duration": "1s"},
        "psu.frobnicate": {},
    }
    params = dict(gen[op])
    if draw(st.integers(0, 20)) == 0:
        params["junk"] = 1
    return params


@st.composite
def commands(draw: st.DrawFn) -> tuple[str, str | None, dict[str, Any]]:
    op = draw(st.sampled_from(OPS))
    natural = NATURAL_DEVICE.get(op, "psu1")
    others = ["psu1", "relays", "can0", "dut_console", "actions", "bench", "ecu", "psu9", None]
    device = draw(often(natural, st.sampled_from(others), 85))
    return op, device, draw(params_for(op))


# ---------------------------------------------------------------------------- context, state
contexts = st.builds(
    EvalContext,
    safety_state=often(SafetyState.NORMAL, st.sampled_from(list(SafetyState))),
    run=often(
        None,
        st.builds(
            RunContext,
            run_id=st.just("run_1"),
            unattended=st.booleans(),
            plan_approved=st.booleans(),
        ),
        60,
    ),
    approval=often(
        None,
        st.builds(
            ResolvedApproval, approval_id=st.just("apr_1"), valid=often(True, st.just(False))
        ),
        50,
    ),
    disabled_devices=often(frozenset(), st.just(frozenset({"psu1"})), 90),
)

principals = often("agent", st.sampled_from(["viewer", "boss", "ghost"]), 75)


@st.composite
def states(draw: st.DrawFn, unknown_weight: int = 4) -> BenchState:
    """Safe projection with random known values and random unknown keys."""
    state = safe_projection(BENCH_LAYOUT)
    known: dict[str, Any] = {}
    unknown: list[str] = []
    for key, values in STATE_KEYS.items():
        if key == "bench.energized":
            continue
        choice = draw(st.integers(0, unknown_weight * 2))
        if choice == 0:
            unknown.append(key)
        elif choice == 1:
            known[key] = draw(values)
    if draw(st.booleans()):
        known["psu1.ch1.current_limit"] = draw(tenths)
    return state.with_commanded(known, None).mark_unknown(unknown, None)


BENCH_LAYOUT = CompiledPolicy.compile(policy_from(sim_policy_data()), BENCH).layout

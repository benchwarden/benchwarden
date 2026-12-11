"""BenchState: keys, unknown values, projection and energized() (STA-1, STA-2, STA-3)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from benchwarden.config.crossval import state_key_type
from benchwarden.core.commands import Command
from benchwarden.core.state import BenchLayout, BenchState, StateEntry, safe_projection
from tests.sim_project import bench_from, sim_bench, sim_bench_data

T0 = datetime(2026, 10, 1, 18, 0, tzinfo=UTC)
T1 = datetime(2026, 10, 1, 18, 5, tzinfo=UTC)


def layout() -> BenchLayout:
    return BenchLayout.from_bench(sim_bench())


def cmd(op: str, device: str | None, **params: Any) -> Command:
    return Command(op=op, device=device, params=params)


# ---------------------------------------------------------------------------- STA-1 keys
def test_keys_per_policy_spec() -> None:
    keys = set(layout().key_types)
    assert keys == {
        "psu1.ch1.output",
        "psu1.ch1.voltage",
        "psu1.ch1.current_limit",
        "psu1.ch1.voltage_meas",
        "psu1.ch1.current_meas",
        "relays.K1",
        "relays.K2",
        "relays.K3",
        "relays.K4",
        "can0.periodic_tasks",
        "actions.running",
        "actions.energizing",
        "bench.energized",
    }


def test_key_types_agree_with_load_time_validation() -> None:
    lay = layout()
    for key, kind in lay.key_types.items():
        assert state_key_type(sim_bench(), key) == kind, key


def test_initial_state_device_keys_unknown_runtime_counters_zero() -> None:
    state = BenchState.initial(layout())
    for key in ("psu1.ch1.output", "psu1.ch1.voltage", "relays.K1", "psu1.ch1.voltage_meas"):
        assert state.entry(key).unknown, key
    for key in ("can0.periodic_tasks", "actions.running", "actions.energizing"):
        assert state.entry(key) == StateEntry(commanded=0, unknown=False), key


def test_entry_has_commanded_measured_unknown_and_timestamp() -> None:
    state = BenchState.initial(layout()).with_commanded({"psu1.ch1.voltage": 12.0}, T0)
    entry = state.entry("psu1.ch1.voltage")
    assert entry == StateEntry(commanded=12.0, measured=None, unknown=False, updated_at=T0)
    assert entry.value == 12.0
    state = state.with_measured({"psu1.ch1.voltage": 11.98}, T1)
    entry = state.entry("psu1.ch1.voltage")
    assert (entry.commanded, entry.measured, entry.value, entry.updated_at) == (
        12.0,
        11.98,
        11.98,
        T1,
    )
    # A new command supersedes an older read-back.
    entry = state.with_commanded({"psu1.ch1.voltage": 5.0}, T1).entry("psu1.ch1.voltage")
    assert (entry.value, entry.measured) == (5.0, None)


def test_mark_unknown_keeps_last_value_for_display() -> None:
    state = BenchState.initial(layout()).with_commanded({"relays.K1": "closed"}, T0)
    state = state.mark_unknown(["relays.K1"], T1)
    entry = state.entry("relays.K1")
    assert entry.unknown and entry.value == "closed" and entry.updated_at == T1
    assert state.lookup("relays.K1") == (False, None)


def test_lookup_known_value() -> None:
    state = BenchState.initial(layout()).with_commanded({"relays.K1": "closed"}, T0)
    assert state.lookup("relays.K1") == (True, "closed")


def test_unknown_key_rejected() -> None:
    state = BenchState.initial(layout())
    with pytest.raises(KeyError):
        state.entry("psu9.ch1.output")
    with pytest.raises(KeyError):
        state.with_commanded({"psu9.ch1.output": True}, T0)
    with pytest.raises(KeyError):
        state.with_measured({"psu9.ch1.output": True}, T0)
    with pytest.raises(KeyError):
        state.mark_unknown(["nope"], T0)
    with pytest.raises(KeyError):
        state.with_commanded({"bench.energized": True}, T0)


def test_snapshot_form() -> None:
    state = BenchState.initial(layout()).with_commanded({"relays.K1": "open"}, T0)
    snap = state.snapshot()
    assert snap["relays.K1"] == {"value": "open", "unknown": False, "updated_at": T0.isoformat()}
    assert snap["relays.K2"] == {"value": None, "unknown": True, "updated_at": None}
    assert snap["bench.energized"] == {"value": None, "unknown": True, "updated_at": None}


# ---------------------------------------------------------------------------- STA-2 projection
def test_project_returns_new_state_without_mutation() -> None:
    before = safe_projection(layout())
    after = before.project(cmd("relay.set", "relays", relay="K1", state="closed"), T1)
    assert before.entry("relays.K1").value == "open"
    assert after.entry("relays.K1") == StateEntry(commanded="closed", unknown=False, updated_at=T1)
    assert after is not before


PROJECTIONS: list[tuple[Command, dict[str, Any]]] = [
    (
        cmd("psu.set", "psu1", channel="ch1", voltage=12, current_limit=2.0),
        {"psu1.ch1.voltage": 12.0, "psu1.ch1.current_limit": 2.0},
    ),
    (cmd("psu.output", "psu1", channel="ch1", enabled=True), {"psu1.ch1.output": True}),
    (cmd("relay.set", "relays", relay="K3", state="open"), {"relays.K3": "open"}),
    (
        cmd("can.periodic_start", "can0", id=0x200, data="00", period_ms=100),
        {"can0.periodic_tasks": 1},
    ),
    (cmd("can.periodic_stop", "can0", task_id="t1"), {"can0.periodic_tasks": 0}),
    (cmd("action.run", "actions", name="flash_ecu"), {"actions.running": 1}),
    (cmd("psu.measure", "psu1", channel="ch1"), {}),
    (cmd("can.read", "can0"), {}),
    (cmd("run.start", "bench", plan_hash="sha256:" + "0" * 64), {}),
]


@pytest.mark.parametrize(("command", "changes"), PROJECTIONS)
def test_project(command: Command, changes: dict[str, Any]) -> None:
    before = safe_projection(layout())
    after = before.project(command)
    for key in layout().key_types:
        if key == "bench.energized":
            continue
        expected = changes.get(key, before.entry(key).value)
        assert after.entry(key).value == expected, key
        if key in changes:
            assert not after.entry(key).unknown


def test_project_counts() -> None:
    lay = layout()
    state = safe_projection(lay)
    start = cmd("can.periodic_start", "can0", id=0x200, data="00", period_ms=100)
    state = state.project(start).project(start)
    assert state.entry("can0.periodic_tasks").value == 2
    state = state.project(cmd("can.periodic_stop_all", "can0"))
    assert state.entry("can0.periodic_tasks").value == 0
    # Stopping with no task running never goes negative.
    assert state.project(cmd("can.periodic_stop", "can0", task_id="x")).lookup(
        "can0.periodic_tasks"
    ) == (True, 0)


def test_project_unknown_counter_stays_unknown() -> None:
    state = BenchState.initial(layout()).mark_unknown(["can0.periodic_tasks"], T0)
    for c in (
        cmd("can.periodic_start", "can0", id=0x200, data="00", period_ms=100),
        cmd("can.periodic_stop", "can0", task_id="t"),
    ):
        assert state.project(c).entry("can0.periodic_tasks").unknown


def test_project_relay_set_safe_one_and_all() -> None:
    state = BenchState.initial(layout())
    one = state.project(cmd("relay.set_safe", "relays", relay="K3"))
    assert one.lookup("relays.K3") == (True, "closed")
    assert one.entry("relays.K1").unknown
    every = state.project(cmd("relay.set_safe", "relays"))
    assert [every.entry(f"relays.K{i}").value for i in range(1, 5)] == [
        "open",
        "open",
        "closed",
        "open",
    ]


def _bench_with_energizing_action() -> BenchLayout:
    data = sim_bench_data()
    data["actions"]["heat"] = {
        "argv": ["{python}", "-m", "heater"],
        "allowed_executables": ["{python}"],
        "energizes": True,
    }
    return BenchLayout.from_bench(bench_from(data))


def test_project_actions() -> None:
    lay = _bench_with_energizing_action()
    state = safe_projection(lay)
    state = state.project(cmd("action.run", "actions", name="heat"))
    assert state.lookup("actions.running") == (True, 1)
    assert state.lookup("actions.energizing") == (True, 1)
    state = state.project(cmd("action.run", "actions", name="flash_ecu"))
    assert state.lookup("actions.running") == (True, 2)
    assert state.lookup("actions.energizing") == (True, 1)
    state = state.project(cmd("action.cancel_all", "actions"))
    assert state.lookup("actions.running") == (True, 0)
    assert state.lookup("actions.energizing") == (True, 0)


def test_project_unknown_action_counts_as_energizing() -> None:
    state = safe_projection(layout()).project(cmd("action.run", "actions", name="mystery"))
    assert state.lookup("actions.energizing") == (True, 1)


@pytest.mark.parametrize(
    "command",
    [
        cmd("psu.set", "psu9", channel="ch1", voltage=1, current_limit=1),
        cmd("psu.output", "psu1", channel="ch9", enabled=True),
        cmd("relay.set", "relays", relay="K9", state="open"),
        cmd("relay.set", "psu1", relay="K1", state="open"),
        cmd("relay.set_safe", "can0"),
        cmd("relay.set_safe", "relays", relay="K9"),
        cmd("can.periodic_start", "relays", id=1, data="00", period_ms=10),
    ],
)
def test_project_rejects_entities_not_on_bench(command: Command) -> None:
    with pytest.raises(ValueError, match="not on this bench"):
        BenchState.initial(layout()).project(command)


def test_project_rejects_invalid_params() -> None:
    with pytest.raises(ValueError, match="voltage"):
        BenchState.initial(layout()).project(cmd("psu.set", "psu1", channel="ch1", voltage=1))


# ---------------------------------------------------------------------------- safe projection
def test_safe_projection_follows_bench_safe_state_steps() -> None:
    state = safe_projection(layout(), T0)
    assert state.lookup("psu1.ch1.output") == (True, False)
    assert [state.lookup(f"relays.K{i}")[1] for i in range(1, 5)] == [
        "open",
        "open",
        "closed",
        "open",
    ]
    assert state.lookup("can0.periodic_tasks") == (True, 0)
    assert state.lookup("actions.running") == (True, 0)
    # Setpoints and measurements are not touched by safe-state, so they stay unknown.
    for key in ("psu1.ch1.voltage", "psu1.ch1.current_limit", "psu1.ch1.voltage_meas"):
        assert state.entry(key).unknown, key
    assert state.entry("psu1.ch1.output").updated_at == T0
    assert state.energized() is False


def test_safe_projection_leaves_uncovered_keys_unknown() -> None:
    data = sim_bench_data()
    data["safe_state"]["steps"] = [{"op": "relay.set_safe", "device": "relays"}]
    state = safe_projection(BenchLayout.from_bench(bench_from(data)))
    assert state.entry("psu1.ch1.output").unknown
    assert state.energized() is True  # unknown counts as energized


# ---------------------------------------------------------------------------- STA-3 energized
@pytest.mark.parametrize(
    ("command", "energized"),
    [
        (cmd("psu.output", "psu1", channel="ch1", enabled=True), True),
        (cmd("relay.set", "relays", relay="K1", state="closed"), True),
        (cmd("relay.set", "relays", relay="K3", state="open"), True),  # K3 is safe closed
        (cmd("can.periodic_start", "can0", id=0x200, data="00", period_ms=100), True),
        (cmd("action.run", "actions", name="flash_ecu"), False),  # energizes: false
        (cmd("psu.set", "psu1", channel="ch1", voltage=12, current_limit=1), False),
    ],
)
def test_energized_per_prd_glossary(command: Command, energized: bool) -> None:
    state = safe_projection(layout()).project(command)
    assert state.energized() is energized
    assert state.lookup("bench.energized") == (True, energized)


def test_energized_by_running_energizing_action() -> None:
    state = safe_projection(_bench_with_energizing_action())
    assert state.project(cmd("action.run", "actions", name="heat")).energized() is True


def test_energized_unknown_is_conservative() -> None:
    state = safe_projection(layout()).mark_unknown(["relays.K2"], T0)
    assert state.energized_state() is None
    assert state.energized() is True
    assert state.lookup("bench.energized") == (False, None)
    # A definite energized value wins over unknowns.
    on = state.project(cmd("psu.output", "psu1", channel="ch1", enabled=True))
    assert on.energized_state() is True


def test_unknown_counter_makes_energized_unknown() -> None:
    state = safe_projection(layout()).mark_unknown(["can0.periodic_tasks"], T0)
    assert state.energized_state() is None


def test_initial_state_is_energized_until_known() -> None:
    assert BenchState.initial(layout()).energized() is True


def test_layout_facts() -> None:
    lay = layout()
    assert lay.relay_safe_position("relays", "K3") == "closed"
    assert lay.relay_safe_position("relays", "K9") is None
    assert lay.relay_safe_position("psu1", "K1") is None
    assert lay.action_energizes("flash_ecu") is False
    assert lay.action_energizes("nope") is None
    assert lay.device_type("psu1") == "psu"
    assert lay.device_type("ecu") is None  # world device
    assert lay.device_type("actions") == "actions"
    assert lay.device_type("bench") == "bench"
    assert lay.device_type("nope") is None
    assert lay.psu_channels["psu1"] == ("ch1",)
    assert lay.reads_when_disabled("psu1") is False

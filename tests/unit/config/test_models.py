"""Document models (CFG-1): examples load; unknown fields, kind/version and types are checked."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import BaseModel, ValidationError

from benchwarden.config.bench import Bench, SafePsuOutput, SimEcuDevice, SimPsuDevice
from benchwarden.config.plan import CanSendStep, Placeholder, Plan, PsuSetStep
from benchwarden.config.policy import CanSendRule, Policy, PsuSetRule
from benchwarden.config.profile import DeviceProfile
from benchwarden.config.types import Duration, HexBytes

ROOT = Path(__file__).resolve().parents[3]
EX = ROOT / "examples"


def _yaml(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _errors(model: type[BaseModel], data: dict[str, Any]) -> list[dict[str, Any]]:
    with pytest.raises(ValidationError) as exc:
        model.model_validate(data)
    return [dict(e) for e in exc.value.errors()]


def _first_msg(model: type[BaseModel], data: dict[str, Any]) -> str:
    return str(_errors(model, data)[0]["msg"])


SIM_BENCH = _yaml(EX / "sim-bench" / "bench.yaml")
SIM_POLICY = _yaml(EX / "sim-bench" / "policy.yaml")
REGRESSION = _yaml(EX / "sim-bench" / "plans" / "startup-regression.yaml")


# ---------------------------------------------------------------- examples
@pytest.mark.parametrize(
    ("model", "path"),
    [
        (Bench, "sim-bench/bench.yaml"),
        (Policy, "sim-bench/policy.yaml"),
        (Plan, "sim-bench/plans/startup-regression.yaml"),
        (Plan, "sim-bench/plans/quick-smoke.yaml"),
        (Bench, "real-bench-template/bench.yaml"),
        (Bench, "sensor-node-bench/bench.yaml"),
        (Policy, "sensor-node-bench/policy.yaml"),
        (Plan, "sensor-node-bench/plans/sn-b-validation.yaml"),
        (Policy, "real-bench-template/policy.yaml"),
        (DeviceProfile, "profiles/sim_psu_30v5a.yaml"),
        (DeviceProfile, "profiles/generic_scpi_psu.yaml"),
    ],
)
def test_examples_validate(model: type[BaseModel], path: str) -> None:
    model.model_validate(_yaml(EX / path))


def test_sim_bench_details() -> None:
    bench = Bench.model_validate(SIM_BENCH)
    psu = bench.devices["psu1"]
    assert isinstance(psu, SimPsuDevice)
    assert psu.native_protection.reverify_interval == Duration(600_000)
    ecu = bench.devices["ecu"]
    assert isinstance(ecu, SimEcuDevice)
    assert ecu.sim.heartbeat_id == 0x100
    assert ecu.sim.faults.brownout_fail_every == 3
    assert bench.device_type("ecu") is None
    assert isinstance(bench.safe_state.steps[2], SafePsuOutput)
    assert bench.actions["flash_ecu"].argv[0] == "{python}"


def test_sim_policy_details() -> None:
    policy = Policy.model_validate(SIM_POLICY)
    rule = policy.devices["psu1"].rule("psu.set")
    assert isinstance(rule, PsuSetRule)
    assert rule.limits["voltage"].max == 14.5
    assert rule.max_step == {"voltage": 6.0}
    can = policy.devices["can0"].rule("can.send")
    assert isinstance(can, CanSendRule)
    assert can.payload_rules[0].data_prefix == HexBytes(b"\x02\x10\x02")
    assert can.effective_max_dlc == 8
    assert policy.interlocks[0].conditions()[0].comparison == ("eq", "closed")


def test_plan_details() -> None:
    plan = Plan.model_validate(REGRESSION)
    assert plan.case_instance_count == 9
    step = plan.cases[0].steps[0]
    assert isinstance(step, PsuSetStep)
    assert isinstance(step.psu_set.voltage, Placeholder)
    assert step.psu_set.voltage.var == "voltage"
    assert step.args is step.psu_set
    assert plan.cases[0].steps[2].args.model_dump()["device"] == "can0"  # bus → device


# ---------------------------------------------------------------- kind / version / extra
@pytest.mark.parametrize("model", [Bench, Policy, Plan])
def test_wrong_kind_rejected(model: type[BaseModel]) -> None:
    data = {"kind": "Something", "version": 1}
    assert any(e["loc"] == ("kind",) for e in _errors(model, data))


@pytest.mark.parametrize(
    ("model", "data"), [(Bench, SIM_BENCH), (Policy, SIM_POLICY), (Plan, REGRESSION)]
)
def test_wrong_version_rejected(model: type[BaseModel], data: dict[str, Any]) -> None:
    bad = {**data, "version": 2}
    assert _errors(model, bad)[0]["loc"] == ("version",)
    assert _errors(model, {**data, "version": "1"})[0]["loc"] == ("version",)


def test_unknown_fields_rejected_everywhere() -> None:
    bad = copy.deepcopy(SIM_POLICY)
    bad["devices"]["psu1"]["psu.set"]["limts"] = {}
    errs = _errors(Policy, bad)
    assert errs[0]["type"] == "extra_forbidden"
    assert errs[0]["loc"][-1] == "limts"

    bad_bench = copy.deepcopy(SIM_BENCH)
    bad_bench["devices"]["relays"]["relays"]["K1"]["colour"] = "red"
    assert _errors(Bench, bad_bench)[0]["type"] == "extra_forbidden"


def test_unknown_policy_op_rejected() -> None:
    bad = copy.deepcopy(SIM_POLICY)
    bad["devices"]["psu1"]["psu.sett"] = {"allow": True}
    assert _errors(Policy, bad)[0]["loc"][-1] == "psu.sett"


# ---------------------------------------------------------------- strictness (ADR-0013)
def test_no_string_to_number_coercion() -> None:
    bad = copy.deepcopy(SIM_POLICY)
    bad["devices"]["psu1"]["psu.set"]["limits"]["voltage"]["max"] = "14.5"
    assert "number" in _first_msg(Policy, bad)


def test_no_bool_to_int_coercion() -> None:
    bad = copy.deepcopy(REGRESSION)
    bad["cases"][0]["repeat"] = True
    assert _errors(Plan, bad)[0]["loc"][-1] == "repeat"


def test_models_are_frozen() -> None:
    policy = Policy.model_validate(SIM_POLICY)
    with pytest.raises(ValidationError):
        policy.mode = "autonomous"  # type: ignore[misc]


# ---------------------------------------------------------------- bench
def test_unknown_driver_rejected() -> None:
    bad = copy.deepcopy(SIM_BENCH)
    bad["devices"]["psu1"]["driver"] = "acme.psu"
    assert "driver" in _first_msg(Bench, bad)


def test_relay_without_safe_position_rejected() -> None:
    """POLICY_SPEC §9 rule 3 is enforced by the model: `safe` is required."""
    bad = copy.deepcopy(SIM_BENCH)
    del bad["devices"]["relays"]["relays"]["K2"]["safe"]
    err = _errors(Bench, bad)[0]
    assert err["type"] == "missing"
    assert err["loc"][-1] == "safe"


def test_duplicate_relay_index_rejected() -> None:
    bad = copy.deepcopy(SIM_BENCH)
    bad["devices"]["relays"]["relays"]["K2"]["index"] = 0
    assert "index" in _first_msg(Bench, bad)


@pytest.mark.parametrize(
    "step",
    [
        {"op": "psu.output", "device": "psu1", "channel": "ch1", "params": {"enabled": True}},
        {"op": "relay.set", "device": "relays", "params": {"relay": "K1", "state": "closed"}},
        {"op": "psu.set", "device": "psu1", "channel": "ch1"},
        {"op": "can.periodic_start", "device": "can0"},
    ],
)
def test_safe_state_only_de_energizing_ops(step: dict[str, Any]) -> None:
    """T-INV8-config: a non-de-energizing op in safe_state is a load error."""
    bad = copy.deepcopy(SIM_BENCH)
    bad["safe_state"]["steps"].append(step)
    with pytest.raises(ValidationError):
        Bench.model_validate(bad)


def test_action_param_types() -> None:
    bad = copy.deepcopy(SIM_BENCH)
    bad["actions"]["flash_ecu"]["params"]["image"]["type"] = "path"
    assert "type" in _first_msg(Bench, bad)
    bad["actions"]["flash_ecu"]["params"]["image"] = {"type": "file", "allowed_dirs": ["../etc"]}
    assert "relative path" in _first_msg(Bench, bad)


def test_modbus_needs_endpoint() -> None:
    data = _yaml(EX / "real-bench-template" / "bench.yaml")
    del data["devices"]["relays"]["connection"]["port"]
    assert "port" in _first_msg(Bench, data)


# ---------------------------------------------------------------- policy
def test_policy_defaults_are_conservative() -> None:
    minimal = {
        "kind": "Policy",
        "version": 1,
        "name": "p",
        "mode": "assisted",
        "principals": {"a": {"kind": "agent", "role": "operator"}},
    }
    policy = Policy.model_validate(minimal)
    assert policy.runs.allow is False
    assert policy.runs.approval == "always"
    assert policy.runs.unattended == "deny"
    assert policy.session.lease_ttl == Duration(120_000)
    assert policy.session.latch_on == ["lease_expired_energized", "run_deadline", "manual_agent"]
    assert policy.devices == {}
    assert policy.limits.max_tool_output_bytes == 32768


@pytest.mark.parametrize("missing", ["mode", "principals", "name"])
def test_policy_required_fields(missing: str) -> None:
    bad = {k: v for k, v in SIM_POLICY.items() if k != missing}
    assert _errors(Policy, bad)[0]["loc"] == (missing,)


def test_rule_fields_only_on_their_ops() -> None:
    bad = copy.deepcopy(SIM_POLICY)
    bad["devices"]["can0"]["can.send"]["channels"] = ["ch1"]
    assert _errors(Policy, bad)[0]["type"] == "extra_forbidden"
    bad = copy.deepcopy(SIM_POLICY)
    bad["devices"]["psu1"]["psu.output"]["max_step"] = {"voltage": 1.0}
    assert _errors(Policy, bad)[0]["type"] == "extra_forbidden"


def test_limits_must_name_numeric_params() -> None:
    bad = copy.deepcopy(SIM_POLICY)
    bad["devices"]["psu1"]["psu.set"]["limits"]["volts"] = {"max": 1.0}
    assert "volts" in _first_msg(Policy, bad)


def test_limit_min_above_max_rejected() -> None:
    bad = copy.deepcopy(SIM_POLICY)
    bad["devices"]["psu1"]["psu.set"]["limits"]["voltage"] = {"min": 15.0, "max": 14.5}
    assert "min" in _first_msg(Policy, bad)


def test_max_step_must_be_positive() -> None:
    bad = copy.deepcopy(SIM_POLICY)
    bad["devices"]["psu1"]["psu.set"]["max_step"] = {"voltage": 0}
    assert _errors(Policy, bad)[0]["loc"][-1] == "voltage"


def test_interlock_needs_exactly_one_kind_and_comparison() -> None:
    bad = copy.deepcopy(SIM_POLICY)
    bad["interlocks"][0]["require"] = SIM_POLICY["interlocks"][1]["require"]
    assert "exactly one" in _first_msg(Policy, bad)
    bad = copy.deepcopy(SIM_POLICY)
    bad["interlocks"][0]["forbid"]["all"][0]["ne"] = "open"
    assert "exactly one comparison" in _first_msg(Policy, bad)


def test_duplicate_interlock_ids_rejected() -> None:
    bad = copy.deepcopy(SIM_POLICY)
    bad["interlocks"][1]["id"] = bad["interlocks"][0]["id"]
    assert "unique" in _first_msg(Policy, bad)


@pytest.mark.parametrize(
    ("entry", "fragment"),
    [
        ({"days": ["mon"], "from": "24:00", "to": "06:00"}, "24:00"),
        ({"days": ["mon"], "from": "08:00", "to": "08:00"}, "differ"),
        ({"days": ["mon"], "from": "8:00", "to": "09:00"}, "time of day"),
        ({"days": ["funday"], "from": "08:00", "to": "09:00"}, "mon"),
        ({"days": ["mon"], "from": 1080, "to": "09:00"}, "string"),
    ],
)
def test_window_entries(entry: dict[str, Any], fragment: str) -> None:
    bad = copy.deepcopy(SIM_POLICY)
    bad["time_windows"]["windows"]["lab_hours"] = [entry]
    assert fragment in _first_msg(Policy, bad)


def test_windows_need_timezone() -> None:
    bad = copy.deepcopy(SIM_POLICY)
    del bad["time_windows"]["timezone"]
    assert "timezone" in _first_msg(Policy, bad)


def test_unknown_timezone_rejected() -> None:
    bad = copy.deepcopy(SIM_POLICY)
    bad["time_windows"]["timezone"] = "Europe/Atlantis"
    assert "time zone" in _first_msg(Policy, bad)


# ---------------------------------------------------------------- profile
def test_profile_template_fields_restricted() -> None:
    data = _yaml(EX / "profiles" / "generic_scpi_psu.yaml")
    data["scpi"]["set_voltage"] = "VOLT {voltage}"
    assert "{voltage}" in _first_msg(DeviceProfile, data)


def test_profile_needs_ovp_templates_when_ovp() -> None:
    data = _yaml(EX / "profiles" / "generic_scpi_psu.yaml")
    data["scpi"]["set_ovp"] = None
    assert "set_ovp" in _first_msg(DeviceProfile, data)


@pytest.mark.parametrize("name", ["enable_ovp", "get_ovp_enabled"])
def test_profile_with_ovp_must_cover_the_switch(name: str) -> None:
    """ADR-0039: a level without its on/off switch is refused at load time."""
    data = _yaml(EX / "profiles" / "generic_scpi_psu.yaml")
    del data["scpi"][name]
    msg = _first_msg(DeviceProfile, data)
    assert name in msg and "ovp_always_on" in msg


def test_profile_with_ocp_must_cover_the_switch() -> None:
    data = _yaml(EX / "profiles" / "generic_scpi_psu.yaml")
    data["scpi"] |= {"set_ocp": "CURR:PROT {value:.4f}", "get_ocp": "CURR:PROT?"}
    data["native_protection"]["ocp"] = True
    msg = _first_msg(DeviceProfile, data)
    assert "enable_ocp" in msg and "ocp_always_on" in msg
    data["native_protection"]["ocp_always_on"] = True
    assert DeviceProfile.model_validate(data).native_protection.ocp_always_on


def test_profile_always_on_and_a_switch_contradict() -> None:
    data = _yaml(EX / "profiles" / "generic_scpi_psu.yaml")
    data["native_protection"]["ovp_always_on"] = True
    assert "not both" in _first_msg(DeviceProfile, data)
    data["scpi"] |= {"enable_ovp": None, "get_ovp_enabled": None}
    assert DeviceProfile.model_validate(data).native_protection.ovp_always_on


def test_profile_enable_templates_take_no_value() -> None:
    data = _yaml(EX / "profiles" / "generic_scpi_psu.yaml")
    data["scpi"]["enable_ovp"] = "VOLT:PROT:STAT {value}"
    assert "must not contain {value}" in _first_msg(DeviceProfile, data)


def test_profile_set_templates_need_value() -> None:
    data = _yaml(EX / "profiles" / "generic_scpi_psu.yaml")
    data["scpi"]["set_current"] = "CURR MAX"
    assert "{value}" in _first_msg(DeviceProfile, data)


# ---------------------------------------------------------------- plan steps
def _plan_with_step(step: dict[str, Any]) -> dict[str, Any]:
    plan = copy.deepcopy(REGRESSION)
    plan["cases"][0]["steps"] = [step]
    return plan


@pytest.mark.parametrize(
    "step",
    [
        {
            "psu.set": {"device": "psu1", "channel": "ch1", "voltage": 1, "current_limit": 1},
            "wait": {"duration": "1s"},
        },
        {"id": "nothing"},
        {"psu.sett": {"device": "psu1"}},
        {"relay.set_safe": {"device": "relays"}},
    ],
)
def test_step_needs_exactly_one_known_op(step: dict[str, Any]) -> None:
    assert "exactly one operation key" in _first_msg(Plan, _plan_with_step(step))


def test_bus_alias_and_canonical_dump() -> None:
    step = {"can.send": {"bus": "can0", "id": "0x200", "data": "01 02"}}
    plan = Plan.model_validate(_plan_with_step(step))
    parsed = plan.cases[0].steps[0]
    assert isinstance(parsed, CanSendStep)
    dumped = plan.model_dump(mode="json")["cases"][0]["steps"][0]
    assert dumped["can.send"]["device"] == "can0"
    assert dumped["can.send"]["data"] == "01 02"
    assert dumped["can.send"]["id"] == 0x200


def test_bus_and_device_together_rejected() -> None:
    step = {"can.send": {"bus": "can0", "device": "can0", "id": 1, "data": ""}}
    assert _errors(Plan, _plan_with_step(step))[0]["type"] == "extra_forbidden"


@pytest.mark.parametrize("value", ["{1volt}", "{volt", "{a b}"])
def test_bad_placeholders_rejected(value: str) -> None:
    step = {"psu.set": {"device": "psu1", "channel": "ch1", "voltage": value, "current_limit": 1}}
    with pytest.raises(ValidationError):
        Plan.model_validate(_plan_with_step(step))


def test_placeholder_error_mentions_alternative() -> None:
    step = {"psu.set": {"device": "psu1", "channel": "ch1", "voltage": "12", "current_limit": 1}}
    msg = _first_msg(Plan, _plan_with_step(step))
    assert "number" in msg
    assert "placeholder" in msg


def test_assert_needs_one_comparison() -> None:
    step = {"assert": {"var": "x.current", "lt": 1, "gt": 0}}
    assert "exactly one comparison" in _first_msg(Plan, _plan_with_step(step))


def test_duplicate_case_ids_rejected() -> None:
    plan = copy.deepcopy(REGRESSION)
    plan["cases"].append(copy.deepcopy(plan["cases"][0]))
    assert "unique" in _first_msg(Plan, plan)

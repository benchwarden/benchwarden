"""Operation registry, param schemas, energizing classification and request hashing."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from benchwarden.config.ops import OPS
from benchwarden.core.commands import (
    COMMANDS,
    Command,
    Energy,
    Origin,
    classify,
    normalize_params,
    parse_params,
)


class Facts:
    """EnergyFacts for a bench with relays.K1 (safe open), relays.K9 (safe closed) and actions."""

    def relay_safe_position(self, device: str, relay: str) -> str | None:
        return {("relays", "K1"): "open", ("relays", "K9"): "closed"}.get((device, relay))

    def action_energizes(self, name: str) -> bool | None:
        return {"flash": False, "heater": True}.get(name)


FACTS = Facts()


# ---------------------------------------------------------------------------- registry
def test_registry_covers_catalogue_except_observation_steps() -> None:
    observation = {"can.expect", "can.expect_absent", "serial.expect", "assert"}
    assert set(COMMANDS) == set(OPS) - observation
    for name, spec in COMMANDS.items():
        assert spec.name == name
        assert spec.device_type == OPS[name].device_type
        assert spec.op_class == OPS[name].op_class


def test_numeric_limit_params_exist_in_param_models() -> None:
    for name, spec in COMMANDS.items():
        for param in OPS[name].numeric_params:
            assert param in spec.params_model.model_fields, (name, param)


# ---------------------------------------------------------------------------- params
VALID: list[tuple[str, dict[str, Any]]] = [
    ("psu.set", {"channel": "ch1", "voltage": 12, "current_limit": 2.0}),
    ("psu.output", {"channel": "ch1", "enabled": True}),
    ("psu.measure", {"channel": "ch1"}),
    ("relay.set", {"relay": "K1", "state": "closed"}),
    ("relay.set_safe", {}),
    ("relay.set_safe", {"relay": "K1"}),
    ("can.send", {"id": 0x7E0, "data": "02 10 01"}),
    ("can.send", {"id": "0x7E0", "data": [2, 16, 1], "fd": True, "brs": True}),
    ("can.periodic_start", {"id": 0x200, "data": "00", "period_ms": 100, "duration": "5s"}),
    ("can.periodic_stop", {"task_id": "tsk_1"}),
    ("can.periodic_stop_all", {}),
    ("can.read", {}),
    ("can.read", {"duration_ms": 500, "max_frames": 10, "ids": [0x100, {"from": 1, "to": 2}]}),
    ("serial.write", {"data": "help"}),
    ("serial.read", {"duration_ms": 100, "max_bytes": 64, "pattern": "ok"}),
    ("action.run", {"name": "flash", "params": {"image": "fw.hex", "n": 2, "f": True}}),
    ("action.cancel_all", {}),
    ("run.start", {"plan_hash": "sha256:" + "a" * 64, "unattended": True, "deadline": "2h"}),
    ("wait", {"duration": "200ms"}),
]


@pytest.mark.parametrize(("op", "params"), VALID)
def test_valid_params_parse(op: str, params: dict[str, Any]) -> None:
    parse_params(op, params)


INVALID: list[tuple[str, dict[str, Any], str]] = [
    ("psu.set", {"channel": "ch1", "voltage": True, "current_limit": 1.0}, "float_type"),
    ("psu.set", {"channel": "ch1", "voltage": "12", "current_limit": 1.0}, "float_type"),
    ("psu.set", {"channel": "ch1", "voltage": float("nan"), "current_limit": 1.0}, "finite_number"),
    ("psu.set", {"channel": "ch1", "voltage": -1.0, "current_limit": 1.0}, "greater_than_equal"),
    ("psu.set", {"channel": "ch1", "voltage": 1.0, "current_limit": 0.0}, "greater_than"),
    ("psu.set", {"channel": "ch1", "voltage": 1.0}, "missing"),
    ("psu.set", {"channel": "ch1", "voltage": 1, "current_limit": 1, "x": 1}, "extra_forbidden"),
    ("psu.output", {"channel": "ch1", "enabled": 1}, "bool_type"),
    ("relay.set", {"relay": "K1", "state": "on"}, "literal_error"),
    ("can.send", {"id": 0x7E0, "data": "zz"}, "bw_can_data"),
    ("can.send", {"id": -1, "data": "00"}, "bw_can_id"),
    ("can.periodic_start", {"id": 1, "data": "00", "period_ms": 0}, "greater_than"),
    ("can.read", {"duration_ms": 1.5}, "int_type"),
    ("serial.read", {"pattern": "("}, "bw_regex"),
    ("run.start", {"plan_hash": "abc"}, "string_pattern_mismatch"),
    ("wait", {"duration": 5}, "bw_duration"),
]


@pytest.mark.parametrize(("op", "params", "error_type"), INVALID)
def test_invalid_params_rejected(op: str, params: dict[str, Any], error_type: str) -> None:
    with pytest.raises(ValidationError) as info:
        parse_params(op, params)
    assert error_type in {e["type"] for e in info.value.errors()}


def test_parse_unknown_op_raises_key_error() -> None:
    with pytest.raises(KeyError):
        parse_params("psu.frobnicate", {})


def test_normalize_params_is_canonical_json_form() -> None:
    a = normalize_params("can.send", {"id": "0x7E0", "data": [2, 16, 1]})
    b = normalize_params("can.send", {"data": "021001", "id": 2016})
    assert a == b == {"id": 2016, "data": "02 10 01", "extended": False, "fd": False, "brs": False}
    assert normalize_params("psu.set", {"channel": "ch1", "voltage": 12, "current_limit": 2}) == {
        "channel": "ch1",
        "voltage": 12.0,
        "current_limit": 2.0,
    }
    assert normalize_params("can.read", {"ids": [{"from": 1, "to": 2}]})["ids"] == [
        {"from": 1, "to": 2}
    ]
    assert normalize_params("wait", {"duration": "1500ms"}) == {"duration": "1s500ms"}


# ---------------------------------------------------------------------------- energy
ENERGY: list[tuple[str, str | None, dict[str, Any], Energy]] = [
    ("psu.set", "psu1", {"channel": "ch1", "voltage": 1, "current_limit": 1}, Energy.NEUTRAL),
    ("psu.output", "psu1", {"channel": "ch1", "enabled": True}, Energy.ENERGIZING),
    ("psu.output", "psu1", {"channel": "ch1", "enabled": False}, Energy.DE_ENERGIZING),
    ("psu.measure", "psu1", {"channel": "ch1"}, Energy.READ),
    ("relay.set", "relays", {"relay": "K1", "state": "closed"}, Energy.ENERGIZING),
    ("relay.set", "relays", {"relay": "K1", "state": "open"}, Energy.DE_ENERGIZING),
    ("relay.set", "relays", {"relay": "K9", "state": "open"}, Energy.ENERGIZING),
    ("relay.set", "relays", {"relay": "K9", "state": "closed"}, Energy.DE_ENERGIZING),
    # A relay the bench does not know is treated as energizing (conservative).
    ("relay.set", "relays", {"relay": "K7", "state": "open"}, Energy.ENERGIZING),
    ("relay.set_safe", "relays", {}, Energy.DE_ENERGIZING),
    ("can.send", "can0", {"id": 1, "data": "00"}, Energy.NEUTRAL),
    ("can.periodic_start", "can0", {"id": 1, "data": "00", "period_ms": 10}, Energy.ENERGIZING),
    ("can.periodic_stop", "can0", {"task_id": "t1"}, Energy.DE_ENERGIZING),
    ("can.periodic_stop_all", "can0", {}, Energy.DE_ENERGIZING),
    ("can.read", "can0", {}, Energy.READ),
    ("serial.write", "con", {"data": "x"}, Energy.NEUTRAL),
    ("serial.read", "con", {}, Energy.READ),
    ("dmm.measure", "dmm1", {"point": "TP_3V3", "quantity": "dc_voltage"}, Energy.READ),
    ("action.run", "actions", {"name": "flash"}, Energy.NEUTRAL),
    ("action.run", "actions", {"name": "heater"}, Energy.ENERGIZING),
    ("action.run", "actions", {"name": "unknown"}, Energy.ENERGIZING),
    ("action.cancel_all", "actions", {}, Energy.DE_ENERGIZING),
    ("run.start", "bench", {"plan_hash": "sha256:" + "0" * 64}, Energy.NONE),
    ("wait", None, {"duration": "1s"}, Energy.NONE),
]


@pytest.mark.parametrize(("op", "device", "params", "energy"), ENERGY)
def test_energy_classification(
    op: str, device: str | None, params: dict[str, Any], energy: Energy
) -> None:
    assert classify(op, device, parse_params(op, params), FACTS) is energy


def test_every_op_has_an_energy_row() -> None:
    assert {row[0] for row in ENERGY} == set(COMMANDS)


# ---------------------------------------------------------------------------- Command
def _cmd(**kw: Any) -> Command:
    base: dict[str, Any] = {
        "op": "psu.set",
        "device": "psu1",
        "params": {"channel": "ch1", "voltage": 12.0, "current_limit": 2.0},
    }
    base.update(kw)
    return Command(**base)


def test_command_params_are_read_only_and_copied() -> None:
    source = {"channel": "ch1", "voltage": 12.0, "current_limit": 2.0}
    cmd = _cmd(params=source)
    source["voltage"] = 99.0
    assert cmd.params["voltage"] == 12.0
    with pytest.raises(TypeError):
        cmd.params["voltage"] = 1.0  # type: ignore[index]  # proving the mapping is read-only


def test_command_channel() -> None:
    assert _cmd().channel == "ch1"
    assert Command(op="can.send", device="can0", params={"id": 1, "data": "00"}).channel is None


def test_request_hash_golden() -> None:
    # Pinned: changing the canonical form breaks approval binding across versions. The value is
    # sha256 of the canonical JSON of {op, device, channel, params} (ARCHITECTURE §5):
    # {"channel":"ch1","device":"psu1","op":"psu.set","params":{"channel":"ch1",
    #  "current_limit":2.0,"voltage":12.0}}
    assert _cmd().request_hash() == (
        "sha256:ba912d389c989fe6ade867ca01daa4222f363034bd02ada359777efcb32b2ccb"
    )


def test_request_hash_excludes_origin_principal_and_references() -> None:
    a = _cmd()
    b = _cmd(
        origin=Origin.RUN,
        principal="someone",
        session_id="ses_1",
        run_id="run_1",
        approval_id="apr_1",
    )
    assert a.request_hash() == b.request_hash()


def test_request_hash_ignores_key_order_but_not_values() -> None:
    a = _cmd(params={"channel": "ch1", "voltage": 12.0, "current_limit": 2.0})
    b = _cmd(params={"current_limit": 2.0, "voltage": 12.0, "channel": "ch1"})
    c = _cmd(params={"channel": "ch1", "voltage": 12.5, "current_limit": 2.0})
    assert a.request_hash() == b.request_hash() != c.request_hash()
    assert a.request_hash() != _cmd(device="psu2").request_hash()
    assert a.request_hash() != _cmd(op="psu.output").request_hash()

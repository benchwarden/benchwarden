"""The canonical operation catalogue (POLICY_SPEC §2).

All layers use these op names: policy rules, plan steps, the executor, MCP tools, audit records.
This module is pure data. `core/commands.py` builds the runtime command registry on top of it.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType


class DeviceType(StrEnum):
    """What kind of device an op addresses."""

    PSU = "psu"
    RELAY = "relay"
    CAN = "can"
    SERIAL = "serial"
    DMM = "dmm"  # a multimeter that reaches named test points through a scanner (ADR-0025)
    ACTIONS = "actions"  # the reserved pseudo-device for declared actions
    BENCH = "bench"  # bench-level ops (run.start)


class OpClass(StrEnum):
    ACTUATION = "actuation"
    READ = "read"
    SAFE_STATE_ONLY = "safe_state_only"
    PLAN_ONLY = "plan_only"  # wait and the observation steps


@dataclass(frozen=True, slots=True)
class OpSpec:
    """Static facts about one operation."""

    name: str
    device_type: DeviceType | None
    op_class: OpClass
    # Numeric parameters a policy `limits` map may constrain.
    numeric_params: tuple[str, ...] = ()
    # Fields saved under `<save_as>.` by plan steps that support `save_as`.
    save_fields: tuple[str, ...] = ()


_A, _R, _S, _P = OpClass.ACTUATION, OpClass.READ, OpClass.SAFE_STATE_ONLY, OpClass.PLAN_ONLY
_PSU, _REL, _CAN, _SER = DeviceType.PSU, DeviceType.RELAY, DeviceType.CAN, DeviceType.SERIAL

OPS: MappingProxyType[str, OpSpec] = MappingProxyType(
    {
        spec.name: spec
        for spec in (
            OpSpec("psu.set", _PSU, _A, numeric_params=("voltage", "current_limit")),
            OpSpec("psu.output", _PSU, _A),
            OpSpec("psu.measure", _PSU, _R, save_fields=("voltage", "current")),
            OpSpec("relay.set", _REL, _A),
            OpSpec("relay.set_safe", _REL, _S),
            OpSpec("can.send", _CAN, _A),
            OpSpec("can.periodic_start", _CAN, _A, numeric_params=("period_ms",)),
            OpSpec("can.periodic_stop", _CAN, _A),
            OpSpec("can.periodic_stop_all", _CAN, _S),
            OpSpec("can.read", _CAN, _R, numeric_params=("duration_ms", "max_frames")),
            OpSpec("serial.write", _SER, _A),
            OpSpec("serial.read", _SER, _R, numeric_params=("duration_ms", "max_bytes")),
            OpSpec("dmm.measure", DeviceType.DMM, _R, save_fields=("value",)),
            OpSpec("action.run", DeviceType.ACTIONS, _A),
            OpSpec("action.cancel_all", DeviceType.ACTIONS, _S),
            OpSpec("run.start", DeviceType.BENCH, _A),
            OpSpec("wait", None, _P),
            OpSpec("can.expect", _CAN, _P, save_fields=("count", "latency_ms", "data")),
            OpSpec("can.expect_absent", _CAN, _P),
            OpSpec("serial.expect", _SER, _P, save_fields=("match", "latency_ms")),
            OpSpec("assert", None, _P),
        )
    }
)

# Ops that may appear as keys of a policy device rule: what agents and plans may call on a device.
POLICY_OPS: frozenset[str] = frozenset(
    name
    for name, spec in OPS.items()
    if spec.op_class in (_A, _R) and spec.device_type not in (DeviceType.BENCH, None)
)

# Op keys that may appear in plan steps.
PLAN_OPS: frozenset[str] = POLICY_OPS | frozenset(
    name for name, spec in OPS.items() if spec.op_class is _P
)

# Ops allowed in bench.yaml `safe_state.steps` (INV-8): de-energizing ops and wait only.
SAFE_STATE_OPS: frozenset[str] = frozenset(
    {"psu.output", "relay.set_safe", "can.periodic_stop_all", "action.cancel_all", "wait"}
)

# Driver name → device type of the bench device. `sim.ecu` and `sim.sensor_node` are world
# devices without operations.
DEVICE_TYPE_BY_DRIVER: MappingProxyType[str, DeviceType | None] = MappingProxyType(
    {
        "sim.psu": _PSU,
        "scpi.psu": _PSU,
        "sim.relay": _REL,
        "modbus.relay": _REL,
        "sim.can": _CAN,
        "can": _CAN,
        "sim.serial": _SER,
        "serial": _SER,
        "sim.dmm": DeviceType.DMM,
        "sim.ecu": None,
        "sim.sensor_node": None,
    }
)

# Device ids that bench.yaml may not use (POLICY_SPEC §3.3).
RESERVED_DEVICE_IDS: frozenset[str] = frozenset({"actions", "bench", "dut"})

# Built-in placeholders available in declared action argv (POLICY_SPEC §3.4).
BUILTIN_ACTION_PLACEHOLDERS: frozenset[str] = frozenset({"python", "data_dir", "bench_dir"})

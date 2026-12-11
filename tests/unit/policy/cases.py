"""The table of engine scenarios: one or more per evaluation step and per reason code (POL-2).

`test_engine_order.py` asserts outcome, codes and rule ids; `test_messages.py` snapshots the
full reasons (POL-14). Rows are grouped by the step of ARCHITECTURE §7 they exercise.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from benchwarden.core.policy import (
    CompiledPolicy,
    EvalContext,
    EvalMode,
    ResolvedApproval,
    RunContext,
    SafetyState,
)
from benchwarden.core.policy.ratelimit import Bucket
from benchwarden.core.state import BenchState
from tests.unit.policy.helpers import (
    HASH,
    LAYOUT,
    POLICY,
    POWERED,
    READY,
    SAFE,
    T_EVENING,
    T_NOON,
    psu_set,
    variant,
    with_viewer,
)


@dataclass(frozen=True)
class Case:
    name: str
    op: str
    device: str | None
    params: dict[str, Any] = field(default_factory=dict)
    expect: str = "deny"  # allow | deny | approval_required
    reasons: tuple[tuple[str, str], ...] = ()  # (code, rule_id)
    state: BenchState = READY
    who: str = "claude-agent"
    ctx: EvalContext = field(default_factory=EvalContext)
    policy: CompiledPolicy = POLICY
    rate: dict[Any, Bucket] = field(default_factory=dict)
    at: Any = T_NOON


def deny(code: str, rule_id: str) -> tuple[tuple[str, str], ...]:
    return ((code, rule_id),)


# ---------------------------------------------------------------------------- variants
VIEWER = variant(with_viewer)
OBSERVE = variant(lambda p: p.update(mode="observe"))
AUTONOMOUS = variant(lambda p: p.update(mode="autonomous"))


def _drop_dut_console(p: dict[str, Any]) -> None:
    del p["devices"]["dut_console"]


def _drop_measure(p: dict[str, Any]) -> None:
    del p["devices"]["psu1"]["psu.measure"]


def _output_denied(p: dict[str, Any]) -> None:
    p["devices"]["psu1"]["psu.output"]["allow"] = False


def _two_channels(b: dict[str, Any]) -> None:
    b["devices"]["psu1"]["channels"]["ch2"] = {"label": "aux"}
    b["safe_state"]["steps"].append(
        {"op": "psu.output", "device": "psu1", "channel": "ch2", "params": {"enabled": False}}
    )


def _drop_k2_rule(p: dict[str, Any]) -> None:
    del p["devices"]["relays"]["relay.set"]["relays"]["K2"]


def _other_action(b: dict[str, Any]) -> None:
    b["actions"]["other"] = {"argv": ["{python}", "-m", "x"], "allowed_executables": ["{python}"]}


def _small_dlc(p: dict[str, Any]) -> None:
    p["devices"]["can0"]["can.send"]["max_dlc"] = 4


def _no_ids(p: dict[str, Any]) -> None:
    del p["devices"]["can0"]["can.send"]["ids"]


def _send_needs_approval_except_tester(p: dict[str, Any]) -> None:
    rule = p["devices"]["can0"]["can.send"]
    rule["approval"] = "always"
    rule["payload_rules"].append({"id": 0x7E0, "data_prefix": "02 3E", "approval": "never"})


def _console_in_lab_hours(p: dict[str, Any]) -> None:
    p["devices"]["dut_console"]["serial.write"]["windows"] = ["lab_hours"]


def _send_unattended_deny(p: dict[str, Any]) -> None:
    p["devices"]["can0"]["can.send"]["unattended"] = "deny"


def _output_approval(p: dict[str, Any]) -> None:
    p["devices"]["psu1"]["psu.output"]["approval"] = "always"


def _runs_off(p: dict[str, Any]) -> None:
    p["runs"]["allow"] = False


def _autonomous_with(**runs: Any) -> CompiledPolicy:
    def edit(p: dict[str, Any]) -> None:
        p["mode"] = "autonomous"
        p["runs"].update(runs)

    return variant(edit)


def _reads_when_disabled(b: dict[str, Any]) -> None:
    b["devices"]["psu1"]["allow_reads_when_disabled"] = True


ME = "session:ses_me"
UNATTENDED = RunContext(run_id="run_1", unattended=True)
ATTENDED = RunContext(run_id="run_1", unattended=False)
APPROVED_RUN = RunContext(run_id="run_1", unattended=True, plan_approved=True)
GOOD = ResolvedApproval(approval_id="apr_1", valid=True)
EXPIRED = ResolvedApproval(approval_id="apr_1", valid=False, problem="it has expired")
EMPTY_BUCKET = {("claude-agent", "psu1", "psu.set"): Bucket(tokens=0.0, updated=1000.0)}
K4_CLOSED = {"relay": "K4", "state": "closed"}
START = {"plan_hash": HASH}
START_UNATTENDED = {"plan_hash": HASH, "unattended": True, "deadline": "2h"}

CASES: list[Case] = [
    # ------------------------------------------------------------ allowed baselines
    Case(
        "allow_k1_close_from_safe",
        "relay.set",
        "relays",
        {"relay": "K1", "state": "closed"},
        "allow",
        state=SAFE,
    ),
    Case("allow_psu_set_output_off", "psu.set", "psu1", psu_set(12.0), "allow", state=SAFE),
    Case("allow_output_on", "psu.output", "psu1", {"channel": "ch1", "enabled": True}, "allow"),
    Case("allow_read", "psu.measure", "psu1", {"channel": "ch1"}, "allow"),
    Case("allow_can_read", "can.read", "can0", {"duration_ms": 1000, "ids": [0x100]}, "allow"),
    # ------------------------------------------------------------ 1. bench gates
    Case(
        "latched",
        "psu.set",
        "psu1",
        psu_set(),
        reasons=deny("LATCHED", "runtime.latched"),
        ctx=EvalContext(safety_state=SafetyState.LATCHED),
    ),
    Case(
        "safe_state_failed",
        "psu.set",
        "psu1",
        psu_set(),
        reasons=deny("LATCHED", "runtime.safe_state_failed"),
        ctx=EvalContext(safety_state=SafetyState.SAFE_STATE_FAILED),
    ),
    Case(
        "safing",
        "relay.set",
        "relays",
        {"relay": "K1", "state": "open"},
        reasons=deny("SAFING_IN_PROGRESS", "runtime.safing"),
        ctx=EvalContext(safety_state=SafetyState.SAFING),
    ),
    Case(
        "booting",
        "psu.set",
        "psu1",
        psu_set(),
        reasons=deny("SAFING_IN_PROGRESS", "runtime.booting"),
        ctx=EvalContext(safety_state=SafetyState.BOOTING),
    ),
    Case(
        "latched_read_allowed",
        "psu.measure",
        "psu1",
        {"channel": "ch1"},
        "allow",
        ctx=EvalContext(safety_state=SafetyState.LATCHED),
    ),
    Case(
        "latched_beats_limit",
        "psu.set",
        "psu1",
        psu_set(99.0),
        reasons=deny("LATCHED", "runtime.latched"),
        ctx=EvalContext(safety_state=SafetyState.LATCHED),
    ),
    Case(
        "device_disabled",
        "psu.set",
        "psu1",
        psu_set(),
        reasons=deny("DEVICE_DISABLED", "runtime.device_disabled.psu1"),
        ctx=EvalContext(disabled_devices=frozenset({"psu1"})),
    ),
    Case(
        "device_disabled_de_energizing_allowed",
        "psu.output",
        "psu1",
        {"channel": "ch1", "enabled": False},
        "allow",
        ctx=EvalContext(disabled_devices=frozenset({"psu1"})),
    ),
    Case(
        "device_disabled_energizing",
        "psu.output",
        "psu1",
        {"channel": "ch1", "enabled": True},
        reasons=deny("DEVICE_DISABLED", "runtime.device_disabled.psu1"),
        ctx=EvalContext(disabled_devices=frozenset({"psu1"})),
    ),
    Case(
        "device_disabled_invalid_params",
        "psu.output",
        "psu1",
        {"channel": "ch1", "enabled": "no"},
        reasons=deny("DEVICE_DISABLED", "runtime.device_disabled.psu1"),
        ctx=EvalContext(disabled_devices=frozenset({"psu1"})),
    ),
    Case(
        "device_disabled_unknown_op",
        "psu.frobnicate",
        "psu1",
        {},
        reasons=deny("DEVICE_DISABLED", "runtime.device_disabled.psu1"),
        ctx=EvalContext(disabled_devices=frozenset({"psu1"})),
    ),
    Case(
        "device_disabled_read",
        "psu.measure",
        "psu1",
        {"channel": "ch1"},
        reasons=deny("DEVICE_DISABLED", "runtime.device_disabled.psu1"),
        ctx=EvalContext(disabled_devices=frozenset({"psu1"})),
    ),
    Case(
        "device_disabled_read_allowed",
        "psu.measure",
        "psu1",
        {"channel": "ch1"},
        "allow",
        ctx=EvalContext(disabled_devices=frozenset({"psu1"})),
        policy=variant(bench_edit=_reads_when_disabled),
    ),
    # ------------------------------------------------------------ 2. control lock
    Case(
        "locked_by_other",
        "psu.set",
        "psu1",
        psu_set(),
        reasons=deny("LOCKED_BY_OTHER", "runtime.control_lock"),
        ctx=EvalContext(lock_holder="run:run_9", requester=ME),
    ),
    Case(
        "lock_held_by_me",
        "psu.set",
        "psu1",
        psu_set(),
        "allow",
        ctx=EvalContext(lock_holder=ME, requester=ME),
    ),
    Case(
        "lock_read_by_other_ok",
        "psu.measure",
        "psu1",
        {"channel": "ch1"},
        "allow",
        ctx=EvalContext(lock_holder="run:run_9", requester=ME),
    ),
    # ------------------------------------------------------------ 3. role
    Case(
        "observer_actuation",
        "psu.set",
        "psu1",
        psu_set(),
        who="viewer",
        policy=VIEWER,
        reasons=deny("ROLE_FORBIDS", "principals.viewer.role"),
    ),
    Case(
        "observer_read",
        "psu.measure",
        "psu1",
        {"channel": "ch1"},
        "allow",
        who="viewer",
        policy=VIEWER,
    ),
    Case(
        "observer_run_start",
        "run.start",
        "bench",
        START,
        who="viewer",
        policy=VIEWER,
        reasons=deny("ROLE_FORBIDS", "principals.viewer.role"),
    ),
    Case(
        "admin_actuation",
        "relay.set",
        "relays",
        {"relay": "K1", "state": "open"},
        who="lab-admin",
        reasons=deny("ROLE_FORBIDS", "principals.lab-admin.role"),
    ),
    Case("admin_read", "can.read", "can0", {}, "allow", who="lab-admin"),
    Case(
        "unknown_principal",
        "psu.measure",
        "psu1",
        {"channel": "ch1"},
        who="ghost",
        reasons=deny("ROLE_FORBIDS", "principals.ghost"),
    ),
    Case(
        "role_before_mode",
        "psu.set",
        "psu1",
        psu_set(),
        who="viewer",
        policy=variant(lambda p: (with_viewer(p), p.update(mode="observe"))),
        reasons=deny("ROLE_FORBIDS", "principals.viewer.role"),
    ),
    # ------------------------------------------------------------ 4. mode
    Case(
        "observe_actuation",
        "psu.output",
        "psu1",
        {"channel": "ch1", "enabled": True},
        policy=OBSERVE,
        reasons=deny("MODE_FORBIDS", "mode"),
    ),
    Case(
        "observe_run_start",
        "run.start",
        "bench",
        START,
        policy=OBSERVE,
        reasons=deny("MODE_FORBIDS", "mode"),
    ),
    Case("observe_read", "serial.read", "dut_console", {}, "allow", policy=OBSERVE),
    Case(
        "runtime_mode_override",
        "psu.set",
        "psu1",
        psu_set(),
        ctx=EvalContext(mode="observe"),
        reasons=deny("MODE_FORBIDS", "mode"),
    ),
    # ------------------------------------------------------------ 5. rule lookup
    Case(
        "unknown_operation",
        "psu.frobnicate",
        "psu1",
        {},
        reasons=deny("UNKNOWN_OPERATION", "catalogue.psu.frobnicate"),
    ),
    Case(
        "op_device_mismatch",
        "psu.set",
        "relays",
        psu_set(),
        reasons=deny("UNKNOWN_OPERATION", "catalogue.psu.set"),
    ),
    Case(
        "unknown_device",
        "psu.set",
        "psu9",
        psu_set(),
        reasons=deny("UNKNOWN_DEVICE", "bench.devices.psu9"),
    ),
    Case(
        "world_device", "can.read", "ecu", {}, reasons=deny("UNKNOWN_DEVICE", "bench.devices.ecu")
    ),
    Case(
        "missing_device",
        "psu.set",
        None,
        psu_set(),
        reasons=deny("UNKNOWN_DEVICE", "bench.devices"),
    ),
    Case(
        "device_without_rules",
        "serial.read",
        "dut_console",
        {},
        policy=variant(_drop_dut_console),
        reasons=deny("NOT_ALLOWED", "devices.dut_console"),
    ),
    Case(
        "op_without_rule",
        "psu.measure",
        "psu1",
        {"channel": "ch1"},
        policy=variant(_drop_measure),
        reasons=deny("NOT_ALLOWED", "devices.psu1.psu.measure"),
    ),
    Case(
        "rule_allow_false",
        "psu.output",
        "psu1",
        {"channel": "ch1", "enabled": False},
        policy=variant(_output_denied),
        reasons=deny("NOT_ALLOWED", "devices.psu1.psu.output.allow"),
    ),
    Case(
        "safe_state_only_op",
        "relay.set_safe",
        "relays",
        {},
        reasons=deny("NOT_ALLOWED", "catalogue.relay.set_safe"),
    ),
    Case(
        "plan_only_op",
        "wait",
        None,
        {"duration": "1s"},
        reasons=deny("NOT_ALLOWED", "catalogue.wait"),
    ),
    Case(
        "unknown_op_before_params",
        "psu.frobnicate",
        "psu1",
        {"junk": object()},
        reasons=deny("UNKNOWN_OPERATION", "catalogue.psu.frobnicate"),
    ),
    # ------------------------------------------------------------ 6. params + entities
    Case(
        "param_wrong_type",
        "psu.set",
        "psu1",
        {"channel": "ch1", "voltage": "12", "current_limit": 2.0},
        reasons=deny("INVALID_PARAMS", "catalogue.psu.set.voltage"),
    ),
    Case(
        "param_missing",
        "psu.set",
        "psu1",
        {"channel": "ch1", "voltage": 12.0},
        reasons=deny("INVALID_PARAMS", "catalogue.psu.set.current_limit"),
    ),
    Case(
        "param_extra",
        "psu.output",
        "psu1",
        {"channel": "ch1", "enabled": True, "force": True},
        reasons=deny("INVALID_PARAMS", "catalogue.psu.output.force"),
    ),
    Case(
        "param_errors_accumulate",
        "psu.set",
        "psu1",
        {"channel": "ch1", "voltage": True},
        reasons=(
            ("INVALID_PARAMS", "catalogue.psu.set.voltage"),
            ("INVALID_PARAMS", "catalogue.psu.set.current_limit"),
        ),
    ),
    Case(
        "unknown_channel",
        "psu.set",
        "psu1",
        psu_set(channel="ch9"),
        reasons=deny("UNKNOWN_DEVICE", "bench.devices.psu1.channels.ch9"),
    ),
    Case(
        "channel_not_allowed",
        "psu.set",
        "psu1",
        psu_set(channel="ch2"),
        policy=variant(bench_edit=_two_channels),
        reasons=deny("NOT_ALLOWED", "devices.psu1.psu.set.channels"),
    ),
    Case(
        "unknown_relay",
        "relay.set",
        "relays",
        {"relay": "K9", "state": "closed"},
        reasons=deny("UNKNOWN_DEVICE", "bench.devices.relays.relays.K9"),
    ),
    Case(
        "relay_allow_false",
        "relay.set",
        "relays",
        {"relay": "K3", "state": "open"},
        reasons=deny("NOT_ALLOWED", "devices.relays.relay.set.relays.K3.allow"),
    ),
    Case(
        "relay_without_rule",
        "relay.set",
        "relays",
        {"relay": "K2", "state": "closed"},
        policy=variant(_drop_k2_rule),
        reasons=deny("NOT_ALLOWED", "devices.relays.relay.set.relays.K2"),
    ),
    Case(
        "unknown_action",
        "action.run",
        "actions",
        {"name": "nuke"},
        reasons=deny("UNKNOWN_OPERATION", "bench.actions.nuke"),
    ),
    Case(
        "action_without_rule",
        "action.run",
        "actions",
        {"name": "other"},
        policy=variant(bench_edit=_other_action),
        reasons=deny("NOT_ALLOWED", "devices.actions.action.run.actions.other"),
    ),
    Case(
        "action_param_missing",
        "action.run",
        "actions",
        {"name": "flash_ecu"},
        reasons=deny("INVALID_PARAMS", "bench.actions.flash_ecu.params.image"),
    ),
    Case(
        "action_param_unknown",
        "action.run",
        "actions",
        {"name": "flash_ecu", "params": {"image": "firmware/a.hex", "speed": 9}},
        reasons=deny("INVALID_PARAMS", "bench.actions.flash_ecu.params.speed"),
    ),
    Case(
        "action_param_traversal",
        "action.run",
        "actions",
        {"name": "flash_ecu", "params": {"image": "firmware/../../etc/passwd.hex"}},
        reasons=deny("INVALID_PARAMS", "bench.actions.flash_ecu.params.image"),
    ),
    Case(
        "action_param_outside_dirs",
        "action.run",
        "actions",
        {"name": "flash_ecu", "params": {"image": "other/fw.hex"}},
        reasons=deny("INVALID_PARAMS", "bench.actions.flash_ecu.params.image"),
    ),
    Case(
        "action_param_extension",
        "action.run",
        "actions",
        {"name": "flash_ecu", "params": {"image": "firmware/fw.exe"}},
        reasons=deny("INVALID_PARAMS", "bench.actions.flash_ecu.params.image"),
    ),
    Case(
        "can_standard_id_too_big",
        "can.send",
        "can0",
        {"id": 0x800, "data": "00"},
        reasons=deny("INVALID_PARAMS", "catalogue.can.send.id"),
    ),
    Case(
        "can_brs_without_fd",
        "can.send",
        "can0",
        {"id": 0x200, "data": "00", "brs": True},
        reasons=deny("INVALID_PARAMS", "catalogue.can.send.brs"),
    ),
    Case(
        "can_classic_too_long",
        "can.send",
        "can0",
        {"id": 0x200, "data": [0] * 9},
        reasons=deny("INVALID_PARAMS", "catalogue.can.send.data"),
    ),
    Case(
        "can_fd_bad_length",
        "can.send",
        "can0",
        {"id": 0x200, "data": [0] * 9, "fd": True},
        reasons=deny("INVALID_PARAMS", "catalogue.can.send.data"),
    ),
    Case(
        "serial_write_too_big",
        "serial.write",
        "dut_console",
        {"data": "é" * 2100},
        reasons=deny("INVALID_PARAMS", "catalogue.serial.write.data"),
    ),
    # ------------------------------------------------------------ 7. limits / max_step
    Case(
        "limit_above_max",
        "psu.set",
        "psu1",
        psu_set(24.0),
        reasons=deny("LIMIT_EXCEEDED", "devices.psu1.psu.set.limits.voltage.max"),
    ),
    Case(
        "limit_below_min",
        "psu.set",
        "psu1",
        psu_set(12.0, 0.01),
        reasons=deny("LIMIT_EXCEEDED", "devices.psu1.psu.set.limits.current_limit.min"),
    ),
    Case(
        "limits_accumulate",
        "psu.set",
        "psu1",
        psu_set(24.0, 4.0),
        reasons=(
            ("LIMIT_EXCEEDED", "devices.psu1.psu.set.limits.voltage.max"),
            ("LIMIT_EXCEEDED", "devices.psu1.psu.set.limits.current_limit.max"),
        ),
    ),
    Case("limit_inclusive", "psu.set", "psu1", psu_set(14.5, 3.0), "allow"),
    Case(
        "read_duration_limit",
        "can.read",
        "can0",
        {"duration_ms": 20000},
        reasons=deny("LIMIT_EXCEEDED", "limits.max_read_duration"),
    ),
    Case(
        "max_step_exceeded",
        "psu.set",
        "psu1",
        psu_set(5.0),
        state=POWERED,
        reasons=deny("STEP_EXCEEDED", "devices.psu1.psu.set.max_step.voltage"),
    ),
    Case(
        "max_step_up_exceeded",
        "psu.set",
        "psu1",
        psu_set(7.0),
        state=POWERED.with_commanded({"psu1.ch1.voltage": 0.0}, T_NOON),
        reasons=deny("STEP_EXCEEDED", "devices.psu1.psu.set.max_step.voltage"),
    ),
    Case("max_step_exact", "psu.set", "psu1", psu_set(6.0), "allow", state=POWERED),
    Case(
        "max_step_float_edge",
        "psu.set",
        "psu1",
        psu_set(12.3),
        "allow",
        state=POWERED.with_commanded({"psu1.ch1.voltage": 6.3}, T_NOON),
    ),
    Case("max_step_output_off_free", "psu.set", "psu1", psu_set(1.0), "allow"),
    Case(
        "max_step_output_unknown",
        "psu.set",
        "psu1",
        psu_set(11.0),
        state=READY.mark_unknown(["psu1.ch1.output"], T_NOON),
        reasons=deny("UNKNOWN_STATE", "devices.psu1.psu.set.max_step.voltage"),
    ),
    Case(
        "max_step_value_unknown",
        "psu.set",
        "psu1",
        psu_set(11.0),
        state=POWERED.mark_unknown(["psu1.ch1.voltage"], T_NOON),
        reasons=deny("UNKNOWN_STATE", "devices.psu1.psu.set.max_step.voltage"),
    ),
    Case(
        "limit_and_step_accumulate",
        "psu.set",
        "psu1",
        psu_set(24.0),
        state=POWERED,
        reasons=(
            ("LIMIT_EXCEEDED", "devices.psu1.psu.set.limits.voltage.max"),
            ("STEP_EXCEEDED", "devices.psu1.psu.set.max_step.voltage"),
        ),
    ),
    # ------------------------------------------------------------ 8. CAN / op-specific
    Case(
        "can_id_not_allowed",
        "can.send",
        "can0",
        {"id": 0x123, "data": "00"},
        reasons=deny("NOT_ALLOWED", "devices.can0.can.send.ids"),
    ),
    Case(
        "can_no_ids",
        "can.send",
        "can0",
        {"id": 0x200, "data": "00"},
        policy=variant(_no_ids),
        reasons=deny("NOT_ALLOWED", "devices.can0.can.send.ids"),
    ),
    Case(
        "can_extended_not_allowed",
        "can.send",
        "can0",
        {"id": 0x7E0, "data": "00", "extended": True},
        reasons=deny("NOT_ALLOWED", "devices.can0.can.send.extended"),
    ),
    Case(
        "can_fd_not_allowed",
        "can.send",
        "can0",
        {"id": 0x200, "data": "00", "fd": True},
        reasons=deny("NOT_ALLOWED", "devices.can0.can.send.fd"),
    ),
    Case(
        "can_dlc_above_max",
        "can.send",
        "can0",
        {"id": 0x200, "data": "00 01 02 03 04"},
        policy=variant(_small_dlc),
        reasons=deny("LIMIT_EXCEEDED", "devices.can0.can.send.max_dlc"),
    ),
    Case(
        "can_payload_denied",
        "can.send",
        "can0",
        {"id": 0x7E0, "data": "02 10 02"},
        reasons=deny("NOT_ALLOWED", "devices.can0.can.send.payload_rules.0"),
    ),
    Case(
        "can_payload_needs_approval",
        "can.send",
        "can0",
        {"id": 0x7E0, "data": "02 11 01"},
        "approval_required",
        reasons=deny("APPROVAL_REQUIRED", "devices.can0.can.send.payload_rules.1.approval"),
    ),
    Case("can_payload_no_match", "can.send", "can0", {"id": 0x7E0, "data": "02 10 01"}, "allow"),
    Case(
        "can_payload_shorter_than_prefix", "can.send", "can0", {"id": 0x7E0, "data": "02"}, "allow"
    ),
    Case(
        "can_payload_overrides_base_approval",
        "can.send",
        "can0",
        {"id": 0x7E0, "data": "02 3E 00"},
        "allow",
        policy=variant(_send_needs_approval_except_tester),
    ),
    Case(
        "can_base_approval_without_match",
        "can.send",
        "can0",
        {"id": 0x7E0, "data": "02 10 01"},
        "approval_required",
        policy=variant(_send_needs_approval_except_tester),
        reasons=deny("APPROVAL_REQUIRED", "devices.can0.can.send.approval"),
    ),
    Case(
        "periodic_period_too_short",
        "can.periodic_start",
        "can0",
        {"id": 0x200, "data": "00", "period_ms": 5},
        reasons=deny("LIMIT_EXCEEDED", "devices.can0.can.periodic_start.min_period_ms"),
    ),
    Case(
        "periodic_max_tasks",
        "can.periodic_start",
        "can0",
        {"id": 0x200, "data": "00", "period_ms": 100},
        state=READY.with_commanded({"can0.periodic_tasks": 4}, T_NOON),
        reasons=deny("LIMIT_EXCEEDED", "devices.can0.can.periodic_start.max_tasks"),
    ),
    Case(
        "periodic_tasks_unknown",
        "can.periodic_start",
        "can0",
        {"id": 0x200, "data": "00", "period_ms": 100},
        state=READY.mark_unknown(["can0.periodic_tasks"], T_NOON),
        reasons=deny("UNKNOWN_STATE", "devices.can0.can.periodic_start.max_tasks"),
    ),
    Case(
        "periodic_id_not_allowed",
        "can.periodic_start",
        "can0",
        {"id": 0x7E0, "data": "00", "period_ms": 100},
        reasons=deny("NOT_ALLOWED", "devices.can0.can.periodic_start.ids"),
    ),
    Case(
        "periodic_allowed",
        "can.periodic_start",
        "can0",
        {"id": 0x200, "data": "00", "period_ms": 100},
        "allow",
    ),
    # ------------------------------------------------------------ 9. rate limits
    Case(
        "rate_limited",
        "psu.set",
        "psu1",
        psu_set(),
        rate=EMPTY_BUCKET,
        reasons=deny("RATE_LIMITED", "devices.psu1.psu.set.rate_limit"),
    ),
    Case(
        "rate_limited_check_mode",
        "psu.set",
        "psu1",
        psu_set(),
        rate=EMPTY_BUCKET,
        ctx=EvalContext(eval_mode=EvalMode.CHECK),
        reasons=deny("RATE_LIMITED", "devices.psu1.psu.set.rate_limit"),
    ),
    Case(
        "rate_ignored_in_preflight",
        "psu.set",
        "psu1",
        psu_set(),
        "allow",
        rate=EMPTY_BUCKET,
        ctx=EvalContext(eval_mode=EvalMode.PREFLIGHT, run=UNATTENDED),
    ),
    Case(
        "rate_run_has_own_bucket",
        "psu.set",
        "psu1",
        psu_set(),
        "allow",
        rate=EMPTY_BUCKET,
        ctx=EvalContext(run=ATTENDED),
    ),
    # ------------------------------------------------------------ 10. time windows
    Case(
        "inside_window",
        "serial.write",
        "dut_console",
        {"data": "x"},
        "allow",
        policy=variant(_console_in_lab_hours),
    ),
    Case(
        "outside_window",
        "serial.write",
        "dut_console",
        {"data": "x"},
        at=T_EVENING,
        policy=variant(_console_in_lab_hours),
        reasons=deny("OUTSIDE_TIME_WINDOW", "devices.dut_console.serial.write.windows"),
    ),
    Case(
        "window_at_planned_start",
        "serial.write",
        "dut_console",
        {"data": "x"},
        policy=variant(_console_in_lab_hours),
        ctx=EvalContext(eval_mode=EvalMode.PREFLIGHT, at=T_EVENING),
        reasons=deny("OUTSIDE_TIME_WINDOW", "devices.dut_console.serial.write.windows"),
    ),
    # ------------------------------------------------------------ 11. unattended
    Case(
        "unattended_relay_forbidden",
        "relay.set",
        "relays",
        K4_CLOSED,
        ctx=EvalContext(run=APPROVED_RUN),
        reasons=deny("UNATTENDED_FORBIDDEN", "devices.relays.relay.set.relays.K4.unattended"),
    ),
    Case(
        "unattended_op_forbidden",
        "can.send",
        "can0",
        {"id": 0x200, "data": "00"},
        ctx=EvalContext(run=UNATTENDED),
        policy=variant(_send_unattended_deny),
        reasons=deny("UNATTENDED_FORBIDDEN", "devices.can0.can.send.unattended"),
    ),
    Case(
        "attended_run_relay_ok",
        "relay.set",
        "relays",
        K4_CLOSED,
        "allow",
        ctx=EvalContext(run=RunContext("run_1", unattended=False, plan_approved=True)),
    ),
    # ------------------------------------------------------------ 12. interlocks
    Case(
        "interlock_forbid",
        "relay.set",
        "relays",
        K4_CLOSED,
        state=POWERED,
        reasons=deny("INTERLOCK", "interlocks.no-short-while-powered"),
    ),
    Case(
        "interlock_before_approval",
        "relay.set",
        "relays",
        K4_CLOSED,
        state=POWERED,
        ctx=EvalContext(approval=GOOD),
        reasons=deny("INTERLOCK", "interlocks.no-short-while-powered"),
    ),
    Case(
        "interlock_require",
        "relay.set",
        "relays",
        {"relay": "K2", "state": "closed"},
        state=SAFE,
        reasons=deny("INTERLOCK", "interlocks.ignition-needs-battery"),
    ),
    Case(
        "interlock_require_unknown",
        "relay.set",
        "relays",
        {"relay": "K2", "state": "closed"},
        state=SAFE.mark_unknown(["relays.K1"], T_NOON),
        reasons=deny("UNKNOWN_STATE", "interlocks.ignition-needs-battery"),
    ),
    Case(
        "interlock_projected_output_on",
        "psu.output",
        "psu1",
        {"channel": "ch1", "enabled": True},
        state=READY.with_commanded({"relays.K4": "closed"}, T_NOON),
        reasons=deny("INTERLOCK", "interlocks.no-short-while-powered"),
    ),
    Case(
        "interlock_neutral_command_checked",
        "can.send",
        "can0",
        {"id": 0x200, "data": "00"},
        state=POWERED.mark_unknown(["relays.K4"], T_NOON),
        reasons=deny("UNKNOWN_STATE", "interlocks.no-short-while-powered"),
    ),
    Case(
        "de_energizing_exempt_require",
        "relay.set",
        "relays",
        {"relay": "K1", "state": "open"},
        "allow",
        state=READY.with_commanded({"relays.K2": "closed"}, T_NOON),
    ),
    Case(
        "de_energizing_exempt_unknown",
        "psu.output",
        "psu1",
        {"channel": "ch1", "enabled": False},
        "allow",
        state=POWERED.mark_unknown(["relays.K4", "relays.K1", "relays.K2"], T_NOON),
    ),
    Case(
        "periodic_stop_exempt",
        "can.periodic_stop",
        "can0",
        {"task_id": "tsk_1"},
        "allow",
        state=POWERED.mark_unknown(["relays.K4", "can0.periodic_tasks"], T_NOON),
    ),
    Case(
        "reads_skip_interlocks",
        "psu.measure",
        "psu1",
        {"channel": "ch1"},
        "allow",
        state=POWERED.with_commanded({"relays.K4": "closed"}, T_NOON),
    ),
    # ------------------------------------------------------------ 13. approval
    Case(
        "relay_needs_approval",
        "relay.set",
        "relays",
        K4_CLOSED,
        "approval_required",
        reasons=deny("APPROVAL_REQUIRED", "devices.relays.relay.set.relays.K4.approval"),
    ),
    Case(
        "relay_with_valid_approval",
        "relay.set",
        "relays",
        K4_CLOSED,
        "allow",
        ctx=EvalContext(approval=GOOD),
    ),
    Case(
        "relay_with_expired_approval",
        "relay.set",
        "relays",
        K4_CLOSED,
        ctx=EvalContext(approval=EXPIRED),
        reasons=deny("APPROVAL_INVALID", "runtime.approval"),
    ),
    Case(
        "invalid_approval_not_needed",
        "psu.set",
        "psu1",
        psu_set(),
        ctx=EvalContext(approval=EXPIRED),
        reasons=deny("APPROVAL_INVALID", "runtime.approval"),
    ),
    Case(
        "valid_approval_not_needed",
        "psu.set",
        "psu1",
        psu_set(),
        "allow",
        ctx=EvalContext(approval=GOOD),
    ),
    Case(
        "action_needs_approval",
        "action.run",
        "actions",
        {"name": "flash_ecu", "params": {"image": "firmware/fw-4.2.1.hex"}},
        "approval_required",
        reasons=deny("APPROVAL_REQUIRED", "devices.actions.action.run.actions.flash_ecu.approval"),
    ),
    Case(
        "rule_needs_approval",
        "psu.output",
        "psu1",
        {"channel": "ch1", "enabled": True},
        "approval_required",
        policy=variant(_output_approval),
        reasons=deny("APPROVAL_REQUIRED", "devices.psu1.psu.output.approval"),
    ),
    Case(
        "plan_approval_covers_step",
        "relay.set",
        "relays",
        K4_CLOSED,
        "allow",
        ctx=EvalContext(run=RunContext("run_1", unattended=False, plan_approved=True)),
    ),
    Case(
        "unapproved_run_step_needs_approval",
        "relay.set",
        "relays",
        K4_CLOSED,
        "approval_required",
        ctx=EvalContext(run=ATTENDED),
        reasons=deny("APPROVAL_REQUIRED", "devices.relays.relay.set.relays.K4.approval"),
    ),
    # ------------------------------------------------------------ run.start
    Case(
        "run_start_assisted_needs_approval",
        "run.start",
        "bench",
        START,
        "approval_required",
        reasons=deny("APPROVAL_REQUIRED", "mode"),
    ),
    Case(
        "run_start_assisted_approved",
        "run.start",
        "bench",
        START,
        "allow",
        ctx=EvalContext(approval=GOOD),
    ),
    Case(
        "run_start_runs_disabled",
        "run.start",
        "bench",
        START,
        policy=variant(_runs_off),
        reasons=deny("NOT_ALLOWED", "runs.allow"),
    ),
    Case(
        "run_start_bad_hash",
        "run.start",
        "bench",
        {"plan_hash": "nope"},
        reasons=deny("INVALID_PARAMS", "catalogue.run.start.plan_hash"),
    ),
    Case(
        "run_start_wrong_device",
        "run.start",
        "psu1",
        START,
        reasons=deny("UNKNOWN_OPERATION", "catalogue.run.start"),
    ),
    Case(
        "run_start_deadline_too_long",
        "run.start",
        "bench",
        {"plan_hash": HASH, "deadline": "20h"},
        reasons=deny("LIMIT_EXCEEDED", "runs.max_duration"),
    ),
    Case(
        "run_start_autonomous", "run.start", "bench", START_UNATTENDED, "allow", policy=AUTONOMOUS
    ),
    Case(
        "run_start_autonomous_step_needs_approval",
        "run.start",
        "bench",
        START_UNATTENDED,
        "approval_required",
        policy=AUTONOMOUS,
        ctx=EvalContext(plan_approval_rules=("devices.actions.action.run.actions.flash_ecu",)),
        reasons=deny("APPROVAL_REQUIRED", "devices.actions.action.run.actions.flash_ecu"),
    ),
    Case(
        "run_start_autonomous_runs_approval_always",
        "run.start",
        "bench",
        START,
        "approval_required",
        policy=_autonomous_with(approval="always"),
        reasons=deny("APPROVAL_REQUIRED", "runs.approval"),
    ),
    Case(
        "run_start_unattended_denied",
        "run.start",
        "bench",
        START_UNATTENDED,
        policy=_autonomous_with(unattended="deny"),
        reasons=deny("UNATTENDED_FORBIDDEN", "runs.unattended"),
    ),
    Case(
        "run_start_outside_runs_window",
        "run.start",
        "bench",
        START_UNATTENDED,
        policy=_autonomous_with(windows=["nights_and_weekends"]),
        reasons=deny("OUTSIDE_TIME_WINDOW", "runs.windows"),
    ),
    Case(
        "run_start_inside_runs_window",
        "run.start",
        "bench",
        START_UNATTENDED,
        "allow",
        at=T_EVENING,
        policy=_autonomous_with(windows=["nights_and_weekends"]),
    ),
    Case(
        "run_start_attended_ignores_runs_window",
        "run.start",
        "bench",
        START,
        "allow",
        policy=_autonomous_with(windows=["nights_and_weekends"]),
    ),
    Case(
        "run_start_invalid_approval",
        "run.start",
        "bench",
        START,
        ctx=EvalContext(approval=EXPIRED),
        reasons=deny("APPROVAL_INVALID", "runtime.approval"),
    ),
]

assert len({c.name for c in CASES}) == len(CASES), "case names must be unique"
assert LAYOUT is POLICY.layout

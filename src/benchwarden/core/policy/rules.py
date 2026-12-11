"""Rule lookup, parameter validation, bench entities and op-specific (CAN, action) rules.

Default deny (INV-3): a command passes only with an explicit `allow: true` rule for the device
and op, and for the channel, relay, action, meter test point or CAN id it names.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ValidationError

from benchwarden.config.bench import param_problem
from benchwarden.config.ops import OpClass
from benchwarden.config.policy import (
    ActionRunRule,
    CanPeriodicStartRule,
    CanSendRule,
    DmmMeasureRule,
    PayloadRule,
    RelaySetRule,
    SubRule,
)
from benchwarden.config.types import can_id_in
from benchwarden.core.commands import (
    MAX_SERIAL_WRITE_BYTES,
    ActionRunParams,
    CanPeriodicStartParams,
    CanSendParams,
    CommandSpec,
    DmmMeasureParams,
    PsuMeasureParams,
    PsuOutputParams,
    PsuSetParams,
    RelaySetParams,
    SerialWriteParams,
)
from benchwarden.core.policy.compiled import CompiledPolicy, Rule
from benchwarden.core.policy.decision import Reason, reason
from benchwarden.core.state import BenchState
from benchwarden.errors import ReasonCode

MAX_STANDARD_CAN_ID = 0x7FF
CAN_FD_LENGTHS = frozenset({*range(9), 12, 16, 20, 24, 32, 48, 64})
_SHORT_INPUT = 64

_R = ReasonCode


def can_id(value: int) -> str:
    return f"0x{value:X}"


# ---------------------------------------------------------------------------- lookup
def catalogue_reasons(op: str, spec: CommandSpec | None) -> list[Reason]:
    """The op must exist and be callable by agents and plans."""
    if spec is None:
        return [
            reason(
                _R.UNKNOWN_OPERATION,
                f"{op} is not a BenchWarden operation",
                f"catalogue.{op}",
                op=op,
            )
        ]
    if spec.op_class is OpClass.SAFE_STATE_ONLY:
        return [
            reason(
                _R.NOT_ALLOWED,
                f"{op} runs only as part of the safe-state sequence; call "
                "bench_safe_state to make the bench safe",
                f"catalogue.{op}",
                op=op,
            )
        ]
    if spec.op_class is OpClass.PLAN_ONLY:
        return [
            reason(
                _R.NOT_ALLOWED, f"{op} is only available as a plan step", f"catalogue.{op}", op=op
            )
        ]
    return []


def device_reasons(
    policy: CompiledPolicy, op: str, spec: CommandSpec, device: str | None
) -> list[Reason]:
    """The device must be on the bench and of the op's device type."""
    if device is None:
        return [reason(_R.UNKNOWN_DEVICE, f"{op} needs a device", "bench.devices", op=op)]
    layout = policy.layout
    if device not in layout.device_types:
        return [
            reason(
                _R.UNKNOWN_DEVICE,
                f"Device {device} is not on this bench",
                f"bench.devices.{device}",
                device=device,
            )
        ]
    dtype = layout.device_type(device)
    if dtype is None:
        return [
            reason(
                _R.UNKNOWN_DEVICE,
                f"Device {device} is a simulated world device and has no operations",
                f"bench.devices.{device}",
                device=device,
            )
        ]
    if dtype != spec.device_type:
        return [
            reason(
                _R.UNKNOWN_OPERATION,
                f"{op} is not an operation of {device}, which is a {dtype} device",
                f"catalogue.{op}",
                op=op,
                device=device,
                device_type=dtype.value,
            )
        ]
    return []


def rule_reasons(policy: CompiledPolicy, op: str, device: str) -> tuple[Rule | None, list[Reason]]:
    """The explicit `allow: true` rule for device + op, or the NOT_ALLOWED reason."""
    hint = "bench_describe lists what the policy allows"
    if not policy.has_device_rules(device):
        return None, [
            reason(
                _R.NOT_ALLOWED,
                f"The policy has no rules for {device}, so nothing is allowed on it",
                f"devices.{device}",
                device=device,
                hint=hint,
            )
        ]
    rule = policy.rules.get((device, op))
    if rule is None:
        return None, [
            reason(
                _R.NOT_ALLOWED,
                f"The policy does not allow {op} on {device}",
                f"devices.{device}.{op}",
                device=device,
                op=op,
                hint=hint,
            )
        ]
    if not rule.allow:
        return None, [
            reason(
                _R.NOT_ALLOWED,
                f"The policy sets allow: false for {op} on {device}",
                f"devices.{device}.{op}.allow",
                device=device,
                op=op,
            )
        ]
    return rule, []


# ---------------------------------------------------------------------------- params
def _requested(value: Any) -> Any:
    """A short, JSON-safe echo of the offending input for `details`, or None."""
    if isinstance(value, bool | int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str) and len(value) <= _SHORT_INPUT:
        return value
    return None


def param_reasons(op: str, spec: CommandSpec, params: Any) -> tuple[BaseModel | None, list[Reason]]:
    """Validate params against the op schema (strict, no coercion)."""
    try:
        return spec.parse(params), []
    except ValidationError as exc:
        out = []
        for err in exc.errors():
            loc = err["loc"]
            param = ".".join(str(p) for p in loc) or "params"
            kind = err["type"]
            if kind == "missing":
                message = f"{op} needs parameter {param}"
            elif kind == "extra_forbidden":
                message = f"{op} has no parameter {param}"
            else:
                message = f"{op} parameter {param} is invalid: {err['msg']}"
            details: dict[str, Any] = {"param": param, "error": kind}
            if kind not in ("missing", "extra_forbidden"):
                requested = _requested(err.get("input"))
                if requested is not None:
                    details["requested"] = requested
            top = str(loc[0]) if loc else "params"
            out.append(reason(_R.INVALID_PARAMS, message, f"catalogue.{op}.{top}", **details))
        return None, out


# ---------------------------------------------------------------------------- entities
@dataclass(frozen=True, slots=True)
class SubTarget:
    """A per-relay or per-action rule that also applies (approval, unattended)."""

    rule: SubRule
    rule_id: str
    what: str  # "switching relay K4 of relays" / "action flash_ecu"


def entity_reasons(
    policy: CompiledPolicy, op: str, device: str, rule: Rule, params: BaseModel
) -> tuple[SubTarget | None, list[Reason]]:
    """The channel/relay/action must exist on the bench and be allowed by the rule."""
    base = f"devices.{device}.{op}"
    layout = policy.layout
    if isinstance(params, PsuSetParams | PsuOutputParams | PsuMeasureParams):
        ch = params.channel
        if ch not in layout.psu_channels.get(device, ()):
            return None, [
                reason(
                    _R.UNKNOWN_DEVICE,
                    f"{device} has no channel {ch}",
                    f"bench.devices.{device}.channels.{ch}",
                    device=device,
                    channel=ch,
                )
            ]
        allowed = getattr(rule, "channels", None)
        if allowed is not None and ch not in allowed:
            return None, [
                reason(
                    _R.NOT_ALLOWED,
                    f"Channel {ch} of {device} is not in the channels the policy allows for {op}",
                    f"{base}.channels",
                    channel=ch,
                    allowed=list(allowed),
                )
            ]
        return None, []
    if isinstance(params, DmmMeasureParams):
        return None, _point_reasons(layout.dmm_points.get(device, ()), device, rule, params)
    if isinstance(params, RelaySetParams | ActionRunParams):
        expected = RelaySetRule if isinstance(params, RelaySetParams) else ActionRunRule
        if not isinstance(rule, expected):  # pragma: no cover - DeviceRules types rules by op
            return None, [_mismatch(base)]
    if isinstance(params, RelaySetParams) and isinstance(rule, RelaySetRule):
        relay = params.relay
        if layout.relay_safe_position(device, relay) is None:
            return None, [
                reason(
                    _R.UNKNOWN_DEVICE,
                    f"{device} has no relay {relay}",
                    f"bench.devices.{device}.relays.{relay}",
                    device=device,
                    relay=relay,
                )
            ]
        return _sub_rule(
            rule.relays,
            relay,
            f"{base}.relays.{relay}",
            f"switching relay {relay} of {device}",
            f"relay {relay} of {device}",
        )
    if isinstance(params, ActionRunParams) and isinstance(rule, ActionRunRule):
        name = params.name
        if name not in policy.actions:
            return None, [
                reason(
                    _R.UNKNOWN_OPERATION,
                    f"Action {name} is not declared on this bench",
                    f"bench.actions.{name}",
                    action=name,
                )
            ]
        sub, reasons = _sub_rule(
            rule.actions, name, f"{base}.actions.{name}", f"action {name}", f"action {name}"
        )
        if reasons:
            return None, reasons
        return sub, action_param_reasons(policy, params)
    return None, []


def _point_reasons(
    points: tuple[str, ...], device: str, rule: Rule, params: DmmMeasureParams
) -> list[Reason]:
    """The test point must be declared on the meter and in the rule's `points`, if any."""
    point = params.point
    if point not in points:
        return [
            reason(
                _R.UNKNOWN_DEVICE,
                f"{device} has no test point {point}",
                f"bench.devices.{device}.points.{point}",
                device=device,
                point=point,
                hint="bench_describe lists the test points of each meter",
            )
        ]
    if not isinstance(rule, DmmMeasureRule):  # pragma: no cover - DeviceRules types rules by op
        return [_mismatch(f"devices.{device}.dmm.measure")]
    if rule.points is not None and point not in rule.points:
        return [
            reason(
                _R.NOT_ALLOWED,
                f"Test point {point} of {device} is not in the points the policy allows for "
                "dmm.measure",
                f"devices.{device}.dmm.measure.points",
                point=point,
                allowed=list(rule.points),
            )
        ]
    return []


def _mismatch(rule_id: str) -> Reason:  # pragma: no cover - unreachable by construction
    # Fail closed if a rule ever has an unexpected type: never skip the checks it would carry.
    return reason(
        _R.NOT_ALLOWED, "The policy rule for this operation has an unexpected form", rule_id
    )


def _sub_rule(
    rules: dict[str, SubRule] | None, key: str, rule_id: str, what: str, label: str
) -> tuple[SubTarget | None, list[Reason]]:
    sub = (rules or {}).get(key)
    if sub is None:
        return None, [
            reason(_R.NOT_ALLOWED, f"The policy has no rule for {label}, so it is denied", rule_id)
        ]
    if not sub.allow:
        return None, [
            reason(_R.NOT_ALLOWED, f"The policy does not allow {what}", f"{rule_id}.allow")
        ]
    return SubTarget(sub, rule_id, what), []


def action_param_reasons(policy: CompiledPolicy, params: ActionRunParams) -> list[Reason]:
    """Params of a declared action, checked against its schema (POL-11). Pure: no filesystem."""
    action = policy.actions[params.name]
    name = params.name
    out: list[Reason] = []
    for pname, declared in action.params.items():
        if declared.required and pname not in params.params:
            out.append(
                reason(
                    _R.INVALID_PARAMS,
                    f"Action {name} needs param {pname}",
                    f"bench.actions.{name}.params.{pname}",
                    param=pname,
                )
            )
    for pname, value in params.params.items():
        rule_id = f"bench.actions.{name}.params.{pname}"
        spec = action.params.get(pname)
        if spec is None:
            out.append(
                reason(
                    _R.INVALID_PARAMS, f"Action {name} has no param {pname}", rule_id, param=pname
                )
            )
            continue
        problem = param_problem(spec, value)
        if problem is not None:
            out.append(
                reason(
                    _R.INVALID_PARAMS,
                    f"Action {name} param {pname} is invalid: {problem.rstrip('.')}",
                    rule_id,
                    param=pname,
                    requested=_requested(value),
                )
            )
    return out


def frame_param_reasons(op: str, params: BaseModel) -> list[Reason]:
    """CAN frame sanity and the serial write size (SEC-4); independent of the policy."""
    out: list[Reason] = []
    if isinstance(params, CanSendParams | CanPeriodicStartParams):
        if not params.extended and params.id > MAX_STANDARD_CAN_ID:
            out.append(
                reason(
                    _R.INVALID_PARAMS,
                    f"CAN id {can_id(params.id)} is above 0x7FF and needs extended: true",
                    f"catalogue.{op}.id",
                    requested=params.id,
                )
            )
        if isinstance(params, CanSendParams) and params.brs and not params.fd:
            out.append(
                reason(
                    _R.INVALID_PARAMS, "brs (bit-rate switch) needs fd: true", f"catalogue.{op}.brs"
                )
            )
        n = len(params.data)
        if not params.fd and n > 8:
            out.append(
                reason(
                    _R.INVALID_PARAMS,
                    f"A classic CAN frame carries at most 8 data bytes; got {n}",
                    f"catalogue.{op}.data",
                    length=n,
                )
            )
        if params.fd and n not in CAN_FD_LENGTHS:
            out.append(
                reason(
                    _R.INVALID_PARAMS,
                    f"A CAN FD frame carries 0-8, 12, 16, 20, 24, 32, 48 or 64 data bytes; got {n}",
                    f"catalogue.{op}.data",
                    length=n,
                )
            )
    if isinstance(params, SerialWriteParams):
        size = len(params.data.encode("utf-8"))
        if size > MAX_SERIAL_WRITE_BYTES:
            out.append(
                reason(
                    _R.INVALID_PARAMS,
                    f"serial.write data is at most {MAX_SERIAL_WRITE_BYTES} bytes; got {size}",
                    "catalogue.serial.write.data",
                    length=size,
                )
            )
    return out


# ---------------------------------------------------------------------------- CAN rules
@dataclass(frozen=True, slots=True)
class PayloadMatch:
    index: int
    rule: PayloadRule


def can_rule_reasons(
    device: str, op: str, rule: Rule, params: BaseModel, state: BenchState
) -> tuple[PayloadMatch | None, list[Reason]]:
    """ids, extended/fd flags, max_dlc, periodic limits, then payload rules (POL-10)."""
    if not isinstance(params, CanSendParams | CanPeriodicStartParams):
        return None, []
    base = f"devices.{device}.{op}"
    expected = CanSendRule if isinstance(params, CanSendParams) else CanPeriodicStartRule
    if not isinstance(rule, expected):  # pragma: no cover - DeviceRules types rules by op
        return None, [_mismatch(base)]
    assert isinstance(rule, CanSendRule | CanPeriodicStartRule)  # noqa: S101 - narrowing
    out: list[Reason] = []
    if not rule.ids:
        out.append(
            reason(
                _R.NOT_ALLOWED, f"The policy allows no CAN ids for {op} on {device}", f"{base}.ids"
            )
        )
    elif not can_id_in(params.id, rule.ids):
        out.append(
            reason(
                _R.NOT_ALLOWED,
                f"CAN id {can_id(params.id)} is not in the ids the policy allows for "
                f"{op} on {device}",
                f"{base}.ids",
                id=params.id,
            )
        )
    if params.extended and not rule.extended:
        out.append(
            reason(
                _R.NOT_ALLOWED,
                f"The policy does not allow extended CAN ids for {op} on {device}",
                f"{base}.extended",
            )
        )
    if params.fd and not rule.fd:
        out.append(
            reason(
                _R.NOT_ALLOWED,
                f"The policy does not allow CAN FD frames for {op} on {device}",
                f"{base}.fd",
            )
        )
    if isinstance(rule, CanSendRule):
        n, limit = len(params.data), rule.effective_max_dlc
        if n > limit:
            out.append(
                reason(
                    _R.LIMIT_EXCEEDED,
                    f"The {device} frame has {n} data bytes, above the policy maximum of {limit}",
                    f"{base}.max_dlc",
                    requested=n,
                    max=limit,
                )
            )
    if isinstance(rule, CanPeriodicStartRule) and isinstance(params, CanPeriodicStartParams):
        out.extend(_periodic_reasons(device, base, rule, params, state))
    if out or not isinstance(rule, CanSendRule):
        return None, out
    data = bytes(params.data)
    for i, payload in enumerate(rule.payload_rules):
        if payload.id == params.id and data.startswith(bytes(payload.data_prefix)):
            match = PayloadMatch(i, payload)
            if payload.allow is False:
                note = f": {payload.note}" if payload.note else ""
                return match, [
                    reason(
                        _R.NOT_ALLOWED,
                        f"CAN frame {can_id(params.id)} [{params.data}] is forbidden "
                        f"by a payload rule{note}",
                        f"{base}.payload_rules.{i}",
                        id=params.id,
                        data=str(params.data),
                        note=payload.note,
                    )
                ]
            return match, []
    return None, []


def _periodic_reasons(
    device: str,
    base: str,
    rule: CanPeriodicStartRule,
    params: CanPeriodicStartParams,
    state: BenchState,
) -> list[Reason]:
    out: list[Reason] = []
    if params.period_ms < rule.min_period_ms:
        out.append(
            reason(
                _R.LIMIT_EXCEEDED,
                f"{device} period {params.period_ms} ms is below the policy minimum of "
                f"{rule.min_period_ms} ms",
                f"{base}.min_period_ms",
                requested=params.period_ms,
                min=rule.min_period_ms,
            )
        )
    key = f"{device}.periodic_tasks"
    try:
        known, running = state.lookup(key)
    except KeyError:
        known, running = False, None
    if not known or not isinstance(running, int):
        out.append(
            reason(
                _R.UNKNOWN_STATE,
                f"The number of periodic CAN tasks on {device} is unknown, so max_tasks "
                "cannot be checked",
                f"{base}.max_tasks",
                state_keys=[key],
            )
        )
    elif running >= rule.max_tasks:
        out.append(
            reason(
                _R.LIMIT_EXCEEDED,
                f"{device} already runs {running} periodic tasks, the policy maximum of "
                f"{rule.max_tasks}",
                f"{base}.max_tasks",
                running=running,
                max=rule.max_tasks,
            )
        )
    return out

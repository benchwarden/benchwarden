"""Numeric limit and max_step checks. Deny, never clamp (INV-4, ADR-0004).

Limits are inclusive. `max_step` bounds |new - current commanded| and applies only while the
channel output is on; an unknown output state or setpoint is `UNKNOWN_STATE` (INV-10). The
requested value is only ever compared, never changed.
"""

from __future__ import annotations

from types import MappingProxyType
from typing import Any

from pydantic import BaseModel

from benchwarden.config.policy import Policy, PsuSetRule
from benchwarden.core.commands import CanReadParams, PsuSetParams, SerialReadParams
from benchwarden.core.policy.compiled import Rule
from benchwarden.core.policy.decision import Reason, reason
from benchwarden.core.state import BenchState
from benchwarden.errors import ReasonCode

_UNITS: MappingProxyType[str, str] = MappingProxyType(
    {
        "voltage": "V",
        "current_limit": "A",
        "period_ms": "ms",
        "duration_ms": "ms",
        "max_frames": "frames",
        "max_bytes": "bytes",
    }
)


def is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def qty(param: str, value: float) -> str:
    """A value with its unit, e.g. "24.0 V"."""
    unit = _UNITS.get(param)
    return f"{value} {unit}" if unit else f"{value}"


def subject(device: str, params: BaseModel) -> str:
    """How a message names the target: `psu1.ch1` for channel ops, else the device id."""
    channel = getattr(params, "channel", None)
    return f"{device}.{channel}" if isinstance(channel, str) else device


def limit_reasons(device: str, op: str, rule: Rule, params: BaseModel) -> list[Reason]:
    """Inclusive min/max per numeric parameter (POL-3). All violations are reported."""
    out: list[Reason] = []
    who = subject(device, params)
    for name, rng in rule.limits.items():
        # Limit keys are numeric params of the op (checked at load time, POLICY_SPEC §6.1).
        value: float = getattr(params, name)
        base = f"devices.{device}.{op}.limits.{name}"
        if rng.min is not None and value < rng.min:
            out.append(
                reason(
                    ReasonCode.LIMIT_EXCEEDED,
                    f"{who} {name} {qty(name, value)} is below the policy minimum of "
                    f"{qty(name, rng.min)}",
                    f"{base}.min",
                    param=name,
                    requested=value,
                    min=rng.min,
                )
            )
        if rng.max is not None and value > rng.max:
            out.append(
                reason(
                    ReasonCode.LIMIT_EXCEEDED,
                    f"{who} {name} {qty(name, value)} is above the policy maximum of "
                    f"{qty(name, rng.max)}",
                    f"{base}.max",
                    param=name,
                    requested=value,
                    max=rng.max,
                )
            )
    return out


def read_duration_reasons(policy: Policy, op: str, params: BaseModel) -> list[Reason]:
    """`can.read` / `serial.read` are bounded by `limits.max_read_duration`."""
    if not isinstance(params, CanReadParams | SerialReadParams):
        return []
    limit = policy.limits.max_read_duration
    if params.duration_ms <= limit.ms:
        return []
    return [
        reason(
            ReasonCode.LIMIT_EXCEEDED,
            f"{op} duration {params.duration_ms} ms is above the policy maximum of {limit}",
            "limits.max_read_duration",
            param="duration_ms",
            requested=params.duration_ms,
            max_ms=limit.ms,
        )
    ]


def _tolerance(step: float) -> float:
    # Float slack for differences such as 12.3 - 6.3 = 6.000000000000001. Comparison only.
    return 1e-9 * max(1.0, step)


def step_reasons(device: str, rule: Rule, params: BaseModel, state: BenchState) -> list[Reason]:
    """`max_step` while the output is on (POL-4). Unknown output or setpoint → UNKNOWN_STATE."""
    if not isinstance(rule, PsuSetRule) or not isinstance(params, PsuSetParams):
        return []
    out: list[Reason] = []
    ch = params.channel
    prefix = f"{device}.{ch}"
    for name, step in rule.max_step.items():
        rule_id = f"devices.{device}.psu.set.max_step.{name}"
        output_key = f"{prefix}.output"
        known, on = _lookup(state, output_key)
        if not known:
            out.append(
                reason(
                    ReasonCode.UNKNOWN_STATE,
                    f"The {prefix} output state is unknown, so the {name} max_step of "
                    f"{qty(name, step)} cannot be checked",
                    rule_id,
                    state_keys=[output_key],
                    hint="Switching the output off is always allowed and makes it known again",
                )
            )
            continue
        if on is not True:
            continue  # setpoint changes with the output off are free within the limits
        value_key = f"{prefix}.{name}"
        known, current = _lookup(state, value_key)
        if not known or not is_number(current):
            out.append(
                reason(
                    ReasonCode.UNKNOWN_STATE,
                    f"The {prefix} {name} setpoint is unknown, so the max_step of "
                    f"{qty(name, step)} cannot be checked",
                    rule_id,
                    state_keys=[value_key],
                    hint="Switch the output off, set the value, then switch it on again",
                )
            )
            continue
        requested = getattr(params, name)
        if abs(requested - current) - step > _tolerance(step):
            out.append(
                reason(
                    ReasonCode.STEP_EXCEEDED,
                    f"{prefix} {name} change from {qty(name, current)} to "
                    f"{qty(name, requested)} is larger than the policy max_step of "
                    f"{qty(name, step)} while the output is on",
                    rule_id,
                    param=name,
                    current=current,
                    requested=requested,
                    max_step=step,
                    hint="Change it in smaller steps, or switch the output off first",
                )
            )
    return out


def _lookup(state: BenchState, key: str) -> tuple[bool, Any]:
    try:
        return state.lookup(key)
    except KeyError:
        return False, None

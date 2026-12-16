"""Identity pinning and native-protection programming/verification (DRV-7, DRV-8, ADR-0016).

Helpers the executor runs (through the device worker) before a device is used for actuation
(ARCHITECTURE §8.5, §8.6). They never raise for an expected failure; they return a result that
says why, so the caller can disable the device (DEVICE_DISABLED) and audit the reason.

- `check_identity`: query the identity and match it against `expect_identity` with `re.search`.
  No pin configured -> ok (the identity is still reported, e.g. by `doctor`).
- `protection_targets`: OVP = policy maximum voltage + `ovp_margin_v`; OCP = policy maximum
  current + `ocp_margin_a`, where the instrument can do OCP.
- `program_protection`: program and switch on, read back, compare the levels within the
  profile's tolerances and require the protection to be on (ADR-0039).
- `verify_protection`: read back and compare only (re-verification after errors and every
  `reverify_interval`).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from benchwarden.config.bench import NativeProtection
from benchwarden.config.profile import NativeProtectionCaps
from benchwarden.drivers.base import Driver, PowerSupply, Protection
from benchwarden.errors import ExecutionError


@dataclass(frozen=True, slots=True)
class IdentityCheck:
    ok: bool
    identity: str | None
    reason: str | None = None


def check_identity(driver: Driver, expect: str | None, *, timeout: float) -> IdentityCheck:
    """Query the device identity and compare it with the pin. Side effect: one identity query."""
    try:
        identity = driver.identity(timeout=timeout)
    except ExecutionError as exc:
        return IdentityCheck(False, None, f"the identity query failed ({exc.message})")
    if expect is None or re.search(expect, identity):
        return IdentityCheck(True, identity)
    return IdentityCheck(
        False,
        identity,
        f"identity {identity!r} does not match expect_identity {expect!r}",
    )


@dataclass(frozen=True, slots=True)
class ProtectionTargets:
    ovp: float | None
    ocp: float | None


def protection_targets(
    max_voltage: float | None,
    max_current: float | None,
    margins: NativeProtection,
    caps: NativeProtectionCaps,
) -> ProtectionTargets:
    """The OVP/OCP levels to program for a channel's policy maxima (None = don't program)."""
    ovp = (
        round(max_voltage + margins.ovp_margin_v, 4)
        if caps.ovp and max_voltage is not None
        else None
    )
    ocp = (
        round(max_current + margins.ocp_margin_a, 4)
        if caps.ocp and max_current is not None
        else None
    )
    return ProtectionTargets(ovp, ocp)


@dataclass(frozen=True, slots=True)
class ProtectionCheck:
    ok: bool
    targets: ProtectionTargets
    readback: Protection | None
    reason: str | None = None


def _compare(
    targets: ProtectionTargets, readback: Protection, caps: NativeProtectionCaps
) -> str | None:
    pairs = (
        ("OVP", "V", targets.ovp, readback.ovp, readback.ovp_enabled, caps.readback_tolerance_v),
        ("OCP", "A", targets.ocp, readback.ocp, readback.ocp_enabled, caps.readback_tolerance_a),
    )
    for name, unit, want, got, enabled, tolerance in pairs:
        if want is None:
            continue
        if got is None:
            return f"{name} read-back is missing (expected {want:g} {unit})"
        if abs(got - want) > tolerance + 1e-9:
            return (
                f"{name} read back as {got:g} {unit}, expected {want:g} {unit} "
                f"(tolerance {tolerance:g} {unit})"
            )
        # The right level protects nothing while the protection is off (ADR-0039).
        if enabled is None:
            return f"whether {name} is switched on was not reported"
        if not enabled:
            return f"{name} is set to {got:g} {unit} but switched off on the instrument"
    return None


def verify_protection(
    psu: PowerSupply,
    channel: str,
    targets: ProtectionTargets,
    caps: NativeProtectionCaps,
    *,
    timeout: float,
) -> ProtectionCheck:
    """Read the protection back: the levels match the targets and it is switched on. Read-only."""
    try:
        readback = psu.get_protection(channel, timeout=timeout)
    except ExecutionError as exc:
        return ProtectionCheck(False, targets, None, f"reading protection failed ({exc.message})")
    problem = _compare(targets, readback, caps)
    return ProtectionCheck(problem is None, targets, readback, problem)


def program_protection(
    psu: PowerSupply,
    channel: str,
    targets: ProtectionTargets,
    caps: NativeProtectionCaps,
    *,
    timeout: float,
) -> ProtectionCheck:
    """Program OVP/OCP and switch them on, then verify by read-back. Side effect: writes both."""
    if targets.ovp is None and targets.ocp is None:
        return ProtectionCheck(False, targets, None, "there is no protection level to program")
    try:
        psu.set_protection(channel, ovp=targets.ovp, ocp=targets.ocp, timeout=timeout)
    except ExecutionError as exc:
        reason = f"programming protection failed ({exc.message})"
        return ProtectionCheck(False, targets, None, reason)
    return verify_protection(psu, channel, targets, caps, timeout=timeout)

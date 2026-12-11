"""Interlock evaluation with three-valued logic on the projected state (POLICY_SPEC §6.3).

A condition is True, False or None (unknown). A condition on an unknown key is unknown, and so
is a comparison whose types do not fit (never a silent pass).
- `forbid {all}` is violated unless `all` is definitely False.
- `require {when, then}` is violated if `when` is True or unknown and `then` is False or unknown.
- A definite violation is `INTERLOCK`; one that depends on unknown values is `UNKNOWN_STATE`.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from benchwarden.config.policy import Condition, Interlock
from benchwarden.core.state import BenchState
from benchwarden.errors import ReasonCode

Tri = bool | None


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _equal(a: Any, b: Any) -> bool:
    # bool is an int subclass in Python; a bool only ever equals a bool here.
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    return bool(a == b)


def condition_value(cond: Condition, state: BenchState) -> Tri:
    """Evaluate one condition: True, False, or None if the key is unknown or types mismatch."""
    try:
        known, value = state.lookup(cond.state)
    except KeyError:
        return None
    if not known:
        return None
    op, ref = cond.comparison
    if op == "eq":
        return _equal(value, ref)
    if op == "ne":
        return not _equal(value, ref)
    if op == "in":
        return any(_equal(value, r) for r in ref)
    if not (_is_number(value) and _is_number(ref)):
        return None
    a, b = float(value), float(ref)  # type: ignore[arg-type]  # _is_number checked int | float
    if op == "lt":
        return a < b
    if op == "le":
        return a <= b
    if op == "gt":
        return a > b
    return a >= b  # "ge"


def all_of(values: Iterable[Tri]) -> Tri:
    """Three-valued AND: False if any is False, True if all are True, else None."""
    result: Tri = True
    for v in values:
        if v is False:
            return False
        if v is None:
            result = None
    return result


@dataclass(frozen=True, slots=True)
class InterlockViolation:
    """An interlock the projected state would violate."""

    interlock: Interlock
    code: ReasonCode  # INTERLOCK (definite) or UNKNOWN_STATE (depends on unknown values)
    unknown_keys: tuple[str, ...]  # keys whose state is unknown (not type mismatches)
    conditions: tuple[dict[str, Any], ...]  # each {state, op, value, actual, holds}


def _key_unknown(state: BenchState, key: str) -> bool:
    try:
        return not state.lookup(key)[0]
    except KeyError:
        return True


def _describe(conds: Sequence[Condition], values: Sequence[Tri], state: BenchState) -> Any:
    out = []
    for cond, v in zip(conds, values, strict=True):
        op, ref = cond.comparison
        actual: Any = None
        if v is not None:
            actual = state.lookup(cond.state)[1]
        out.append({"state": cond.state, "op": op, "value": ref, "actual": actual, "holds": v})
    return tuple(out)


def check_interlocks(
    interlocks: Iterable[Interlock], state: BenchState
) -> list[InterlockViolation]:
    """Every interlock `state` violates, in policy order."""
    found: list[InterlockViolation] = []
    for lock in interlocks:
        conds = lock.conditions()
        values = [condition_value(c, state) for c in conds]
        if lock.forbid is not None:
            result = all_of(values)
            violated, definite = result is not False, result is True
        else:
            assert lock.require is not None  # noqa: S101 - an interlock is forbid or require
            n_when = len(lock.require.when)
            when, then = all_of(values[:n_when]), all_of(values[n_when:])
            violated = when is not False and then is not True
            definite = when is True and then is False
        if violated:
            unknown = tuple(
                c.state
                for c, v in zip(conds, values, strict=True)
                if v is None and _key_unknown(state, c.state)
            )
            code = ReasonCode.INTERLOCK if definite else ReasonCode.UNKNOWN_STATE
            found.append(InterlockViolation(lock, code, unknown, _describe(conds, values, state)))
    return found

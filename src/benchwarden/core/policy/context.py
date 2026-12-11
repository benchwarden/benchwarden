"""Inputs of an evaluation besides the command, state and policy (ARCHITECTURE §7).

Everything the engine must know about runtime conditions arrives here as immutable values, so
the engine stays pure: the safety state, disabled devices, the control lock, the run, a resolved
approval and the time to evaluate time windows at.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Literal

from benchwarden.config.policy import Mode, PrincipalKind, Role


class EvalMode(StrEnum):
    """What the evaluation is for (POL-15)."""

    EXECUTE = "execute"  # a command about to run: rate-limit tokens are taken (not committed)
    CHECK = "check"  # policy_check: same checks, no token is taken
    PREFLIGHT = "preflight"  # plan preflight: runtime gates, lock and rate limits are skipped


class SafetyState(StrEnum):
    """Bench safety state machine (ARCHITECTURE §8.1)."""

    BOOTING = "BOOTING"
    NORMAL = "NORMAL"
    SAFING = "SAFING"
    LATCHED = "LATCHED"
    SAFE_STATE_FAILED = "SAFE_STATE_FAILED"


@dataclass(frozen=True, slots=True)
class Principal:
    """An authenticated identity. The engine takes its role from the current policy."""

    name: str
    kind: PrincipalKind
    role: Role


@dataclass(frozen=True, slots=True)
class RunContext:
    """The run a command belongs to. `plan_approved`: a plan approval covers its steps."""

    run_id: str
    unattended: bool
    plan_approved: bool = False


@dataclass(frozen=True, slots=True)
class ResolvedApproval:
    """An approval reference already checked by the executor via ApprovalService.

    `valid` means approved, unused, unexpired and bound to this request hash (or plan) and
    principal. Otherwise `problem` says why, as a clause: "it has expired".
    """

    approval_id: str
    valid: bool
    problem: str | None = None
    kind: Literal["command", "plan"] = "command"


@dataclass(frozen=True, slots=True)
class EvalContext:
    """Runtime inputs. The defaults describe an idle bench in NORMAL state."""

    eval_mode: EvalMode = EvalMode.EXECUTE
    mode: Mode | None = None  # runtime mode set by an admin; None = policy.mode
    safety_state: SafetyState = SafetyState.NORMAL
    disabled_devices: frozenset[str] = frozenset()
    lock_holder: str | None = None  # "session:<id>" or "run:<id>"
    requester: str | None = None  # who would hold the lock for this command
    run: RunContext | None = None
    approval: ResolvedApproval | None = None
    at: datetime | None = None  # time for windows (preflight: planned start); None = clock
    # run.start only: rule ids of expanded plan steps that need approval (from preflight).
    plan_approval_rules: tuple[str, ...] = ()

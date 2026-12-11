"""Mode (observe/assisted/autonomous) and role rules (POLICY_SPEC §6.2, §7.3).

Roles: observers may read; operators may read and actuate; admins act through the admin API
and may read here but never actuate (ADR-0014). The role always comes from the *current*
policy, so a demotion takes effect at the next command.
"""

from __future__ import annotations

from benchwarden.config.policy import Mode
from benchwarden.core.policy.compiled import CompiledPolicy
from benchwarden.core.policy.context import EvalContext, Principal
from benchwarden.core.policy.decision import Reason, reason
from benchwarden.errors import ReasonCode


def effective_mode(policy: CompiledPolicy, context: EvalContext) -> Mode:
    """The runtime mode set by an admin, else the policy's mode."""
    return context.mode or policy.policy.mode


def role_reasons(
    policy: CompiledPolicy, principal: Principal, op: str, actuation: bool
) -> list[Reason]:
    name = principal.name
    entry = policy.policy.principals.get(name)
    if entry is None:
        return [
            reason(
                ReasonCode.ROLE_FORBIDS,
                f"Principal {name} is not declared in the policy",
                f"principals.{name}",
                principal=name,
            )
        ]
    if not actuation or entry.role == "operator":
        return []
    if entry.role == "observer":
        message = f"Principal {name} has role observer, which may not run {op}"
    else:
        message = (
            f"Principal {name} has role admin, which acts through the admin API and may not "
            f"run {op}"
        )
    return [
        reason(
            ReasonCode.ROLE_FORBIDS,
            message,
            f"principals.{name}.role",
            principal=name,
            role=entry.role,
            op=op,
        )
    ]


def mode_reasons(mode: Mode, op: str, actuation: bool) -> list[Reason]:
    if mode != "observe" or not actuation:
        return []
    if op == "run.start":
        message = "The bench is in observe mode, which does not allow starting runs"
    else:
        message = f"The bench is in observe mode, which allows reads only, not {op}"
    return [
        reason(
            ReasonCode.MODE_FORBIDS,
            message,
            "mode",
            mode=mode,
            op=op,
            hint="An admin can change the mode with: benchwarden mode set assisted",
        )
    ]

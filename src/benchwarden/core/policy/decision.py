"""Decision and Reason value objects (POLICY_SPEC §7.2), plus the engine's Evaluation wrapper."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from benchwarden.core.commands import Energy
from benchwarden.core.policy.ratelimit import Bucket, RateKey
from benchwarden.errors import ReasonCode


class Outcome(StrEnum):
    ALLOW = "allow"
    DENY = "deny"
    APPROVAL_REQUIRED = "approval_required"


@dataclass(frozen=True, slots=True)
class Reason:
    """Why a command was denied or needs approval (POL-14, NFR-USE-2).

    `message` is one human sentence; `rule_id` is a dotted path into policy.yaml, or into the
    bench (`bench.*`), the operation catalogue (`catalogue.*`) or runtime state (`runtime.*`)
    for reasons that have no policy rule (ADR-0010, ADR-0014). `details` carries the requested
    value, the limit and the state keys involved.
    """

    code: ReasonCode
    message: str
    rule_id: str
    details: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "details", MappingProxyType(dict(self.details)))

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code.value,
            "message": self.message,
            "rule_id": self.rule_id,
            "details": dict(self.details),
        }


def reason(code: ReasonCode, message: str, rule_id: str, **details: Any) -> Reason:
    """Shorthand used by the evaluation steps."""
    return Reason(code, message, rule_id, details)


def format_utc(at: datetime) -> str:
    """ISO 8601 with microseconds and a `Z` suffix, as in POLICY_SPEC §7.2."""
    return at.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


@dataclass(frozen=True, slots=True)
class Decision:
    """The engine's verdict on one command."""

    outcome: Outcome
    reasons: tuple[Reason, ...]
    policy_hash: str
    evaluated_at: datetime

    @property
    def allowed(self) -> bool:
        return self.outcome is Outcome.ALLOW

    def to_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome.value,
            "reasons": [r.to_dict() for r in self.reasons],
            "policy_hash": self.policy_hash,
            "evaluated_at": format_utc(self.evaluated_at),
        }


@dataclass(frozen=True, slots=True)
class Evaluation:
    """A decision plus what the caller needs to apply it.

    - `rate_update`: the bucket to store if the decision is applied. Set only for an `allow` in
      execute mode; the executor commits it (ARCHITECTURE §6).
    - `would_need_approval`: the command needs a human approval under the current policy,
      whether or not one was supplied (MCP `policy_check`).
    - `energy`: the energizing classification, once params were valid.
    """

    decision: Decision
    rate_update: tuple[RateKey, Bucket] | None = None
    would_need_approval: bool = False
    energy: Energy | None = None

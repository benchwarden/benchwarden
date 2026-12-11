"""Deterministic case classification and failure signatures (ARCHITECTURE §10.4, RUN-9).

Step failures map to:

| Cause | Case status | Classification |
|---|---|---|
| an expectation or assertion did not hold | `failed` | `assertion` |
| the step was denied at execution (any policy reason) | `error` | `policy_denied` |
| a driver/action timeout or the step's own timeout | `error` | `timeout` |
| any other driver, device or action error | `error` | `infrastructure` |

A case that failed and then passed on a retry is `flaky`. The signature of a failure is
`sha1(case_id | failing step id | error code or assertion kind | coarse observed value)`;
numbers are rounded to two significant digits so tiny measurement noise groups together.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from benchwarden.core.runs.model import CaseStatus, Classification
from benchwarden.errors import ReasonCode

TIMEOUT_CODES = frozenset({"DRIVER_TIMEOUT", "ACTION_TIMEOUT", "STEP_TIMEOUT"})
POLICY_CODES = frozenset(c.value for c in ReasonCode) - {"AUDIT_UNAVAILABLE"}


@dataclass(frozen=True, slots=True)
class AttemptOutcome:
    """How one attempt of a case ended. `kind` is None for a pass."""

    passed: bool
    classification: Classification | None = None
    step_id: str | None = None
    code: str | None = None  # error code, or the assertion/expectation kind
    observed: Any = None
    message: str | None = None


def classify_error(code: str | None) -> Classification:
    """The classification of a step that could not be executed."""
    if code in TIMEOUT_CODES:
        return Classification.TIMEOUT
    if code in POLICY_CODES or code == "APPROVAL_REQUIRED":
        return Classification.POLICY_DENIED
    return Classification.INFRASTRUCTURE


def coarse(value: Any) -> str:
    """A coarse, stable form of an observed value for signatures."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, int | float):
        if value == 0 or not math.isfinite(value):
            return str(value)
        digits = 1 - math.floor(math.log10(abs(value)))
        return f"{round(value, digits):g}"
    return str(value)[:32]


def signature(case_id: str, step_id: str | None, code: str | None, observed: Any) -> str:
    text = "|".join([case_id, step_id or "", code or "", coarse(observed)])
    return hashlib.sha1(text.encode("utf-8"), usedforsecurity=False).hexdigest()


def case_result(
    case_id: str, attempts: Sequence[AttemptOutcome]
) -> tuple[CaseStatus, Classification | None, str | None]:
    """(status, classification, signature) of a case from its attempts, in order."""
    if not attempts:
        return CaseStatus.SKIPPED, None, None
    last = attempts[-1]
    if last.passed:
        return (CaseStatus.FLAKY if len(attempts) > 1 else CaseStatus.PASSED), None, None
    sig = signature(case_id, last.step_id, last.code, last.observed)
    if last.classification is Classification.ASSERTION:
        return CaseStatus.FAILED, Classification.ASSERTION, sig
    return CaseStatus.ERROR, last.classification or Classification.INFRASTRUCTURE, sig

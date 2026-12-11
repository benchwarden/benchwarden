"""Table-driven engine tests: one scenario per evaluation step and reason code (POL-2).

Also covers modes (POL-7), approvals (POL-8), CAN (POL-10), actions (POL-11), roles (POL-12),
unattended (POL-13), limits (POL-3), max_step (POL-4) and interlocks (POL-6).
"""

from __future__ import annotations

import pytest

from benchwarden.core.policy import Outcome
from benchwarden.errors import ReasonCode
from tests.unit.policy.cases import CASES, Case
from tests.unit.policy.helpers import run


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.name)
def test_case(case: Case) -> None:
    result = run(
        case.op,
        case.device,
        case.params,
        state=case.state,
        who=case.who,
        ctx=case.ctx,
        policy=case.policy,
        rate=case.rate,
        at=case.at,
    )
    decision = result.decision
    got = tuple((r.code.value, r.rule_id) for r in decision.reasons)
    assert (decision.outcome.value, got) == (case.expect, case.reasons)


def test_every_reason_code_is_exercised() -> None:
    exercised = {code for case in CASES for code, _ in case.reasons}
    # AUDIT_UNAVAILABLE is decided by the executor (audit write fails), not by the engine.
    assert exercised == {c.value for c in ReasonCode} - {"AUDIT_UNAVAILABLE"}


def test_every_outcome_is_exercised() -> None:
    assert {c.expect for c in CASES} == {o.value for o in Outcome}

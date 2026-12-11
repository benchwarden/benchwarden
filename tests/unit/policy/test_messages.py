"""Reason message snapshots and reason shape for every engine scenario (POL-14, NFR-USE-2).

Regenerate after a deliberate wording change with
`BW_UPDATE_SNAPSHOTS=1 uv run pytest tests/unit/policy/test_messages.py` and review the diff.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from benchwarden.config.canonical import canonical_json
from benchwarden.core.policy import Outcome
from tests.unit.policy.cases import CASES, Case
from tests.unit.policy.helpers import psu_set, run

SNAPSHOT = Path(__file__).resolve().parents[2] / "fixtures" / "policy" / "messages.json"


def _render(case: Case) -> dict[str, Any]:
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
    return {
        "outcome": result.decision.outcome.value,
        "reasons": [r.to_dict() for r in result.decision.reasons],
    }


def _all() -> dict[str, Any]:
    return {case.name: _render(case) for case in CASES}


def test_message_snapshot() -> None:
    rendered = _all()
    text = json.dumps(rendered, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    if os.environ.get("BW_UPDATE_SNAPSHOTS"):
        SNAPSHOT.parent.mkdir(parents=True, exist_ok=True)
        SNAPSHOT.write_text(text, encoding="utf-8")
    assert SNAPSHOT.read_text(encoding="utf-8") == text


@pytest.mark.parametrize("case", [c for c in CASES if c.reasons], ids=lambda c: c.name)
def test_reason_shape(case: Case) -> None:
    for r in _render(case)["reasons"]:
        message = r["message"]
        assert message and "\n" not in message, message
        assert not message.endswith("."), message  # one sentence, spec style (POLICY_SPEC §7.2)
        assert len(message) <= 200, message
        assert r["rule_id"] and " " not in r["rule_id"]
        # Details are recorded in the audit, so they must be canonical-JSON safe.
        canonical_json(r["details"])


def test_spec_example_limit_message() -> None:
    """The exact denial shown in POLICY_SPEC §7.2 and MCP_INTERFACE §1.2."""
    decision = run("psu.set", "psu1", psu_set(24.0)).decision
    assert decision.outcome is Outcome.DENY
    assert [r.to_dict() for r in decision.reasons] == [
        {
            "code": "LIMIT_EXCEEDED",
            "message": "psu1.ch1 voltage 24.0 V is above the policy maximum of 14.5 V",
            "rule_id": "devices.psu1.psu.set.limits.voltage.max",
            "details": {"param": "voltage", "requested": 24.0, "max": 14.5},
        }
    ]

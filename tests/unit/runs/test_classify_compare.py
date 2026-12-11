"""Classification, signatures (RUN-9) and run comparison (RUN-13)."""

from __future__ import annotations

from benchwarden.core.runs.classify import (
    AttemptOutcome,
    case_result,
    classify_error,
    coarse,
    signature,
)
from benchwarden.core.runs.compare import compare
from benchwarden.core.runs.model import CaseStatus, Classification

A = Classification.ASSERTION


def test_error_classification() -> None:
    assert classify_error("DRIVER_TIMEOUT") is Classification.TIMEOUT
    assert classify_error("ACTION_TIMEOUT") is Classification.TIMEOUT
    assert classify_error("STEP_TIMEOUT") is Classification.TIMEOUT
    assert classify_error("LIMIT_EXCEEDED") is Classification.POLICY_DENIED
    assert classify_error("APPROVAL_REQUIRED") is Classification.POLICY_DENIED
    assert classify_error("DEVICE_FAULT") is Classification.INFRASTRUCTURE
    assert classify_error(None) is Classification.INFRASTRUCTURE


def test_coarse_values() -> None:
    assert coarse(0.4567) == "0.46" and coarse(0.4512) == "0.45"
    assert coarse(1234) == "1200" and coarse(0) == "0" and coarse(float("inf")) == "inf"
    assert coarse(True) == "true" and coarse(None) == "" and coarse("x" * 40) == "x" * 32


def test_signatures_group_near_values() -> None:
    a = signature("startup", "heartbeat", "can.expect", 0)
    assert a == signature("startup", "heartbeat", "can.expect", 0)
    assert signature("startup", "idle", "assert:lt", 0.611) == signature(
        "startup", "idle", "assert:lt", 0.6149
    )
    assert a != signature("startup", "heartbeat", "can.expect", 1)
    assert a != signature("other", "heartbeat", "can.expect", 0)
    assert len(a) == 40


def test_case_results() -> None:
    ok = AttemptOutcome(True)
    bad = AttemptOutcome(False, A, "heartbeat", "can.expect", 0, "no frame")
    infra = AttemptOutcome(False, Classification.INFRASTRUCTURE, "set", "DEVICE_FAULT")
    assert case_result("c", []) == (CaseStatus.SKIPPED, None, None)
    assert case_result("c", [ok]) == (CaseStatus.PASSED, None, None)
    assert case_result("c", [bad, ok]) == (CaseStatus.FLAKY, None, None)
    status, cls, sig = case_result("c", [bad, bad])
    assert (status, cls) == (CaseStatus.FAILED, A) and sig == signature(
        "c", "heartbeat", "can.expect", 0
    )
    assert case_result("c", [infra])[:2] == (CaseStatus.ERROR, Classification.INFRASTRUCTURE)
    unknown = AttemptOutcome(False, None, "x", "Y")
    assert case_result("c", [unknown])[:2] == (CaseStatus.ERROR, Classification.INFRASTRUCTURE)


def test_compare() -> None:
    current = {"a#1": "failed", "b#1": "passed", "c#1": "flaky", "d#1": "error", "e#1": "passed"}
    baseline = {
        "a#1": "passed",
        "b#1": "failed",
        "c#1": "passed",
        "d#1": "failed",
        "gone#1": "failed",
    }
    out = compare(
        current, baseline, {"firmware": "4.2.1", "sn": "1"}, {"firmware": "4.2.0", "sn": "1"}
    )
    assert out["new_failures"] == ["a#1"]
    assert out["fixed"] == ["b#1"]  # "gone#1" is not in the current run
    assert out["still_failing"] == ["d#1"]
    assert out["new_flaky"] == ["c#1"]
    assert out["dut_diff"] == {"firmware": {"baseline": "4.2.0", "current": "4.2.1"}}

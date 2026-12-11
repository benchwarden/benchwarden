"""Error and reason code taxonomy (ARCHITECTURE §15)."""

from __future__ import annotations

from benchwarden.errors import BenchWardenError, ExecCode, ExecutionError, ReasonCode

SPEC_REASON_CODES = [
    "NOT_ALLOWED",
    "UNKNOWN_DEVICE",
    "UNKNOWN_OPERATION",
    "INVALID_PARAMS",
    "LIMIT_EXCEEDED",
    "STEP_EXCEEDED",
    "RATE_LIMITED",
    "INTERLOCK",
    "UNKNOWN_STATE",
    "MODE_FORBIDS",
    "ROLE_FORBIDS",
    "OUTSIDE_TIME_WINDOW",
    "UNATTENDED_FORBIDDEN",
    "APPROVAL_REQUIRED",
    "APPROVAL_INVALID",
    "LATCHED",
    "SAFING_IN_PROGRESS",
    "LOCKED_BY_OTHER",
    "DEVICE_DISABLED",
    "AUDIT_UNAVAILABLE",
]

SPEC_EXEC_CODES = [
    "DRIVER_TIMEOUT",
    "DRIVER_IO_ERROR",
    "DRIVER_PROTOCOL_ERROR",
    "DEVICE_FAULT",
    "ACTION_FAILED",
    "ACTION_TIMEOUT",
    "CANCELLED",
    "INTERNAL_ERROR",
]


def test_reason_codes_match_spec() -> None:
    assert [c.value for c in ReasonCode] == SPEC_REASON_CODES


def test_exec_codes_match_spec() -> None:
    assert [c.value for c in ExecCode] == SPEC_EXEC_CODES


def test_error_carries_code_message_and_hint() -> None:
    err = ExecutionError(ExecCode.DRIVER_TIMEOUT, "psu1 did not answer within 2 s", hint="Check")
    assert isinstance(err, BenchWardenError)
    assert err.code is ExecCode.DRIVER_TIMEOUT
    assert err.message == "psu1 did not answer within 2 s"
    assert err.hint == "Check"
    assert str(err) == "DRIVER_TIMEOUT: psu1 did not answer within 2 s"


def test_error_without_hint() -> None:
    err = BenchWardenError(ReasonCode.AUDIT_UNAVAILABLE, "audit write failed")
    assert err.hint is None

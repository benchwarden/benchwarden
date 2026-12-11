"""Error taxonomy: decision reason codes and execution error codes (ARCHITECTURE §15)."""

from __future__ import annotations

from enum import StrEnum


class ReasonCode(StrEnum):
    """Why a command was denied or needs approval. Carried in every decision reason."""

    NOT_ALLOWED = "NOT_ALLOWED"
    UNKNOWN_DEVICE = "UNKNOWN_DEVICE"
    UNKNOWN_OPERATION = "UNKNOWN_OPERATION"
    INVALID_PARAMS = "INVALID_PARAMS"
    LIMIT_EXCEEDED = "LIMIT_EXCEEDED"
    STEP_EXCEEDED = "STEP_EXCEEDED"
    RATE_LIMITED = "RATE_LIMITED"
    INTERLOCK = "INTERLOCK"
    UNKNOWN_STATE = "UNKNOWN_STATE"
    MODE_FORBIDS = "MODE_FORBIDS"
    ROLE_FORBIDS = "ROLE_FORBIDS"
    OUTSIDE_TIME_WINDOW = "OUTSIDE_TIME_WINDOW"
    UNATTENDED_FORBIDDEN = "UNATTENDED_FORBIDDEN"
    APPROVAL_REQUIRED = "APPROVAL_REQUIRED"
    APPROVAL_INVALID = "APPROVAL_INVALID"
    LATCHED = "LATCHED"
    SAFING_IN_PROGRESS = "SAFING_IN_PROGRESS"
    LOCKED_BY_OTHER = "LOCKED_BY_OTHER"
    DEVICE_DISABLED = "DEVICE_DISABLED"
    AUDIT_UNAVAILABLE = "AUDIT_UNAVAILABLE"


class ExecCode(StrEnum):
    """How an allowed command failed while executing."""

    DRIVER_TIMEOUT = "DRIVER_TIMEOUT"
    DRIVER_IO_ERROR = "DRIVER_IO_ERROR"
    DRIVER_PROTOCOL_ERROR = "DRIVER_PROTOCOL_ERROR"
    DEVICE_FAULT = "DEVICE_FAULT"
    ACTION_FAILED = "ACTION_FAILED"
    ACTION_TIMEOUT = "ACTION_TIMEOUT"
    CANCELLED = "CANCELLED"
    INTERNAL_ERROR = "INTERNAL_ERROR"


class BenchWardenError(Exception):
    """Base error: a taxonomy code, one-sentence message and an optional fix hint."""

    def __init__(self, code: ReasonCode | ExecCode, message: str, *, hint: str | None = None):
        super().__init__(f"{code.value}: {message}")
        self.code = code
        self.message = message
        self.hint = hint


class ExecutionError(BenchWardenError):
    """An allowed command failed in a driver, worker or action (execution error codes)."""

    def __init__(self, code: ExecCode, message: str, *, hint: str | None = None):
        super().__init__(code, message, hint=hint)
        self.code: ExecCode = code


class AuditUnavailable(BenchWardenError):
    """The audit log can't be written (I/O error, locked by another process, broken writer).

    Fail closed: the executor turns this into a deny with `AUDIT_UNAVAILABLE`, then safe-state and
    latch (INV-2). Safe-state itself never waits for the audit (INV-8).
    """

    def __init__(self, message: str, *, hint: str | None = None):
        super().__init__(ReasonCode.AUDIT_UNAVAILABLE, message, hint=hint)


class StoreError(BenchWardenError):
    """The SQLite state store failed (unreadable, newer schema, I/O error)."""

    def __init__(self, message: str, *, hint: str | None = None):
        super().__init__(ExecCode.INTERNAL_ERROR, message, hint=hint)


class StoreConflict(StoreError):
    """A row with the same key already exists (e.g. an id collision: draw a new id)."""


class ArtifactError(BenchWardenError):
    """An artifact path or read request was rejected (outside the allowed roots, bad range)."""

    def __init__(self, message: str, *, hint: str | None = None):
        super().__init__(ReasonCode.INVALID_PARAMS, message, hint=hint)


class ArtifactNotFound(ArtifactError):
    """The artifact path is allowed but no such file exists."""

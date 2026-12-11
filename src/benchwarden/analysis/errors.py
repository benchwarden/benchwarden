"""Errors of the analysis package. Self-contained: callers map them to their own taxonomy.

Every problem with an input raises one of these (never `csv.Error`, `struct.error`,
`zlib.error`, `ExpatError`, `UnicodeDecodeError` or a bare `ValueError` from a
parser), so a caller such as
a browser worker can catch `AnalysisError` alone and show `message` and `hint`.
"""

from __future__ import annotations


class AnalysisError(ValueError):
    """A trace or DBC could not be analysed. `message` is one sentence; `hint` says what to do."""

    def __init__(self, message: str, *, hint: str | None = None) -> None:
        super().__init__(message if hint is None else f"{message} Hint: {hint}")
        self.message = message
        self.hint = hint


class TraceFormatError(AnalysisError):
    """The input is not a readable trace in the given format, or it exceeds a limit."""


class DbcError(AnalysisError):
    """The DBC can't be loaded: a syntax error, an unsupported construct or a limit."""


class TestLogError(AnalysisError):
    """The test log can't be read: not JUnit XML or the text grammar, a DTD, or a limit."""

    __test__ = False  # not a pytest class, whatever its name


class AnalysisCancelled(AnalysisError):
    """The `progress` callback returned False: the caller cancelled the analysis."""

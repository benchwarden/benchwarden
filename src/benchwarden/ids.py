"""Identifier generation for sessions, approvals, runs, actions and tokens (ses_, apr_, run_ ...).

An id is a kind prefix, an underscore and 8 lowercase hex digits, like `apr_7f3a2c1e` (the
MCP_INTERFACE §1.2 example). Ids are short because humans type them
(`benchwarden approvals approve apr_7f3a2c1e`). 32 random bits can collide, so the store's primary
keys catch a duplicate and the caller draws a new id. The randomness source is injected, so tests
are deterministic.
"""

from __future__ import annotations

import re
import secrets
from collections.abc import Callable
from enum import StrEnum

_RANDOM_BYTES = 4


class IdKind(StrEnum):
    """Entity kinds and their id prefixes."""

    SESSION = "ses"
    APPROVAL = "apr"
    RUN = "run"
    ACTION = "act"
    TOKEN = "tok"  # noqa: S105 - the id prefix of a token record, never the secret itself


_PATTERNS = {kind: re.compile(rf"{kind.value}_[0-9a-f]{{{2 * _RANDOM_BYTES}}}") for kind in IdKind}


def is_id(kind: IdKind, value: str) -> bool:
    """True if `value` is a well-formed id of `kind`."""
    return _PATTERNS[kind].fullmatch(value) is not None


class IdFactory:
    """Makes new ids. No side effects beyond reading the randomness source."""

    def __init__(self, random_bytes: Callable[[int], bytes] = secrets.token_bytes) -> None:
        self._random_bytes = random_bytes

    def new(self, kind: IdKind) -> str:
        raw = self._random_bytes(_RANDOM_BYTES)
        if len(raw) != _RANDOM_BYTES:
            raise ValueError(f"the id randomness source must return {_RANDOM_BYTES} bytes")
        return f"{kind.value}_{raw.hex()}"

    def session(self) -> str:
        return self.new(IdKind.SESSION)

    def approval(self) -> str:
        return self.new(IdKind.APPROVAL)

    def run(self) -> str:
        return self.new(IdKind.RUN)

    def action(self) -> str:
        return self.new(IdKind.ACTION)

    def token(self) -> str:
        return self.new(IdKind.TOKEN)

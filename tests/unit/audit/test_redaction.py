"""Redaction of secret-like params and known secret values (AUD-6, INV-14 groundwork)."""

from __future__ import annotations

from pathlib import Path
from types import MappingProxyType
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from benchwarden.config.canonical import canonical_json
from benchwarden.core.audit import REDACTED, AuditKind, is_secret_key, redact, verify

from .helpers import ACTUATION, clock, lines, only_file, open_writer


@pytest.mark.parametrize(
    "key",
    [
        "token",
        "Token",
        "TOKEN",
        "api_token",
        "apiToken",
        "X-Auth-Token",
        "password",
        "db_password",
        "passwd",
        "secret",
        "client_secret",
        "clientSecret",
        "secrets",
        "Authorization",
        "proxy-authorization",
    ],
)
def test_secret_keys(key: str) -> None:
    assert is_secret_key(key)


@pytest.mark.parametrize(
    "key",
    ["tokens", "tokens_per_s", "max_tokens", "voltage", "secretary", "passwordless", "auth", ""],
)
def test_ordinary_keys(key: str) -> None:
    assert not is_secret_key(key)


def test_nested_structures_are_redacted_and_copied() -> None:
    original = {
        "params": {"image": "fw.hex", "token": "abc", "nested": [{"password": "p"}, "x"]},
        "headers": ({"Authorization": "Bearer xyz"},),
        "count": 3,
        "mp": MappingProxyType({"secret": 1}),
    }
    out = redact(original)
    assert out == {
        "params": {"image": "fw.hex", "token": REDACTED, "nested": [{"password": REDACTED}, "x"]},
        "headers": [{"Authorization": REDACTED}],
        "count": 3,
        "mp": {"secret": REDACTED},
    }
    assert original["params"]["token"] == "abc"  # type: ignore[index]  # noqa: S105


def test_whole_secret_subtree_is_redacted() -> None:
    assert redact({"secrets": {"a": "1", "b": "2"}}) == {"secrets": REDACTED}


def test_known_secret_values_are_scrubbed_everywhere() -> None:
    tok = "bwt_s3cr3t_value_123"
    out = redact(
        {"message": f"bad token {tok} given", "list": [tok], tok: "as a key", "n": 1},
        secrets=[tok, ""],
    )
    assert canonical_json(out).count(tok) == 0
    assert out["message"] == f"bad token {REDACTED} given"
    assert out["list"] == [REDACTED]
    assert out[REDACTED] == "as a key"


def test_writer_redacts_every_field(tmp_path: Path) -> None:
    with open_writer(tmp_path, clock()) as writer:
        writer.append(
            AuditKind.DECISION,
            command={**ACTUATION, "params": {"channel": "ch1", "password": "hunter2"}},
            result={"ok": True, "data_summary": {"api_token": "t0k"}},
            details={"Authorization": "Bearer abc"},
        )
    raw = only_file(tmp_path).read_text(encoding="utf-8")
    for secret in ("hunter2", "t0k", "Bearer abc"):
        assert secret not in raw
    rec = lines(tmp_path)[1]
    assert rec["command"]["params"]["password"] == REDACTED
    # The request hash is the caller's (over the real params), so approvals still bind.
    assert rec["command"]["request_hash"] == ACTUATION["request_hash"]
    assert verify(tmp_path).ok


def test_writer_scrubs_registered_secrets(tmp_path: Path) -> None:
    tok = "bwt_Zm9vYmFyYmF6cXV4"
    with open_writer(tmp_path, clock()) as writer:
        writer.add_secret(tok)
        writer.add_secret("")  # ignored
        writer.append(AuditKind.ADMIN, details={"note": f"rejected {tok}"}, principal="lab-admin")
    assert tok not in only_file(tmp_path).read_text(encoding="utf-8")


_SECRET = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789", min_size=12, max_size=24)
_KEY = st.sampled_from(["token", "password", "client_secret", "Authorization", "apiToken"])
_PLAIN_KEY = st.sampled_from(["voltage", "name", "items", "data", "msg"])


@st.composite
def _nest(draw: st.DrawFn, secret: str) -> Any:
    """A random JSON structure with `secret` under a secret key somewhere inside."""
    value: Any = {draw(_KEY): secret}
    for _ in range(draw(st.integers(0, 4))):
        if draw(st.booleans()):
            value = {draw(_PLAIN_KEY): value, "n": draw(st.integers())}
        else:
            value = [draw(st.integers()), value]
    return value


@given(data=st.data(), secret=_SECRET)
def test_property_secret_under_secret_key_never_serialized(
    data: st.DataObject, secret: str
) -> None:
    structure = data.draw(_nest(secret))
    assert secret not in canonical_json(redact(structure))


@given(secret=_SECRET, prefix=st.text(max_size=10), suffix=st.text(max_size=10))
def test_property_known_secret_never_serialized(secret: str, prefix: str, suffix: str) -> None:
    structure = {"msg": prefix + secret + suffix, "list": [secret, {"k": secret}]}
    assert secret not in canonical_json(redact(structure, secrets=[secret]))

"""Identifier generation (ids.py)."""

from __future__ import annotations

import pytest

from benchwarden.ids import IdFactory, IdKind, is_id


def counter_bytes() -> IdFactory:
    state = {"n": 0}

    def source(n: int) -> bytes:
        state["n"] += 1
        return bytes([state["n"]] * n)

    return IdFactory(source)


@pytest.mark.parametrize(
    ("kind", "prefix"),
    [
        (IdKind.SESSION, "ses_"),
        (IdKind.APPROVAL, "apr_"),
        (IdKind.RUN, "run_"),
        (IdKind.ACTION, "act_"),
        (IdKind.TOKEN, "tok_"),
    ],
)
def test_prefix_and_shape(kind: IdKind, prefix: str) -> None:
    value = IdFactory().new(kind)
    assert value.startswith(prefix)
    assert len(value) == len(prefix) + 8
    assert is_id(kind, value)


def test_injected_source_is_deterministic() -> None:
    ids = counter_bytes()
    assert ids.new(IdKind.APPROVAL) == "apr_01010101"
    assert ids.new(IdKind.RUN) == "run_02020202"


def test_shortcuts() -> None:
    ids = counter_bytes()
    assert ids.session() == "ses_01010101"
    assert ids.approval() == "apr_02020202"
    assert ids.run() == "run_03030303"
    assert ids.action() == "act_04040404"
    assert ids.token() == "tok_05050505"


def test_ids_differ() -> None:
    ids = IdFactory()
    assert len({ids.run() for _ in range(200)}) == 200


@pytest.mark.parametrize(
    "value",
    [
        "apr_7f3a2c1",
        "apr_7f3a2c1e0",
        "apr_7F3A2C1E",
        "ses_7f3a2c1e",
        "apr-7f3a2c1e",
        "",
        "apr_zzzzzzzz",
    ],
)
def test_is_id_rejects(value: str) -> None:
    assert not is_id(IdKind.APPROVAL, value)


def test_is_id_accepts_spec_example() -> None:
    assert is_id(IdKind.APPROVAL, "apr_7f3a2c1e")


def test_bad_source_length_is_an_error() -> None:
    with pytest.raises(ValueError, match="4 bytes"):
        IdFactory(lambda n: b"\x00").new(IdKind.RUN)

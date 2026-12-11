"""Value types (CFG-4): durations, CAN ids, CAN data, CAN patterns, identifiers, regexes."""

from __future__ import annotations

from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import BaseModel, ConfigDict, ValidationError

from benchwarden.config.types import (
    CanData,
    CanId,
    CanIdOrRange,
    CanPattern,
    Duration,
    HexBytes,
    Identifier,
    Regex,
    parse_duration,
)


class _M(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    d: Duration | None = None
    cid: CanId | None = None
    ids: list[CanIdOrRange] | None = None
    data: CanData | None = None
    pat: CanPattern | None = None
    ident: Identifier | None = None
    rx: Regex | None = None


def _err(**kw: Any) -> str:
    with pytest.raises(ValidationError) as exc:
        _M.model_validate(kw)
    return str(exc.value.errors()[0]["msg"])


# ---------------------------------------------------------------- durations
@pytest.mark.parametrize(
    ("text", "ms"),
    [
        ("250ms", 250),
        ("2s", 2000),
        ("15m", 900_000),
        ("1h30m", 5_400_000),
        ("14h", 50_400_000),
        ("1m30s", 90_000),
        ("1s500ms", 1500),
        ("0s", 0),
        ("1h2m3s4ms", 3_723_004),
    ],
)
def test_duration_parses(text: str, ms: int) -> None:
    assert parse_duration(text).ms == ms
    assert _M.model_validate({"d": text}).d == Duration(ms)


@pytest.mark.parametrize(
    "bad",
    ["", "2", "2 s", "1.5s", "-1s", "2S", "30m1h", "1h1h", "2sec", "ms", "1d", "1m1m", " 2s"],
)
def test_duration_rejects_bad_strings(bad: str) -> None:
    with pytest.raises(ValueError, match="duration"):
        parse_duration(bad)


@pytest.mark.parametrize("bad", [120, 1.5, True, None])
def test_duration_rejects_bare_numbers(bad: object) -> None:
    if bad is None:
        assert _M.model_validate({"d": None}).d is None
        return
    assert "unit" in _err(d=bad)


@pytest.mark.parametrize(
    ("ms", "text"),
    [
        (0, "0s"),
        (250, "250ms"),
        (2000, "2s"),
        (90_000, "1m30s"),
        (5_400_000, "1h30m"),
        (1500, "1s500ms"),
    ],
)
def test_duration_canonical_string(ms: int, text: str) -> None:
    assert str(Duration(ms)) == text
    assert _M(d=Duration(ms)).model_dump(mode="json")["d"] == text


def test_duration_equivalent_spellings_are_equal() -> None:
    assert parse_duration("2m") == parse_duration("120s") == parse_duration("1m60s")


@given(st.integers(min_value=0, max_value=10**10))
def test_duration_round_trip(ms: int) -> None:
    assert parse_duration(str(Duration(ms))) == Duration(ms)


def test_duration_ordering_and_seconds() -> None:
    assert Duration(500) < Duration(2000)
    assert Duration(1500).seconds == 1.5


# ---------------------------------------------------------------- CAN ids
@pytest.mark.parametrize(
    ("value", "expected"),
    [(0x7E0, 0x7E0), ("0x7E0", 0x7E0), ("0X7e0", 0x7E0), (0, 0), (0x1FFFFFFF, 0x1FFFFFFF)],
)
def test_can_id_accepts(value: object, expected: int) -> None:
    assert _M.model_validate({"cid": value}).cid == expected


@pytest.mark.parametrize("bad", [True, -1, 0x20000000, "7E0", "0x", "0xZZ", 1.0, "2016"])
def test_can_id_rejects(bad: object) -> None:
    assert "CAN id" in _err(cid=bad)


def test_can_id_list_and_ranges() -> None:
    m = _M.model_validate({"ids": [0x100, "0x101", {"from": 0x7E0, "to": "0x7E7"}]})
    assert m.ids is not None
    assert m.ids[0] == 0x100
    assert m.ids[1] == 0x101
    rng = m.ids[2]
    assert not isinstance(rng, int)
    assert (rng.from_, rng.to) == (0x7E0, 0x7E7)
    dumped = m.model_dump(mode="json", by_alias=True)["ids"]
    assert dumped == [0x100, 0x101, {"from": 0x7E0, "to": 0x7E7}]


def test_can_id_range_order() -> None:
    assert "from" in _err(ids=[{"from": 0x200, "to": 0x100}])


# ---------------------------------------------------------------- CAN data
@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("02 10 01", b"\x02\x10\x01"),
        ("021001", b"\x02\x10\x01"),
        ("de AD", b"\xde\xad"),
        ("", b""),
        ([2, 16, 1], b"\x02\x10\x01"),
        ([], b""),
    ],
)
def test_can_data_accepts(value: object, expected: bytes) -> None:
    m = _M.model_validate({"data": value})
    assert m.data == HexBytes(expected)
    assert bytes(m.data) == expected


@pytest.mark.parametrize("bad", ["02 1G", "021", "0x02", [256], [-1], [True], ["02"], 5, "0 2"])
def test_can_data_rejects(bad: object) -> None:
    assert "CAN data" in _err(data=bad)


def test_can_data_max_64_bytes() -> None:
    assert _M.model_validate({"data": [0] * 64}).data is not None
    assert "64" in _err(data=[0] * 65)


def test_can_data_canonical_form() -> None:
    assert _M.model_validate({"data": "deAD01"}).model_dump(mode="json")["data"] == "DE AD 01"


# ---------------------------------------------------------------- CAN patterns
def test_can_pattern_wildcards() -> None:
    m = _M.model_validate({"pat": "02 ?? 01"})
    assert m.pat is not None
    assert m.pat.values == (0x02, None, 0x01)
    assert m.pat.matches(b"\x02\xff\x01")
    assert m.pat.matches(b"\x02\x00\x01\x99")  # prefix match on longer frames
    assert not m.pat.matches(b"\x03\xff\x01")
    assert not m.pat.matches(b"\x02")
    assert m.model_dump(mode="json")["pat"] == "02 ?? 01"
    assert _M.model_validate({"pat": "02??01"}).pat == m.pat
    assert _M.model_validate({"pat": [2, "??", 1]}).pat == m.pat


@pytest.mark.parametrize("bad", ["0?", "02 ?", "zz", [300], ["?"], 7])
def test_can_pattern_rejects(bad: object) -> None:
    assert "CAN data pattern" in _err(pat=bad)


# ---------------------------------------------------------------- identifiers / regex
@pytest.mark.parametrize("good", ["psu1", "K1", "sim-ecu-bench", "a", "A_b-c", "x" * 32])
def test_identifier_accepts(good: str) -> None:
    assert _M.model_validate({"ident": good}).ident == good


@pytest.mark.parametrize("bad", ["1psu", "psu 1", "", "x" * 33, "psu.1", "_x", "-x", "ü"])
def test_identifier_rejects(bad: str) -> None:
    assert "identifier" in _err(ident=bad)


def test_regex_must_compile_and_be_short() -> None:
    assert _M.model_validate({"rx": r"BOOT fw=\d+"}).rx == r"BOOT fw=\d+"
    assert "regular expression" in _err(rx="(unclosed")
    assert "200" in _err(rx="a" * 201)

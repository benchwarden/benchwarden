"""Canonical JSON and document hashes (CFG-7, ARCHITECTURE §9)."""

from __future__ import annotations

import math

import pytest

from benchwarden.config.canonical import canonical_json, sha256_hex


def test_canonical_json_is_sorted_and_compact() -> None:
    assert canonical_json({"b": 1, "a": [1, 2], "c": {"y": None, "x": True}}) == (
        '{"a":[1,2],"b":1,"c":{"x":true,"y":null}}'
    )


def test_canonical_json_keeps_unicode() -> None:
    assert canonical_json({"label": "Prüfstand 25 °C"}) == '{"label":"Prüfstand 25 °C"}'


def test_floats_round_trip_via_repr() -> None:
    assert canonical_json({"v": 14.5, "w": 0.1, "x": 1e-7}) == '{"v":14.5,"w":0.1,"x":1e-07}'


@pytest.mark.parametrize("bad", [math.nan, math.inf])
def test_non_finite_floats_rejected(bad: float) -> None:
    with pytest.raises(ValueError, match="finite"):
        canonical_json({"v": bad})


def test_sha256_hex_prefix() -> None:
    digest = sha256_hex(canonical_json({}))
    assert digest == "sha256:44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a"

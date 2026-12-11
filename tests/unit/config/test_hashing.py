"""Canonical document hashes are stable under reformatting (CFG-7)."""

from __future__ import annotations

from pathlib import Path

import yaml

from benchwarden.config.loader import load_text
from benchwarden.config.plan import Plan
from benchwarden.config.policy import Policy

SIM = Path(__file__).resolve().parents[3] / "examples" / "sim-bench"
POLICY_TEXT = (SIM / "policy.yaml").read_text(encoding="utf-8")
PLAN_TEXT = (SIM / "plans" / "startup-regression.yaml").read_text(encoding="utf-8")


def _hash(text: str, model: type[Policy] | type[Plan] = Policy) -> str:
    return load_text(text, model).hash


def test_hash_format() -> None:
    digest = _hash(POLICY_TEXT)
    assert digest.startswith("sha256:")
    assert len(digest) == len("sha256:") + 64


def test_hash_ignores_comments_order_and_style() -> None:
    reformatted = yaml.safe_dump(
        yaml.safe_load(POLICY_TEXT), sort_keys=True, default_flow_style=True, width=60
    )
    assert reformatted != POLICY_TEXT
    assert _hash(reformatted) == _hash(POLICY_TEXT)
    no_comments = "\n".join(line.split(" #")[0] for line in POLICY_TEXT.splitlines())
    assert _hash(no_comments) == _hash(POLICY_TEXT)


def test_hash_normalizes_equivalent_values() -> None:
    variant = (
        POLICY_TEXT.replace("lease_ttl: 120s", "lease_ttl: 2m")
        .replace("{from: 0x7E0, to: 0x7E7}", '{from: "0x7E0", to: 2023}')
        .replace('data_prefix: "02 10 02"', 'data_prefix: "021002"')
    )
    assert variant != POLICY_TEXT
    assert _hash(variant) == _hash(POLICY_TEXT)


def test_hash_includes_defaults() -> None:
    explicit = POLICY_TEXT.replace("approvals:\n  command_ttl: 15m\n  plan_ttl: 60m\n", "")
    assert _hash(explicit) == _hash(POLICY_TEXT)  # removed values equal the defaults


def test_hash_changes_with_content() -> None:
    assert _hash(POLICY_TEXT.replace("max: 14.5", "max: 14.4")) != _hash(POLICY_TEXT)


def test_plan_bus_alias_hashes_like_device() -> None:
    variant = PLAN_TEXT.replace("can.expect: {bus: can0", "can.expect: {device: can0")
    assert variant != PLAN_TEXT
    assert _hash(variant, Plan) == _hash(PLAN_TEXT, Plan)

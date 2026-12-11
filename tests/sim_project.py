"""Loaders for the reference sim bench (examples/sim-bench) shared by unit, property and perf tests.

Plain functions (cached) rather than fixtures, so Hypothesis tests can use them without
function-scoped fixture warnings.
"""

from __future__ import annotations

from functools import cache
from pathlib import Path
from typing import Any

import yaml

from benchwarden.config.bench import Bench
from benchwarden.config.loader import load_file
from benchwarden.config.policy import Policy

ROOT = Path(__file__).resolve().parents[1]
SIM = ROOT / "examples" / "sim-bench"


@cache
def sim_bench() -> Bench:
    return load_file(SIM / "bench.yaml", Bench).model


@cache
def sim_policy() -> Policy:
    return load_file(SIM / "policy.yaml", Policy).model


def sim_policy_data() -> dict[str, Any]:
    """The sim policy as plain YAML data (a fresh copy), for building variants in tests."""
    data: dict[str, Any] = yaml.safe_load((SIM / "policy.yaml").read_text(encoding="utf-8"))
    return data


def policy_from(data: dict[str, Any]) -> Policy:
    """Validate policy data the way the loader does (strict, by alias)."""
    return Policy.model_validate(data)


def bench_from(data: dict[str, Any]) -> Bench:
    return Bench.model_validate(data)


def sim_bench_data() -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load((SIM / "bench.yaml").read_text(encoding="utf-8"))
    return data

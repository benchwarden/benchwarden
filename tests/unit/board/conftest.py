"""Shared fixtures: a bench_describe for an SN-B bench (as BenchWarden returns it), the canned
SN-B test basis and plan. No network, no server, no API."""

from __future__ import annotations

from typing import Any

import pytest

from benchwarden.board import guards
from benchwarden.board.bench import BenchInfo, parse_describe
from benchwarden.board.fake import snb_plan, snb_test_basis
from benchwarden.board.models import PlanSpec, TestBasis


def snb_describe() -> dict[str, Any]:
    return {
        "bench": {"name": "sensor-node-bench", "description": "SN-B sensor node test bench"},
        "mode": "assisted",
        "devices": [
            {
                "id": "psu1",
                "type": "psu",
                "driver": "sim.psu",
                "disabled": False,
                "channels": ["ch1"],
            },
            {
                "id": "dmm1",
                "type": "dmm",
                "driver": "sim.dmm",
                "disabled": False,
                "points": ["TP_VIN", "TP_5V0", "TP_3V3"],
            },
            {"id": "uart1", "type": "serial", "driver": "sim.serial", "disabled": False},
            {"id": "board", "type": None, "driver": "sim.snb", "disabled": False},
        ],
        "connections": [
            {"from": "psu1.ch1", "to": "board", "note": "PSU channel 1 feeds J1"},
        ],
        "effective_rules": {
            "psu1": {
                "psu.set": {
                    "allow": True,
                    "limits": {
                        "voltage": {"min": 0.0, "max": 16.5},
                        "current_limit": {"min": 0.01, "max": 0.25},
                    },
                },
                "psu.output": {"allow": True},
                "psu.measure": {"allow": True},
            },
            "dmm1": {"dmm.measure": {"allow": True}},
            "uart1": {
                "serial.write": {"allow": True, "rate_limit": {"max": 10, "per": "10s"}},
                "serial.read": {"allow": True},
            },
        },
    }


@pytest.fixture
def bench() -> BenchInfo:
    return parse_describe(snb_describe())


@pytest.fixture
def basis(bench: BenchInfo) -> TestBasis:
    b = snb_test_basis()
    guards.check_testability(b, bench)
    return b


@pytest.fixture
def spec(basis: TestBasis, bench: BenchInfo) -> PlanSpec:
    return snb_plan(basis, bench, 0.25)

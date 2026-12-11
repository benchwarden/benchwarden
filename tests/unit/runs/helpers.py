"""Plan helpers for the run tests."""

from __future__ import annotations

import textwrap
from typing import Any

from benchwarden.clock import FakeClock
from benchwarden.config.loader import load_text
from benchwarden.config.plan import Plan
from benchwarden.core.policy import CompiledPolicy, Principal
from tests.rig import T0
from tests.sim_project import SIM, policy_from, sim_bench, sim_policy, sim_policy_data

OPERATOR = Principal("claude-agent", "agent", "operator")
STARTUP = (SIM / "plans" / "startup-regression.yaml").read_text()


def plan(text: str) -> Plan:
    return load_text(textwrap.dedent(text), Plan, file="test").model


def compiled(policy: Any = None) -> CompiledPolicy:
    return CompiledPolicy.compile(policy or sim_policy(), sim_bench(), "sha256:test")


def autonomous(**runs: Any) -> CompiledPolicy:
    data = sim_policy_data()
    data["mode"] = "autonomous"
    data["runs"].update(runs)
    return compiled(policy_from(data))


def clock() -> FakeClock:
    return FakeClock(T0, mono=100.0)


SMALL = """
kind: Plan
version: 1
name: small
dut: {firmware: "1.0"}
unattended: true
deadline: 10m
setup:
  - relay.set: {device: relays, relay: K1, state: closed}
cases:
  - id: c
    matrix: {voltage: [9.0, 12.0], current: [1.0, 2.0]}
    repeat: 2
    steps:
      - psu.set: {device: psu1, channel: ch1, voltage: "{voltage}", current_limit: "{current}"}
      - psu.output: {device: psu1, channel: ch1, enabled: true}
      - wait: {duration: 1s}
      - psu.output: {device: psu1, channel: ch1, enabled: false}
teardown:
  - relay.set: {device: relays, relay: K1, state: open}
"""

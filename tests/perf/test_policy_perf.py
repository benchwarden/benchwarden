"""NFR-PERF-1: policy decision p99 ≤ 5 ms over 10k random commands (pure evaluation).

CI runners are slower and noisier, so with `CI` set the threshold is relaxed by a factor of 3
(15 ms).
The command mix is seeded, so every run measures the same workload.
"""

from __future__ import annotations

import os
import random
import time
from typing import Any

from benchwarden.clock import FakeClock
from benchwarden.core.commands import Command
from benchwarden.core.policy import EvalContext, Principal, ResolvedApproval, evaluate
from benchwarden.core.state import BenchState
from tests.unit.policy.helpers import POLICY, POWERED, READY, SAFE, T_NOON

N = 10_000
P99_LIMIT_MS = 5.0 * (3 if os.environ.get("CI") else 1)


def _command(rng: random.Random) -> Command:
    choice = rng.randrange(9)
    if choice == 0:
        params: dict[str, Any] = {
            "channel": "ch1",
            "voltage": round(rng.uniform(0, 20), 2),
            "current_limit": round(rng.uniform(0.01, 4), 2),
        }
        return Command("psu.set", "psu1", params)
    if choice == 1:
        return Command("psu.output", "psu1", {"channel": "ch1", "enabled": rng.random() < 0.5})
    if choice == 2:
        relay = rng.choice(["K1", "K2", "K3", "K4", "K9"])
        return Command(
            "relay.set", "relays", {"relay": relay, "state": rng.choice(["open", "closed"])}
        )
    if choice == 3:
        data = [rng.randrange(256) for _ in range(rng.randrange(9))]
        return Command("can.send", "can0", {"id": rng.randrange(0x800), "data": data})
    if choice == 4:
        return Command("can.read", "can0", {"duration_ms": rng.randrange(1, 12000)})
    if choice == 5:
        return Command("psu.measure", "psu1", {"channel": "ch1"})
    if choice == 6:
        image = rng.choice(["firmware/fw-4.2.1.hex", "../x.hex"])
        return Command("action.run", "actions", {"name": "flash_ecu", "params": {"image": image}})
    if choice == 7:
        return Command("serial.write", "dut_console", {"data": "status"})
    return Command(
        rng.choice(["psu.frobnicate", "relay.set_safe"]), rng.choice(["psu1", "psu9"]), {}
    )


def test_policy_decision_p99() -> None:
    rng = random.Random(20261001)  # noqa: S311 - a reproducible workload, not cryptography
    states: list[BenchState] = [SAFE, READY, POWERED]
    contexts = [EvalContext(), EvalContext(approval=ResolvedApproval("apr_1", True))]
    principal = Principal("claude-agent", "agent", "operator")
    clock = FakeClock(T_NOON, mono=1000.0)
    work = [(_command(rng), rng.choice(states), rng.choice(contexts)) for _ in range(N)]
    # Warm up imports and pydantic validators before measuring.
    for command, state, ctx in work[:200]:
        evaluate(command, state, POLICY, principal, ctx, clock, {})
    samples: list[float] = []
    outcomes: set[str] = set()
    for command, state, ctx in work:
        start = time.perf_counter()
        result = evaluate(command, state, POLICY, principal, ctx, clock, {})
        samples.append(time.perf_counter() - start)
        outcomes.add(result.decision.outcome.value)
    samples.sort()
    p99_ms = samples[int(len(samples) * 0.99) - 1] * 1000
    print(f"policy p99 = {p99_ms:.3f} ms (limit {P99_LIMIT_MS} ms, median "
          f"{samples[len(samples) // 2] * 1000:.3f} ms)")  # fmt: skip
    assert outcomes == {"allow", "deny", "approval_required"}  # a realistic mix
    assert p99_ms <= P99_LIMIT_MS

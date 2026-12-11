"""CompiledPolicy: a validated policy plus the bench facts it needs, with lookups pre-built.

Built once per policy load (and on reload), so `evaluate()` does dictionary lookups only.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from zoneinfo import ZoneInfo

from benchwarden.config.bench import Action, Bench
from benchwarden.config.canonical import document_hash
from benchwarden.config.policy import Interlock, Policy
from benchwarden.config.policy import _Rule as Rule
from benchwarden.core.policy.windows import WindowSpan, compile_window
from benchwarden.core.state import BenchLayout

__all__ = ["CompiledPolicy", "Rule"]


@dataclass(frozen=True)
class CompiledPolicy:
    """Everything the pure engine reads about configuration."""

    policy: Policy
    layout: BenchLayout
    actions: Mapping[str, Action]
    policy_hash: str
    rules: Mapping[tuple[str, str], Rule]  # (device, op) → rule
    tz: ZoneInfo | None
    windows: Mapping[str, tuple[WindowSpan, ...]]
    interlocks: tuple[Interlock, ...]

    @classmethod
    def compile(
        cls, policy: Policy, bench: Bench, policy_hash: str | None = None
    ) -> CompiledPolicy:
        """Pre-build lookups. `policy_hash` defaults to the policy's document hash (CFG-7)."""
        rules: dict[tuple[str, str], Rule] = {}
        for device, device_rules in policy.devices.items():
            for op, rule in device_rules.rules().items():
                rules[(device, op)] = rule
        tw = policy.time_windows
        return cls(
            policy=policy,
            layout=BenchLayout.from_bench(bench),
            actions=MappingProxyType(dict(bench.actions)),
            policy_hash=policy_hash or document_hash(policy),
            rules=MappingProxyType(rules),
            tz=ZoneInfo(tw.timezone) if tw.timezone else None,
            windows=MappingProxyType({n: compile_window(e) for n, e in tw.windows.items()}),
            interlocks=tuple(policy.interlocks),
        )

    def has_device_rules(self, device: str) -> bool:
        return device in self.policy.devices

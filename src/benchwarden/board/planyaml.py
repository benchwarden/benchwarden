"""PlanSpec (the model's flat plan) to a BenchWarden plan document (POLICY_SPEC §8).

Deterministic and total: every field the YAML gets comes from the spec or from fixed safe
wrapping (setup and teardown switch every PSU channel the plan uses off). The guards run on the
spec before this conversion and the server's `plan_validate` runs on the YAML after it.
"""

from __future__ import annotations

from typing import Any

import yaml

from benchwarden.board.models import PlanSpec, PlanStep

DEADLINE = "30m"
STEP_TIMEOUT = "5s"
DRAIN_BYTES = 65536


def saved_var_prefix(step: PlanStep) -> str | None:
    """The variable prefix a measuring step saves: `<id>` (`<id>.value` for dmm.measure,
    `<id>.voltage`/`<id>.current` for psu.measure)."""
    if step.op in ("dmm.measure", "psu.measure") and step.id:
        return step.id
    return None


def _ms(value: int | None) -> str:
    return f"{int(value or 0)}ms"


def step_to_yaml(step: PlanStep) -> dict[str, Any]:
    """One BenchWarden plan step (a mapping with exactly one op key plus an optional id)."""
    body: dict[str, Any]
    match step.op:
        case "psu.set":
            body = {
                "device": step.device,
                "channel": step.channel,
                "voltage": step.voltage,
                "current_limit": step.current_limit,
            }
        case "psu.output":
            body = {"device": step.device, "channel": step.channel, "enabled": bool(step.enabled)}
        case "psu.measure":
            body = {"device": step.device, "channel": step.channel, "save_as": step.id}
        case "dmm.measure":
            body = {
                "device": step.device,
                "point": step.point,
                "quantity": step.quantity or "dc_voltage",
            }
        case "serial.write":
            body = {"port": step.device, "data": step.data}
        case "serial.read":
            body = {
                "port": step.device,
                "duration_ms": int(step.duration_ms or 200),
                "max_bytes": DRAIN_BYTES,
            }
        case "serial.expect":
            body = {"port": step.device, "pattern": step.pattern, "within": _ms(step.within_ms)}
        case "wait":
            body = {"duration": _ms(step.duration_ms)}
        case "assert":
            body = {"var": step.var, str(step.compare): step.value}
            if step.message:
                body["message"] = step.message
    out: dict[str, Any] = {}
    if step.id:
        out["id"] = step.id
    out[step.op] = body
    return out


def psu_channels(spec: PlanSpec) -> list[tuple[str, str]]:
    seen: list[tuple[str, str]] = []
    for case in spec.cases:
        for s in case.steps:
            if (
                s.op.startswith("psu.")
                and s.device
                and s.channel
                and (s.device, s.channel) not in seen
            ):
                seen.append((s.device, s.channel))
    return seen


def to_plan(spec: PlanSpec, *, board: str, revision: str) -> dict[str, Any]:
    def off() -> list[dict[str, Any]]:
        return [
            {"psu.output": {"device": dev, "channel": ch, "enabled": False}}
            for dev, ch in psu_channels(spec)
        ]

    return {
        "kind": "Plan",
        "version": 1,
        "name": spec.name,
        "description": spec.description,
        "dut": {"board": board, "revision": revision, "planned_by": "benchwarden board"},
        "unattended": True,
        "deadline": DEADLINE,
        "defaults": {"step_timeout": STEP_TIMEOUT},
        "setup": off(),
        "cases": [
            {
                "id": case.id,
                "description": case.description,
                "steps": [step_to_yaml(s) for s in case.steps],
            }
            for case in spec.cases
        ],
        "teardown": off(),
    }


class _NoAliases(yaml.SafeDumper):
    """BenchWarden refuses YAML anchors and aliases in plans: write repeats out in full."""

    def ignore_aliases(self, data: Any) -> bool:
        return True


def to_yaml(plan: dict[str, Any]) -> str:
    return yaml.dump(plan, Dumper=_NoAliases, sort_keys=False, allow_unicode=True, width=100)

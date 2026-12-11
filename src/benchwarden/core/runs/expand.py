"""Static plan expansion (ARCHITECTURE §10.2, POLICY_SPEC §8.2, RUN-2).

`expand(plan, max_cases=..., max_steps=...)`:
- Case instances: the cartesian product of the matrix values in declaration order (the first
  variable varies slowest), each combination repeated `repeat` times consecutively. Names:
  `startup[voltage=9.0]#2` (`smoke#1` without a matrix).
- `"{var}"` placeholders are replaced by the matrix value as a whole value, then the step is
  validated again, so values are typed after substitution (a string where a number is needed is
  an error). No expressions, no loops.
- Every step gets its effective timeout (`timeout`, else `defaults.step_timeout`) and an id
  (its own, else `<op>-<n>` within its scope). A `dmm.measure` step saves its reading under
  `save_as`, else under its own id (ADR-0025).
- Limits: `max_cases` and `max_plan_steps` from the policy.
- `plan_hash` = canonical sha256 of the expansion: what a plan approval covers.

Pure: no I/O, no clock.
"""

from __future__ import annotations

import itertools
import json
from collections.abc import Mapping, Sequence
from typing import Any

from pydantic import TypeAdapter, ValidationError

from benchwarden.config.canonical import canonical_json, sha256_hex
from benchwarden.config.plan import Placeholder, Plan, PlanStep
from benchwarden.core.runs.model import CaseInstance, ExpandedPlan, ExpandedStep

_STEP: TypeAdapter[Any] = TypeAdapter(PlanStep)
_NOT_PARAMS = ("device", "save_as")


class ExpansionError(ValueError):
    """The plan can't be expanded: a typed value after substitution, or a size limit."""

    def __init__(self, message: str, *, path: str = "", hint: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.path = path
        self.hint = hint


def _fmt(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def instance_name(case_id: str, combo: Mapping[str, Any], n: int) -> str:
    if not combo:
        return f"{case_id}#{n}"
    inner = ",".join(f"{k}={_fmt(v)}" for k, v in combo.items())
    return f"{case_id}[{inner}]#{n}"


def _substitute(value: Any, combo: Mapping[str, Any]) -> Any:
    if isinstance(value, Placeholder) or (
        isinstance(value, str) and value.startswith("{") and value.endswith("}")
    ):
        name = value[1:-1]
        if name in combo:
            return combo[name]
        return value
    if isinstance(value, dict):
        return {k: _substitute(v, combo) for k, v in value.items()}
    if isinstance(value, list):
        return [_substitute(v, combo) for v in value]
    return value


def _concrete(step: Any, combo: Mapping[str, Any], path: str) -> Any:
    raw = step.model_dump(mode="json", by_alias=True, exclude_none=True)
    try:
        typed = _STEP.validate_python(_substitute(raw, combo))
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(p) for p in first["loc"][1:])
        raise ExpansionError(
            f"{path}: after substituting {dict(combo)}, {where}: {first['msg']}",
            path=path,
            hint="Matrix values must have the type the parameter needs.",
        ) from None
    leftovers = [v for v in json.dumps(typed.model_dump(mode="json")).split('"') if _is_ph(v)]
    if leftovers:
        raise ExpansionError(
            f"{path}: placeholder {leftovers[0]} is not a matrix variable of this case.",
            path=path,
            hint="Only matrix variables can be used as placeholders.",
        )
    return typed


def _is_ph(text: str) -> bool:
    return len(text) > 2 and text.startswith("{") and text.endswith("}") and " " not in text


def _expanded(step: Any, ref_prefix: str, n: int, default_timeout: float) -> ExpandedStep:
    args = step.args.model_dump(mode="json", by_alias=True, exclude_none=True)
    device = args.get("device")
    params = {k: v for k, v in args.items() if k not in _NOT_PARAMS}
    if step.op == "action.run":
        device = "actions"
    step_id = step.id or f"{step.op}-{n}"
    timeout = step.timeout.seconds if step.timeout is not None else default_timeout
    save_as = args.get("save_as")
    if step.op == "dmm.measure" and save_as is None:
        save_as = step.id  # the step's own id, never a generated one
    return ExpandedStep(
        ref=f"{ref_prefix}/{step_id}",
        step_id=step_id,
        op=step.op,
        device=device,
        params=params,
        timeout_s=timeout,
        save_as=save_as,
        name=step.name,
    )


def _scope(
    steps: Sequence[Any], prefix: str, combo: Mapping[str, Any], default_timeout: float
) -> tuple[ExpandedStep, ...]:
    out = []
    for n, step in enumerate(steps, start=1):
        concrete = _concrete(step, combo, f"{prefix} step {n}")
        out.append(_expanded(concrete, prefix, n, default_timeout))
    return tuple(out)


def expand(plan: Plan, *, max_cases: int = 2000, max_steps: int = 20000) -> ExpandedPlan:
    """The expanded plan with its hash. Raises ExpansionError."""
    if plan.case_instance_count > max_cases:
        raise ExpansionError(
            f"The plan expands to {plan.case_instance_count} case instances; the policy allows "
            f"{max_cases}.",
            hint="Reduce the matrix or repeat, or split the plan.",
        )
    default = plan.defaults.step_timeout.seconds
    setup = _scope(plan.setup, "setup", {}, default)
    teardown = _scope(plan.teardown, "teardown", {}, default)
    cases: list[CaseInstance] = []
    for case in plan.cases:
        names = list(case.matrix)
        for values in itertools.product(*(case.matrix[n] for n in names)):
            combo = dict(zip(names, values, strict=True))
            for n in range(1, case.repeat + 1):
                name = instance_name(case.id, combo, n)
                steps = _scope(case.steps, name, combo, default)
                recover: tuple[ExpandedStep, ...] = ()
                retry = 0
                if case.on_failure is not None:
                    recover = _scope(case.on_failure.recover, f"{name}/recover", combo, default)
                    retry = case.on_failure.retry
                cases.append(
                    CaseInstance(
                        idx=len(cases) + 1,
                        case_id=case.id,
                        name=name,
                        matrix=combo,
                        repeat_index=n,
                        steps=steps,
                        recover=recover,
                        retry=retry,
                        description=case.description,
                    )
                )
    expanded = ExpandedPlan(plan, setup, tuple(cases), teardown)
    if expanded.step_count > max_steps:
        raise ExpansionError(
            f"The plan expands to {expanded.step_count} steps; the policy allows {max_steps}.",
            hint="Reduce the matrix, repeat or steps per case.",
        )
    plan_hash = sha256_hex(canonical_json(expanded.to_dict()))
    return ExpandedPlan(plan, setup, tuple(cases), teardown, plan_hash)

"""Run, case and step value objects (ARCHITECTURE §10, POLICY_SPEC §8).

An `ExpandedPlan` is what a plan approval covers and what the runner executes: setup, every
case instance (matrix x repeat, placeholders substituted, typed) and teardown, each step with
its effective timeout. `plan_hash` is the canonical hash of that expansion.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from benchwarden.config.ops import OpClass
from benchwarden.config.plan import Plan
from benchwarden.core.commands import COMMANDS, Command, Origin

# Ops the runner evaluates itself (from executor reads), never sent as one command.
OBSERVATION_OPS = frozenset({"wait", "can.expect", "can.expect_absent", "serial.expect", "assert"})


class RunStatus(StrEnum):
    VALIDATING = "validating"
    REJECTED = "rejected"
    PENDING_APPROVAL = "pending_approval"
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    ABORTED = "aborted"
    DEADLINE_EXCEEDED = "deadline_exceeded"
    ERROR = "error"


FINAL_RUN_STATES = frozenset(
    {
        RunStatus.REJECTED,
        RunStatus.COMPLETED,
        RunStatus.ABORTED,
        RunStatus.DEADLINE_EXCEEDED,
        RunStatus.ERROR,
    }
)


class CaseStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    PASSED = "passed"
    FAILED = "failed"
    FLAKY = "flaky"
    ERROR = "error"
    SKIPPED = "skipped"
    ABORTED = "aborted"


class Classification(StrEnum):
    ASSERTION = "assertion"  # status failed
    INFRASTRUCTURE = "infrastructure"
    TIMEOUT = "timeout"
    POLICY_DENIED = "policy_denied"


class StepStatus(StrEnum):
    OK = "ok"
    FAILED = "failed"  # an expectation or assertion did not hold
    ERROR = "error"  # the step could not be executed
    SKIPPED = "skipped"


@dataclass(frozen=True, slots=True)
class ExpandedStep:
    """One concrete step: no placeholders left, params typed as for its command."""

    ref: str  # e.g. "setup/flash", "startup[voltage=9.0]#2/heartbeat", ".../recover/1"
    step_id: str
    op: str
    device: str | None
    params: Mapping[str, Any]
    timeout_s: float
    save_as: str | None = None
    name: str | None = None

    @property
    def is_command(self) -> bool:
        """Sent to the executor as one command (actuation or read)."""
        return self.op not in OBSERVATION_OPS

    @property
    def is_actuation(self) -> bool:
        spec = COMMANDS.get(self.op)
        return spec is not None and spec.op_class is OpClass.ACTUATION

    def command(self, run_id: str | None = None, principal: str = "") -> Command:
        return Command(
            self.op,
            self.device,
            dict(self.params),
            origin=Origin.RUN,
            principal=principal,
            run_id=run_id,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "ref": self.ref,
            "id": self.step_id,
            "op": self.op,
            "device": self.device,
            "params": dict(self.params),
            "timeout_s": self.timeout_s,
            "save_as": self.save_as,
            "name": self.name,
        }


@dataclass(frozen=True, slots=True)
class CaseInstance:
    """One case instance: `startup[voltage=9.0]#2`."""

    idx: int  # 1-based position in the run (0 is setup, len+1 is teardown)
    case_id: str
    name: str
    matrix: Mapping[str, Any]
    repeat_index: int
    steps: tuple[ExpandedStep, ...]
    recover: tuple[ExpandedStep, ...] = ()
    retry: int = 0
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "idx": self.idx,
            "case_id": self.case_id,
            "name": self.name,
            "matrix": dict(self.matrix),
            "repeat_index": self.repeat_index,
            "retry": self.retry,
            "steps": [s.to_dict() for s in self.steps],
            "recover": [s.to_dict() for s in self.recover],
        }


@dataclass(frozen=True, slots=True)
class ExpandedPlan:
    plan: Plan
    setup: tuple[ExpandedStep, ...]
    cases: tuple[CaseInstance, ...]
    teardown: tuple[ExpandedStep, ...]
    plan_hash: str = ""
    extra: Mapping[str, Any] = field(default_factory=dict)

    @property
    def step_count(self) -> int:
        n = len(self.setup) + len(self.teardown)
        return n + sum(len(c.steps) + len(c.recover) for c in self.cases)

    def all_steps(self) -> list[ExpandedStep]:
        out = list(self.setup)
        for case in self.cases:
            out += [*case.steps, *case.recover]
        return out + list(self.teardown)

    def to_dict(self) -> dict[str, Any]:
        """The canonical JSON form (what `plan_hash` is computed over)."""
        plan = self.plan
        return {
            "name": plan.name,
            "description": plan.description,
            "dut": dict(plan.dut),
            "unattended": plan.unattended,
            "deadline": str(plan.deadline) if plan.deadline is not None else None,
            "on_infrastructure_error": plan.on_infrastructure_error,
            "capture": plan.capture.model_dump(mode="json", by_alias=True),
            "setup": [s.to_dict() for s in self.setup],
            "cases": [c.to_dict() for c in self.cases],
            "teardown": [s.to_dict() for s in self.teardown],
        }

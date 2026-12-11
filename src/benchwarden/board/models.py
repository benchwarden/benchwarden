"""Data models shared by the six steps.

Two families:
- what the model returns (`TestBasis`, `PlanSpec`): validated with pydantic, and the source of the
  JSON schemas sent to the API as structured-output formats;
- what the pipeline derives deterministically (`Verdict`, `CriterionResult`, ...).

Every model returned by Claude is checked again in code (guards.py, testability.py): the schema
guarantees the shape, never the safety of the content.
"""

from __future__ import annotations

from collections.abc import Iterable
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

Quantity = Literal["dc_voltage", "dc_current", "uart_text", "frequency", "other"]
StepOp = Literal[
    "psu.set",
    "psu.output",
    "psu.measure",
    "dmm.measure",
    "serial.write",
    "serial.read",
    "serial.expect",
    "wait",
    "assert",
]
Compare = Literal["lt", "le", "gt", "ge", "eq", "ne"]


def repeated_ids(ids: Iterable[str]) -> list[str]:
    """The ids that appear more than once, each once, in order of their second appearance. A
    finding's id is `<criterion id>:<kind>`, so two criteria with one id would share their
    findings and decisions: a new test basis with such ids is refused (board/pipeline.py), and
    the findings of stored results with them are refused (services/boards.py)."""
    seen: set[str] = set()
    twice: list[str] = []
    for i in ids:
        if i in seen and i not in twice:
            twice.append(i)
        seen.add(i)
    return twice


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ------------------------------------------------------------------ step 1: the test basis
class Condition(_Strict):
    input_voltage_v: float | None = Field(description="Supply voltage at the input connector, V.")
    mode: str | None = Field(description="Operating mode, e.g. idle or active; null if any.")
    note: str | None = Field(description="Other condition in a few words; null if none.")


class Criterion(_Strict):
    id: str = Field(description="Requirement id plus a letter, e.g. REQ-PWR-06a.")
    description: str = Field(description="One short sentence: what is measured and the limit.")
    quantity: Quantity
    point: str = Field(
        description="Test point (e.g. TP_3V3), 'input' for the supply input, or the interface "
        "(e.g. J2 UART)."
    )
    condition: Condition
    min: float | None
    max: float | None
    unit: str | None = Field(description="SI unit of min/max: V, A, Hz, ms; null for text.")
    expected_text: str | None = Field(description="Exact text expected on an interface.")
    within_ms: int | None = Field(description="Time limit for expected text, ms.")


class Requirement(_Strict):
    id: str
    title: str = Field(description="Five words or fewer.")
    source_doc: str = Field(description="File name of the document that states it.")
    source_quote: str = Field(description="The requirement text, quoted verbatim.")
    testable: bool
    untestable_reason: str | None = Field(
        description="Why it can't be tested on this bench (e.g. no frequency counter); null if "
        "testable."
    )
    criteria: list[Criterion]


class AbsoluteMaximum(_Strict):
    part: str = Field(description="Part number, e.g. BK5-1A.")
    ref: str = Field(description="Reference designator(s), e.g. U1.")
    parameter: str = Field(description="e.g. input voltage VIN.")
    net: str = Field(description="Net the pin sits on, from the netlist, e.g. VIN_P.")
    min: float | None
    max: float | None
    unit: str
    exposed_to_supply: bool = Field(
        description="True when the bench supply voltage reaches this pin directly or through "
        "passive parts only (connector, diode, fuse), so the supply setpoint must stay below it."
    )
    protects: str = Field(description="What it protects, e.g. 'U1 buck converter input'.")
    source_doc: str
    source_quote: str


class TestConstraint(_Strict):
    parameter: str = Field(description="e.g. supply current limit.")
    max: float
    unit: str
    source_doc: str
    source_quote: str


class SupplyInput(_Strict):
    connector: str = Field(description="e.g. J1.")
    net: str = Field(description="e.g. VIN.")
    test_point: str | None = Field(description="Test point on the input net, e.g. TP_VIN.")


class TestPoint(_Strict):
    name: str = Field(description="e.g. TP_3V3.")
    net: str = Field(description="Net from the netlist, e.g. +3V3.")
    expected: str | None = Field(description="Expected value from the netlist, if any.")


class TestBasis(_Strict):
    __test__ = False  # not a pytest class

    board: str = Field(description="Board name.")
    revision: str
    supply: SupplyInput
    ground: str | None = Field(description="Ground reference point, e.g. TP_GND or J1.2.")
    test_points: list[TestPoint]
    serial_interface: str | None = Field(
        description="Debug UART connector, pins and baud rate, e.g. 'J2 (TX J2.1, RX J2.2, GND "
        "J2.3), 115200 baud'; null if none."
    )
    absolute_maximums: list[AbsoluteMaximum]
    test_constraints: list[TestConstraint]
    requirements: list[Requirement]

    def repeated_criterion_ids(self) -> list[str]:
        """The criterion ids that appear more than once, in order (`repeated_ids`)."""
        return repeated_ids(c.id for r in self.requirements for c in r.criteria)

    def requirement(self, req_id: str) -> Requirement | None:
        return next((r for r in self.requirements if r.id == req_id), None)

    def criterion(self, crit_id: str) -> tuple[Requirement, Criterion] | None:
        for req in self.requirements:
            for crit in req.criteria:
                if crit.id == crit_id:
                    return req, crit
        return None


# ------------------------------------------------------------------ step 2: the plan
class PlanStep(_Strict):
    """One plan step in a flat shape (one field set per op), converted to BenchWarden YAML in
    code (planyaml.py). Fields an op does not use are null."""

    id: str | None = Field(
        description="Step id, ^[A-Za-z][A-Za-z0-9_-]{0,31}$. Required on measurements, "
        "serial.expect and assert steps."
    )
    op: StepOp
    criterion_id: str | None = Field(
        description="The criterion this step checks (serial.expect, assert); null otherwise."
    )
    device: str | None
    channel: str | None = Field(description="psu.* only.")
    voltage: float | None = Field(description="psu.set only, V.")
    current_limit: float | None = Field(description="psu.set only, A.")
    enabled: bool | None = Field(description="psu.output only.")
    point: str | None = Field(description="dmm.measure only.")
    quantity: str | None = Field(description="dmm.measure only: dc_voltage.")
    data: str | None = Field(description="serial.write only: the text to send.")
    pattern: str | None = Field(description="serial.expect only: a regex.")
    within_ms: int | None = Field(description="serial.expect only.")
    duration_ms: int | None = Field(
        description="wait: how long; serial.read: how long to read (drains old output)."
    )
    var: str | None = Field(description="assert only, e.g. v3v3.value or idle.current.")
    compare: Compare | None = Field(description="assert only.")
    value: float | str | None = Field(description="assert only: the limit.")
    message: str | None = Field(description="assert only: shown when it fails.")


class PlanCase(_Strict):
    id: str = Field(description="Exactly the requirement id, e.g. REQ-PWR-03.")
    requirement_id: str
    description: str
    steps: list[PlanStep]


class PlanSpec(_Strict):
    name: str = Field(description="Plan name, ^[A-Za-z][A-Za-z0-9_-]{0,31}$.")
    description: str
    cases: list[PlanCase]


class Hypothesis(_Strict):
    requirement_id: str
    text: str = Field(description="Two to four sentences, grounded only in the evidence given.")
    next_check: str = Field(description="One concrete next check on the bench or the board.")


class HypothesisSet(_Strict):
    hypotheses: list[Hypothesis]


# ------------------------------------------------------------------ steps 5-6: results
class Verdict(StrEnum):
    PASS = "PASS"  # noqa: S105 - a verdict, not a secret
    FAIL = "FAIL"
    NOT_TESTED = "NOT TESTED"


class CheckResult(BaseModel):
    """One executed check (an assert or a serial.expect) with its evidence."""

    step_id: str
    criterion_id: str
    op: str
    status: str  # ok / failed / error / skipped / not_run
    measured: Any = None
    unit: str | None = None
    limit: str = ""
    measure_step_id: str | None = None
    audit_seq: int | None = None
    message: str | None = None


class CriterionResult(BaseModel):
    criterion: Criterion
    verdict: Verdict
    measured: str = "—"
    limits: str = ""
    checks: list[CheckResult] = []
    reason: str | None = None


class RequirementResult(BaseModel):
    requirement: Requirement
    verdict: Verdict
    criteria: list[CriterionResult] = []
    case_status: str | None = None
    reason: str | None = None
    hypothesis: Hypothesis | None = None
    evidence_steps: list[str] = []
    audit_seqs: list[int] = []

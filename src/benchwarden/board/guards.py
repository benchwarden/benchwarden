"""Deterministic checks on what the model returns. The model proposes; this code decides.

- `check_testability`: a requirement whose criteria need an instrument the bench does not have is
  NOT TESTED, whatever the model said.
- `check_plan`: the safety and traceability guards on a proposed plan. Every `psu.set` must stay at
  or below the lowest absolute maximum rating exposed to the supply input (from the test basis)
  and inside the policy limits (from `bench_describe`); every device, channel and test point must
  exist on the bench; every testable requirement must be covered and every check traced to a
  criterion. A violation is never repaired here: the plan is rejected, the model is re-asked once
  with the violations, and a second failure stops the pipeline before anything runs.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from benchwarden.board.bench import BenchInfo
from benchwarden.board.models import AbsoluteMaximum, Criterion, PlanCase, PlanSpec, TestBasis
from benchwarden.board.planyaml import saved_var_prefix

ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,31}$")
OP_DEVICE_TYPE = {
    "psu.set": "psu",
    "psu.output": "psu",
    "psu.measure": "psu",
    "dmm.measure": "dmm",
    "serial.write": "serial",
    "serial.read": "serial",
    "serial.expect": "serial",
}
# the policy op that authorises a plan op (serial.expect is a serial.read underneath)
POLICY_OP = {"serial.expect": "serial.read"}
INPUT_POINTS = {"input", "vin", "j1", "supply"}


@dataclass(frozen=True)
class Violation:
    code: str  # LIMIT / ABS_MAX / UNKNOWN_DEVICE / UNKNOWN_POINT / NOT_ALLOWED / TRACE / ...
    where: str  # case/step reference
    message: str

    def __str__(self) -> str:
        return f"[{self.code}] {self.where}: {self.message}"


@dataclass(frozen=True)
class SupplyLimit:
    """The ceiling for psu.set on the supply input and where each part of it comes from."""

    voltage_max: float | None
    voltage_source: str
    current_max: float | None
    current_source: str
    policy_voltage_max: float | None
    abs_max: AbsoluteMaximum | None


# ------------------------------------------------------------------ testability
def _supply_points(basis: TestBasis) -> set[str]:
    points = {p for p in INPUT_POINTS}
    points.add(basis.supply.net.lower())
    if basis.supply.test_point:
        points.add(basis.supply.test_point.lower())
    return points


def criterion_instrument(crit: Criterion, basis: TestBasis, bench: BenchInfo) -> str | None:
    """Which bench instrument measures this criterion, or None when the bench has none."""
    point = crit.point.strip()
    if crit.quantity == "dc_voltage":
        for dmm in bench.of_type("dmm"):
            if point in dmm.points and bench.op_allowed(dmm.id, "dmm.measure"):
                return f"{dmm.id} (dmm.measure {point})"
        if point.lower() in _supply_points(basis):
            for psu in bench.of_type("psu"):
                if bench.op_allowed(psu.id, "psu.measure"):
                    return f"{psu.id} (psu.measure voltage)"
        return None
    if crit.quantity == "dc_current":
        if point.lower() in _supply_points(basis):
            for psu in bench.of_type("psu"):
                if bench.op_allowed(psu.id, "psu.measure"):
                    return f"{psu.id} (psu.measure current)"
        return None
    if crit.quantity == "uart_text":
        for ser in bench.of_type("serial"):
            if bench.op_allowed(ser.id, "serial.write") and bench.op_allowed(ser.id, "serial.read"):
                return f"{ser.id} (serial)"
        return None
    return None  # frequency, other: no counter, scope or logic analyser in this version


def check_testability(basis: TestBasis, bench: BenchInfo) -> list[tuple[str, str]]:
    """Mark requirements NOT TESTED when the bench lacks an instrument for any criterion.
    Mutates `basis`; returns (requirement id, reason) for every override made."""
    overrides: list[tuple[str, str]] = []
    for req in basis.requirements:
        if not req.testable:
            continue
        if not req.criteria:
            req.testable = False
            req.untestable_reason = "No measurable criterion was extracted."
            overrides.append((req.id, req.untestable_reason))
            continue
        missing = [c for c in req.criteria if criterion_instrument(c, basis, bench) is None]
        if missing:
            c = missing[0]
            req.testable = False
            req.untestable_reason = (
                f"The bench has no instrument for {c.quantity.replace('_', ' ')} at {c.point} "
                f"(criterion {c.id})."
            )
            overrides.append((req.id, req.untestable_reason))
    return overrides


# ------------------------------------------------------------------ supply limits
def supply_limit(basis: TestBasis, bench: BenchInfo, device: str) -> SupplyLimit:
    """The lowest of: the absolute maximum ratings exposed to the supply input, and the policy
    maximum of `device`'s psu.set. Current: the policy maximum and any documented test
    constraint on the supply current."""
    exposed = [
        a
        for a in basis.absolute_maximums
        if a.max is not None
        and a.unit.strip().upper() == "V"
        and (a.exposed_to_supply or a.net.strip().lower() == basis.supply.net.strip().lower())
    ]
    lowest = min(exposed, key=lambda a: a.max or 0.0) if exposed else None
    pol = bench.psu_limits(device)
    pol_v = pol.voltage_max if pol else None
    candidates: list[tuple[float, str]] = []
    if lowest is not None and lowest.max is not None:
        candidates.append((lowest.max, f"{lowest.part} {lowest.parameter} absolute maximum"))
    if pol_v is not None:
        candidates.append((pol_v, f"policy {device} psu.set voltage max"))
    vmax, vsrc = min(candidates) if candidates else (None, "none")
    currents: list[tuple[float, str]] = []
    if pol and pol.current_limit_max is not None:
        currents.append((pol.current_limit_max, f"policy {device} psu.set current_limit max"))
    for tc in basis.test_constraints:
        if tc.unit.strip().upper() == "A" and "current" in tc.parameter.lower():
            currents.append((tc.max, f"{tc.source_doc}: {tc.parameter}"))
        elif tc.unit.strip().lower() == "ma" and "current" in tc.parameter.lower():
            currents.append((tc.max / 1000.0, f"{tc.source_doc}: {tc.parameter}"))
    imax, isrc = min(currents) if currents else (None, "none")
    return SupplyLimit(vmax, vsrc, imax, isrc, pol_v, lowest)


# ------------------------------------------------------------------ plan guards
def _ref(case: PlanCase, i: int) -> str:
    sid = case.steps[i].id
    return f"{case.id} step {i + 1}" + (f" ({sid})" if sid else "")


def check_plan(spec: PlanSpec, basis: TestBasis, bench: BenchInfo) -> list[Violation]:
    """Every guard on a proposed plan. An empty list means the plan may go to plan_validate."""
    out: list[Violation] = []
    if not ID_RE.match(spec.name):
        out.append(Violation("ID", "plan", f"plan name {spec.name!r} is not a valid identifier"))
    case_ids: set[str] = set()
    for case in spec.cases:
        if case.id in case_ids:
            out.append(Violation("ID", case.id, "duplicate case id"))
        case_ids.add(case.id)
        out += _check_case(case, basis, bench)
    # coverage: every testable requirement is planned, every criterion is checked
    planned = {c.requirement_id: c for c in spec.cases}
    for req in basis.requirements:
        if not req.testable:
            continue
        planned_case = planned.get(req.id)
        if planned_case is None:
            out.append(Violation("COVERAGE", req.id, "testable requirement has no case"))
            continue
        checked = {s.criterion_id for s in planned_case.steps if s.criterion_id}
        for crit in req.criteria:
            if crit.id not in checked:
                out.append(
                    Violation("COVERAGE", req.id, f"criterion {crit.id} has no assert/expect step")
                )
    return out


def _check_case(case: PlanCase, basis: TestBasis, bench: BenchInfo) -> list[Violation]:
    out: list[Violation] = []
    req = basis.requirement(case.requirement_id)
    if req is None:
        out.append(Violation("TRACE", case.id, f"unknown requirement {case.requirement_id}"))
    elif not req.testable:
        out.append(
            Violation("TRACE", case.id, f"{req.id} is not testable on this bench; do not plan it")
        )
    if case.id != case.requirement_id or not ID_RE.match(case.id):
        out.append(Violation("ID", case.id, "case id must equal the requirement id"))
    crit_ids = {c.id for c in req.criteria} if req else set()
    step_ids: set[str] = set()
    saved: set[str] = set()
    setpoint = False
    seen_first_output = False
    drained = False
    uses_uart = any(x.op == "serial.expect" for x in case.steps)
    for i, s in enumerate(case.steps):
        where = _ref(case, i)
        if s.id is not None:
            if not ID_RE.match(s.id):
                out.append(Violation("ID", where, f"step id {s.id!r} is not a valid identifier"))
            if s.id in step_ids:
                out.append(Violation("ID", where, f"duplicate step id {s.id}"))
            step_ids.add(s.id)
        out += _check_device(s.op, s, where, bench)
        if s.op in ("dmm.measure", "psu.measure", "serial.expect", "assert") and not s.id:
            out.append(Violation("TRACE", where, f"{s.op} needs an id for traceability"))
        if s.op == "assert" and not s.criterion_id:
            out.append(Violation("TRACE", where, "assert must name its criterion_id"))
        if s.criterion_id is not None:
            if s.op not in ("serial.expect", "assert"):
                out.append(
                    Violation("TRACE", where, "only assert and serial.expect steps check criteria")
                )
            elif s.criterion_id not in crit_ids:
                out.append(
                    Violation(
                        "TRACE", where, f"criterion {s.criterion_id} is not part of {case.id}"
                    )
                )
        match s.op:
            case "psu.set":
                out += _check_setpoint(
                    s.voltage, s.current_limit, s.device or "", where, basis, bench
                )
                setpoint = True
            case "psu.output":
                if s.enabled is None:
                    out.append(Violation("PARAMS", where, "psu.output needs enabled"))
                if not seen_first_output and s.enabled is not False:
                    out.append(
                        Violation(
                            "SEQUENCE",
                            where,
                            "each case must start by switching the supply off (psu.output "
                            "enabled false) so every requirement starts from a cold board",
                        )
                    )
                seen_first_output = True
                if s.enabled is False:
                    drained = False
                elif uses_uart and not drained:
                    out.append(
                        Violation(
                            "SEQUENCE",
                            where,
                            "read and discard the UART (serial.read) after switching off and "
                            "before switching on, so a later serial.expect can't match old output",
                        )
                    )
                if s.enabled and not setpoint:
                    out.append(
                        Violation("SEQUENCE", where, "psu.set must come before psu.output on")
                    )
            case "dmm.measure" | "psu.measure":
                prefix = saved_var_prefix(s)
                if prefix:
                    saved.add(prefix)
                if s.op == "dmm.measure" and (s.quantity or "dc_voltage") != "dc_voltage":
                    out.append(Violation("PARAMS", where, "dmm.measure supports dc_voltage only"))
            case "serial.read":
                if not s.duration_ms or s.duration_ms <= 0:
                    out.append(Violation("PARAMS", where, "serial.read needs duration_ms > 0"))
                drained = True
            case "serial.write":
                if not s.data:
                    out.append(Violation("PARAMS", where, "serial.write needs data"))
            case "serial.expect":
                if not s.pattern or not s.within_ms or s.within_ms <= 0:
                    out.append(
                        Violation("PARAMS", where, "serial.expect needs pattern and within_ms")
                    )
                elif len(s.pattern) > 200:
                    out.append(Violation("PARAMS", where, "pattern is longer than 200 characters"))
                else:
                    try:
                        re.compile(s.pattern)
                    except re.error as exc:
                        out.append(Violation("PARAMS", where, f"pattern is not a regex ({exc})"))
            case "wait":
                if not s.duration_ms or s.duration_ms <= 0:
                    out.append(Violation("PARAMS", where, "wait needs duration_ms > 0"))
            case "assert":
                if not s.var or s.compare is None or s.value is None:
                    out.append(Violation("PARAMS", where, "assert needs var, compare and value"))
                elif s.var.split(".", 1)[0] not in saved:
                    out.append(
                        Violation(
                            "TRACE", where, f"assert var {s.var} is not saved earlier in this case"
                        )
                    )
    return out


def _check_device(op: str, s: object, where: str, bench: BenchInfo) -> list[Violation]:
    kind = OP_DEVICE_TYPE.get(op)
    if kind is None:
        return []
    device = getattr(s, "device", None)
    dev = bench.devices.get(device or "")
    if dev is None:
        return [Violation("UNKNOWN_DEVICE", where, f"device {device!r} is not on this bench")]
    out: list[Violation] = []
    if dev.type != kind:
        out.append(Violation("UNKNOWN_DEVICE", where, f"{device} is a {dev.type}, not a {kind}"))
    if dev.disabled:
        out.append(Violation("UNKNOWN_DEVICE", where, f"{device} is disabled ({dev.disabled})"))
    if not bench.op_allowed(dev.id, POLICY_OP.get(op, op)):
        out.append(Violation("NOT_ALLOWED", where, f"the policy does not allow {op} on {device}"))
    channel = getattr(s, "channel", None)
    if kind == "psu" and channel not in dev.channels:
        out.append(Violation("UNKNOWN_POINT", where, f"{device} has no channel {channel!r}"))
    point = getattr(s, "point", None)
    if kind == "dmm" and point not in dev.points:
        known = ", ".join(dev.points) or "none"
        out.append(
            Violation("UNKNOWN_POINT", where, f"{device} has no test point {point!r} (has {known})")
        )
    return out


def _check_setpoint(
    voltage: float | None,
    current: float | None,
    device: str,
    where: str,
    basis: TestBasis,
    bench: BenchInfo,
) -> list[Violation]:
    out: list[Violation] = []
    lim = supply_limit(basis, bench, device)
    pol = bench.psu_limits(device)
    if voltage is None or current is None:
        return [Violation("PARAMS", where, "psu.set needs voltage and current_limit")]
    if lim.abs_max is None:
        out.append(
            Violation(
                "ABS_MAX",
                where,
                "no absolute maximum rating exposed to the supply input was extracted from the "
                "datasheets, so no supply voltage can be proven safe",
            )
        )
    elif lim.abs_max.max is not None and voltage > lim.abs_max.max:
        out.append(
            Violation(
                "ABS_MAX",
                where,
                f"{voltage:g} V is above the {lim.abs_max.max:g} V absolute maximum of "
                f"{lim.abs_max.part} {lim.abs_max.parameter}",
            )
        )
    if voltage < 0:
        out.append(Violation("LIMIT", where, f"{voltage:g} V is negative"))
    if pol is None or not pol.allow:
        out.append(
            Violation("NOT_ALLOWED", where, f"the policy does not allow psu.set on {device}")
        )
    else:
        if pol.voltage_max is not None and voltage > pol.voltage_max:
            out.append(
                Violation(
                    "LIMIT",
                    where,
                    f"{voltage:g} V is above the policy maximum of {pol.voltage_max:g} V",
                )
            )
        if pol.voltage_min is not None and voltage < pol.voltage_min:
            out.append(
                Violation(
                    "LIMIT",
                    where,
                    f"{voltage:g} V is below the policy minimum of {pol.voltage_min:g} V",
                )
            )
        if pol.current_limit_min is not None and current < pol.current_limit_min:
            out.append(
                Violation(
                    "LIMIT",
                    where,
                    f"current limit {current:g} A is below the policy minimum of "
                    f"{pol.current_limit_min:g} A",
                )
            )
    if current <= 0:
        out.append(Violation("LIMIT", where, "current limit must be above 0 A"))
    if lim.current_max is not None and current > lim.current_max:
        out.append(
            Violation(
                "LIMIT",
                where,
                f"current limit {current:g} A is above {lim.current_max:g} A "
                f"({lim.current_source})",
            )
        )
    return out

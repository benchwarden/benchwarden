"""A synthetic finished run for a plan: BenchWarden-shaped report cases and step rows, with
chosen measured values and failures. Used by the analysis and report tests."""

from __future__ import annotations

from typing import Any

from benchwarden.board.evidence import RunEvidence, StepRecord
from benchwarden.board.models import PlanSpec

OPS = {"lt": float.__lt__, "le": float.__le__, "gt": float.__gt__, "ge": float.__ge__}


def simulate(
    spec: PlanSpec,
    values: dict[str, float],
    *,
    silent: set[str] | frozenset[str] = frozenset(),
    errors: dict[str, str] | None = None,
) -> tuple[dict[str, Any], RunEvidence]:
    """Run `spec` on paper. `values`: measured value per measuring step id; `silent`: ids of
    serial.expect steps that see no output; `errors`: step id -> error code (bench error)."""
    errors = errors or {}
    cases, steps, seq = [], {}, 100
    for i, case in enumerate(spec.cases, start=1):
        rows: list[StepRecord] = []
        saved: dict[str, float] = {}
        status, failure = "passed", None
        for j, s in enumerate(case.steps):
            seq += 1
            data: dict[str, Any] = {}
            st = "ok"
            audit: int | None = seq
            if s.id in errors:
                st, failure = (
                    "error",
                    {
                        "step_id": s.id,
                        "code": errors[s.id],
                        "observed": None,
                        "message": f"{errors[s.id]} on {s.id}",
                    },
                )
            elif s.op in ("dmm.measure", "psu.measure"):
                v = values[s.id or ""]
                saved[f"{s.id}.value"] = saved[f"{s.id}.current"] = v
                if s.op == "psu.measure":
                    data = {"voltage": 12.0, "current": v}
            elif s.op == "serial.expect":
                if s.id in silent:
                    st = "failed"
                    failure = {
                        "step_id": s.id,
                        "code": "serial.expect",
                        "observed": None,
                        "message": f"no output matched {s.pattern!r}",
                    }
                else:
                    data = {"latency_ms": 212.0}
            elif s.op == "assert":
                audit = None
                v = saved[s.var or ""]
                if OPS[str(s.compare)](float(v), float(s.value)):  # type: ignore[arg-type]
                    data = {"value": v}
                else:
                    st = "failed"
                    data = {"observed": v, "message": s.message}
                    failure = {
                        "step_id": s.id,
                        "code": f"assert:{s.compare}",
                        "observed": v,
                        "message": s.message,
                    }
            elif s.op == "wait":
                audit = None
            rows.append(StepRecord(i, 1, j, s.id or s.op, s.op, st, None, audit, data))
            if st != "ok":
                status = "failed" if st == "failed" else "error"
                break
        steps[i] = rows
        cases.append(
            {
                "idx": i,
                "name": case.id,
                "status": status,
                "classification": "infrastructure"
                if status == "error"
                else ("assertion" if status == "failed" else None),
                "failure": failure,
            }
        )
    report = {
        "run": {"run_id": "run_test0001", "status": "completed", "duration_s": 42.0},
        "cases": cases,
        "safety": {
            "commands_requested": 120,
            "commands_allowed": 120,
            "commands_denied": 0,
            "limit_violations_reaching_hardware": 0,
            "safe_states": {},
        },
        "audit": {"seq_first": 1, "seq_last": seq},
    }
    return report, RunEvidence("state.db", steps)


def nominal() -> dict[str, float]:
    """Values for every measuring step id of the canned SN-B plan, all inside limits."""
    v: dict[str, float] = {}
    for sid in ("v5v0", "v5v0_9v", "v5v0_16v"):
        v[sid] = 5.012
    for sid in ("v3v3", "v3v3_9v", "v3v3_16v"):
        v[sid] = 3.297
    v["i_idle"] = 0.0312
    v["i_active"] = 0.0718
    return v

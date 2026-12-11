"""Step-level evidence of a finished run.

BenchWarden's `run_report` and `run_failures` describe a run per case (status, first failing step,
observed value). The verdict table also needs the value of every passing measurement and the
audit sequence number of every measuring command. BenchWarden stores both per step in its data
directory (`state.db`, table `steps`). The validator started that server itself, so it reads that
table read-only (SQLite `mode=ro`) after the run. Nothing is written.

If the table can't be read (a remote server, a schema change), the analysis falls back to the
case-level report and says so: passing values then show as "within limits" without a number.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class StepRecord:
    case_idx: int
    attempt: int
    idx: int
    step_id: str
    op: str | None
    status: str
    error_code: str | None
    audit_seq: int | None
    data: dict[str, Any]


@dataclass
class RunEvidence:
    source: str  # "state.db" or "report"
    steps: dict[int, list[StepRecord]]  # by case idx, last attempt only, in order

    def for_case(self, case_idx: int) -> list[StepRecord]:
        return self.steps.get(case_idx, [])

    def step(self, case_idx: int, step_id: str) -> StepRecord | None:
        rows = [r for r in self.for_case(case_idx) if r.step_id == step_id]
        return rows[-1] if rows else None


class EvidenceError(Exception):
    pass


def read_steps(data_dir: Path, run_id: str) -> RunEvidence:
    """The last attempt's step rows of every case of `run_id`. Raises EvidenceError."""
    db = data_dir / "state.db"
    if not db.is_file():
        raise EvidenceError(f"{db} does not exist.")
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)
    except sqlite3.Error as exc:
        raise EvidenceError(f"{db} can't be opened read-only ({exc}).") from None
    try:
        rows = con.execute(
            "SELECT case_idx, attempt, idx, step_id, op, status, error_code, audit_seq, data "
            "FROM steps WHERE run_id = ? ORDER BY case_idx, attempt, idx",
            (run_id,),
        ).fetchall()
    except sqlite3.Error as exc:
        raise EvidenceError(f"The steps of {run_id} can't be read ({exc}).") from None
    finally:
        con.close()
    by_case: dict[int, list[StepRecord]] = {}
    last_attempt: dict[int, int] = {}
    records: list[StepRecord] = []
    for case_idx, attempt, idx, step_id, op, status, code, seq, data in rows:
        try:
            parsed = json.loads(data) if data else {}
        except ValueError:
            parsed = {}
        rec = StepRecord(
            int(case_idx),
            int(attempt),
            int(idx),
            str(step_id),
            op,
            str(status),
            code,
            int(seq) if seq is not None else None,
            parsed if isinstance(parsed, dict) else {},
        )
        records.append(rec)
        last_attempt[rec.case_idx] = max(last_attempt.get(rec.case_idx, 0), rec.attempt)
    for rec in records:
        if rec.attempt == last_attempt[rec.case_idx] and rec.idx < 1000:  # 1000+: recover steps
            by_case.setdefault(rec.case_idx, []).append(rec)
    return RunEvidence("state.db", by_case)

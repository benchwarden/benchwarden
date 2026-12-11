"""The stored validation jobs of a board, read from `runs/<stamp>/` (services/boards.py writes
`job.json`, the pipeline writes `results.json` and the report files).

A job counts for a revision's grid, findings and report only when it finished and its results
hold at least one PASS or FAIL (Ruling 16). A job that tested nothing (a denied plan approval
still reaches the report step and writes every criterion NOT TESTED) never replaces a revision's
last real job.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from benchwarden.board.findings import JobResults
from benchwarden.board.models import RequirementResult, Verdict
from benchwarden.board.revisions import job_revision

JobRecord = tuple[dict[str, Any], Path]  # job.json and the job's folder


def finished_jobs(board_dir: Path) -> dict[str, list[JobRecord]]:
    """The stored records of the board's finished jobs per revision label, oldest first.
    Running and failed jobs are left out here; a finished job that tested nothing is left out
    when its results are loaded (`load_counting`)."""
    out: dict[str, list[JobRecord]] = {}
    runs = board_dir / "runs"
    if not runs.is_dir():
        return out
    for f in runs.glob("*/job.json"):
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or data.get("status") != "finished":
            continue
        if not isinstance(data.get("id"), str):
            continue
        out.setdefault(job_revision(data, board_dir), []).append((data, f.parent))
    for records in out.values():
        records.sort(key=lambda r: (str(r[0].get("started_at", "")), r[1].name))
    return out


def tested_anything(results: list[RequirementResult]) -> bool:
    """True when at least one criterion is PASS or FAIL (Ruling 16)."""
    return any(c.verdict in (Verdict.PASS, Verdict.FAIL) for r in results for c in r.criteria)


def load_results(out_dir: Path) -> list[RequirementResult] | None:
    """The results.json of a job folder; None when it is missing or unreadable."""
    try:
        rows = json.loads((out_dir / "results.json").read_text(encoding="utf-8"))
        if not isinstance(rows, list):
            return None
        return [RequirementResult.model_validate(row) for row in rows]
    except (OSError, ValueError):  # pydantic's ValidationError is a ValueError
        return None


def load_counting(record: JobRecord) -> JobResults | None:
    """The job's results; None when results.json is missing or unreadable, or when the job
    tested nothing (`tested_anything`)."""
    data, out_dir = record
    results = load_results(out_dir)
    if results is None or not tested_anything(results):
        return None
    return JobResults(str(data["id"]), str(data.get("started_at", "")), results)


def latest_counting(records: list[JobRecord]) -> tuple[JobResults, JobRecord] | None:
    """The latest of the records that counts, with its record."""
    for record in reversed(records):
        job = load_counting(record)
        if job is not None:
            return job, record
    return None


def counting_jobs(records: list[JobRecord]) -> list[JobResults]:
    """The results of the records that count, in the records' order."""
    loaded = (load_counting(record) for record in records)
    return [job for job in loaded if job is not None]


__all__ = [
    "JobRecord",
    "counting_jobs",
    "finished_jobs",
    "latest_counting",
    "load_counting",
    "load_results",
    "tested_anything",
]

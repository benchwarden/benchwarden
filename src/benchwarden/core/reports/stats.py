"""Bench usage statistics (RPT-3): `benchwarden stats [--week]`.

From the runs in the store and the audit log: run hours, unattended hours, hours inside each
of the policy's time windows (e.g. `nights_and_weekends`, ADR-0019), runs by status, runs
completed, and commands denied by reason code. Window overlap is measured in one-minute steps.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from benchwarden.core.policy.windows import WindowSpan, window_active
from benchwarden.core.store import RunRow

STEP = timedelta(minutes=1)


def _overlap_hours(
    start: datetime, end: datetime, spans: Sequence[WindowSpan], tz: ZoneInfo
) -> float:
    minutes = 0
    t = start
    while t < end:
        if window_active(spans, tz, t):
            minutes += 1
        t += STEP
    return round(minutes / 60, 3)


def usage(
    runs: Iterable[RunRow],
    records: Iterable[Mapping[str, Any]],
    windows: Mapping[str, Sequence[WindowSpan]],
    tz: ZoneInfo | None,
    *,
    since: datetime | None = None,
    until: datetime | None = None,
) -> dict[str, Any]:
    """Statistics over runs started in [since, until) and audit records in that range."""
    run_hours = unattended_hours = 0.0
    by_window: dict[str, float] = dict.fromkeys(windows, 0.0)
    statuses: Counter[str] = Counter()
    for run in runs:
        if run.started_at is None:
            statuses[run.status] += 1
            continue
        if (since and run.started_at < since) or (until and run.started_at >= until):
            continue
        statuses[run.status] += 1
        end = run.finished_at or run.started_at
        hours = (end - run.started_at).total_seconds() / 3600
        run_hours += hours
        if run.unattended:
            unattended_hours += hours
        if tz is not None:
            for name, spans in windows.items():
                by_window[name] += _overlap_hours(run.started_at, end, spans, tz)
    denied: Counter[str] = Counter()
    for rec in records:
        if rec.get("kind") != "decision":
            continue
        ts = rec.get("ts")
        if ts and (since or until):
            at = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            if (since and at < since) or (until and at >= until):
                continue
        decision = rec.get("decision") or {}
        if decision.get("outcome") == "deny":
            for reason in decision.get("reasons") or []:
                denied[str(reason.get("code"))] += 1
    return {
        "since": since.isoformat() if since else None,
        "until": until.isoformat() if until else None,
        "run_hours": round(run_hours, 3),
        "unattended_hours": round(unattended_hours, 3),
        "window_hours": {k: round(v, 3) for k, v in by_window.items()},
        "runs_by_status": dict(sorted(statuses.items())),
        "runs_completed": statuses.get("completed", 0),
        "denials_by_code": dict(sorted(denied.items())),
    }

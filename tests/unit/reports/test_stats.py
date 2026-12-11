"""Bench usage statistics (RPT-3) on fixture rows."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from benchwarden.core.policy.windows import WindowSpan
from benchwarden.core.reports.stats import usage
from benchwarden.core.store import RunRow

BERLIN = ZoneInfo("Europe/Berlin")
NIGHTS = {"nights": [WindowSpan(frozenset(range(7)), 20 * 60, 1440)]}  # 20:00-24:00 daily


def run(
    rid: str, status: str, start: datetime | None, hours: float, *, unattended: bool = True
) -> RunRow:
    end = start + timedelta(hours=hours) if start else None
    return RunRow(
        rid,
        "sha256:x",
        status,
        unattended,
        "a",
        start or datetime(2026, 1, 1, tzinfo=UTC),
        started_at=start,
        finished_at=end,
    )


def decision(ts: str, outcome: str, *codes: str) -> dict[str, object]:
    return {
        "kind": "decision",
        "ts": ts,
        "decision": {"outcome": outcome, "reasons": [{"code": c} for c in codes]},
    }


def test_usage() -> None:
    evening = datetime(2026, 10, 5, 17, 0, tzinfo=UTC)  # 19:00 Berlin
    runs = [
        run("r1", "completed", evening, 2.0),  # 19:00-21:00 Berlin: 1 h in the window
        run("r2", "error", evening + timedelta(days=1), 0.5, unattended=False),  # 19:00-19:30
        run("r3", "rejected", None, 0),
        run("r4", "completed", evening - timedelta(days=30), 1.0),  # before `since`
    ]
    records = [
        decision("2026-10-05T17:10:00Z", "deny", "LIMIT_EXCEEDED"),
        decision("2026-10-05T17:11:00Z", "deny", "LIMIT_EXCEEDED", "INTERLOCK"),
        decision("2026-10-05T17:12:00Z", "allow"),
        decision("2026-09-01T10:00:00Z", "deny", "RATE_LIMITED"),  # before `since`
        {"kind": "result", "ts": "2026-10-05T17:12:01Z"},
    ]
    out = usage(runs, records, NIGHTS, BERLIN, since=evening - timedelta(days=7))
    assert out["run_hours"] == 2.5 and out["unattended_hours"] == 2.0
    assert out["window_hours"] == {"nights": 1.0}
    assert out["runs_by_status"] == {"completed": 1, "error": 1, "rejected": 1}
    assert out["runs_completed"] == 1
    assert out["denials_by_code"] == {"INTERLOCK": 1, "LIMIT_EXCEEDED": 2}
    assert out["until"] is None and out["since"].startswith("2026-09-28")


def test_usage_without_windows_or_range() -> None:
    out = usage([run("r", "completed", datetime(2026, 10, 5, tzinfo=UTC), 1.0)], [], {}, None)
    assert out["run_hours"] == 1.0 and out["window_hours"] == {} and out["runs_completed"] == 1

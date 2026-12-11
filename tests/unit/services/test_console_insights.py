"""ConsoleService.insights and GET /admin/insights: bench use, days per revision, denials."""

from __future__ import annotations

import json
import shutil
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from benchwarden.board.run import EXAMPLE_BOARD
from benchwarden.clock import FakeClock
from benchwarden.core.audit import AuditKind
from benchwarden.errors import ReasonCode
from benchwarden.serve import build_http_app
from benchwarden.services.admin import AdminService
from benchwarden.services.bench import BenchRuntime, ServiceError
from benchwarden.services.boards import BoardsService
from benchwarden.services.console import MAX_INSIGHT_DAYS, ConsoleService, parse_days
from tests.integration.conftest import make_project, start
from tests.mcp_server.test_http_app import admin_token, agent_token, bearer
from tests.unit.audit.helpers import ACTUATION, ALLOW, DENY
from tests.unit.services.test_console_overview import APPROVAL, _job, add_run, decide

WHO = "lab-admin"
AGENT = "claude-agent"
# Monday 2026-10-05 00:00 UTC: a 7-day window holds each hour of the week exactly once
NOW = datetime(2026, 10, 5, 0, 0, tzinfo=UTC)
EARLY = datetime(2026, 9, 1, 0, 0, tzinfo=UTC)


@pytest.fixture
def rt(tmp_path: Path) -> Iterator[BenchRuntime]:
    """A bench whose clock starts at 2026-09-01 00:00 UTC; tests move it to NOW."""
    runtime = start(make_project(tmp_path), tmp_path / "data", clock=FakeClock(EARLY, 100.0))
    yield runtime
    runtime.shutdown()


def svc(rt: BenchRuntime) -> ConsoleService:
    admin = AdminService(rt)
    return ConsoleService(rt, admin, BoardsService(rt, admin))


def move_to(rt: BenchRuntime, when: datetime) -> None:
    assert isinstance(rt.clock, FakeClock)
    rt.clock.advance(when - rt.clock.now_utc())


def day(d: int, hour: int, minute: int = 0) -> datetime:
    """A time in the week before NOW: Monday 28 Sep is d=0, Sunday 4 Oct is d=6."""
    return datetime(2026, 9, 28, hour, minute, tzinfo=UTC) + timedelta(days=d)


def busy_cells(grid: list[list[float | None]]) -> dict[tuple[int, int], float]:
    return {(d, h): v for d, row in enumerate(grid) for h, v in enumerate(row) if v}


# ------------------------------------------------------------------ the brief's tests
def test_a_tuesday_run_from_two_to_four_fills_two_cells(rt: BenchRuntime) -> None:
    add_run(rt, "run_a", day(1, 2), day(1, 4))
    move_to(rt, NOW)
    out = svc(rt).insights(WHO, days=7)
    grid = out["hour_of_week"]
    assert len(grid) == 7 and all(len(row) == 24 for row in grid)
    assert busy_cells(grid) == {(1, 2): 1.0, (1, 3): 1.0}
    assert out["bench_hours_per_week"] == 2.0


def test_a_night_run_has_night_share_one(rt: BenchRuntime) -> None:
    add_run(rt, "run_a", day(1, 2), day(1, 4))
    move_to(rt, NOW)
    assert svc(rt).insights(WHO, days=7)["night_or_weekend_share"] == 1.0


def test_denied_commands_grouped_by_code_and_rule(rt: BenchRuntime) -> None:
    add_run(rt, "run_a", day(0, 9), day(0, 10))
    decide(rt, "run_a", DENY)  # 2026-09-01: before the window
    move_to(rt, day(0, 9))
    no_rule = {
        "outcome": "deny",
        "reasons": [{"code": "MODE_FORBIDS", "message": "observe", "rule_id": "", "details": {}}],
        "policy_hash": "sha256:" + "cd" * 32,
    }
    not_allowed = {
        "outcome": "deny",
        "reasons": [
            {"code": "NOT_ALLOWED", "message": "no", "rule_id": "devices.relay1", "details": {}}
        ],
        "policy_hash": "sha256:" + "cd" * 32,
    }
    for decision in (DENY, DENY, DENY, not_allowed, no_rule, ALLOW, APPROVAL):
        decide(rt, "run_a", decision)
    move_to(rt, NOW)
    out = svc(rt).insights(WHO, days=7)
    assert out["denied_by_rule"] == [
        {"code": "LIMIT_EXCEEDED", "rule": "x", "count": 3},
        {"code": "MODE_FORBIDS", "rule": None, "count": 1},
        {"code": "NOT_ALLOWED", "rule": "devices.relay1", "count": 1},
    ]
    assert out["denied"] == 5


def _sign(revision_dir: Path, job_id: str, released_at: str | None) -> None:
    folder = revision_dir / "signed" / "1"
    folder.mkdir(parents=True)
    entry = {"by": "Ana", "token_id": "tok_a", "sha256": "ab" * 32}
    signatures = [{**entry, "role": "validated", "at": "2026-10-02T10:00:00+00:00"}]
    if released_at is not None:
        signatures.append(
            {**entry, "role": "released", "by": "Ben", "token_id": "tok_b", "at": released_at}
        )
    data = {"job_id": job_id, "signatures": signatures}
    (folder / "signature.json").write_text(json.dumps(data), encoding="utf-8")


@pytest.fixture
def board(rt: BenchRuntime) -> Path:
    target = rt.data_dir / "boards" / "sn-b"
    shutil.copytree(EXAMPLE_BOARD, target, ignore=shutil.ignore_patterns("bench"))
    return target


def test_days_per_revision_end_at_released_when_signed(rt: BenchRuntime, board: Path) -> None:
    # rev-c: first job starts 2026-10-01 08:30, released 2026-10-03 08:30; rev-b has no job
    _job(board, "job_0000000000c1", "rev-c", datetime(2026, 10, 1, 9, 0, tzinfo=UTC))
    _sign(board / "revisions" / "rev-c", "job_0000000000c1", "2026-10-03T08:30:00+00:00")
    move_to(rt, NOW)
    out = svc(rt).insights(WHO, days=7)
    assert out["days_per_revision"] == [
        {"board_id": "sn-b", "revision": "rev-c", "days": 2.0, "ended": "released"}
    ]


# ------------------------------------------------------------------ days per revision
def test_an_unreleased_revision_ends_at_its_last_job(rt: BenchRuntime, board: Path) -> None:
    # validated but not released: still the last job's end
    _job(board, "job_00000000000b", "rev-b", datetime(2026, 9, 20, 9, 0, tzinfo=UTC))
    _job(board, "job_0000000000b2", "rev-b", datetime(2026, 9, 22, 9, 0, tzinfo=UTC))
    _sign(board / "revisions" / "rev-b", "job_0000000000b2", None)
    move_to(rt, NOW)
    rows = svc(rt).insights(WHO, days=28)["days_per_revision"]
    # 2026-09-20 08:30 to 2026-09-22 09:00: 2 days and 30 minutes
    assert rows == [{"board_id": "sn-b", "revision": "rev-b", "days": 2.02, "ended": "last_job"}]


def test_only_revisions_whose_span_touches_the_window(rt: BenchRuntime, board: Path) -> None:
    _job(board, "job_00000000000b", "rev-b", datetime(2026, 9, 20, 9, 0, tzinfo=UTC))
    _job(board, "job_0000000000c1", "rev-c", datetime(2026, 10, 1, 9, 0, tzinfo=UTC))
    move_to(rt, NOW)
    week = svc(rt).insights(WHO, days=7)["days_per_revision"]
    assert [r["revision"] for r in week] == ["rev-c"]
    month = svc(rt).insights(WHO, days=28)["days_per_revision"]
    assert [r["revision"] for r in month] == ["rev-b", "rev-c"]


def test_a_released_job_older_than_the_latest_draft_is_not_the_end(
    rt: BenchRuntime, board: Path
) -> None:
    # draft 1 was released; a later job starts draft 2, unsigned: the revision is open again
    _job(board, "job_0000000000c1", "rev-c", datetime(2026, 10, 1, 9, 0, tzinfo=UTC))
    _sign(board / "revisions" / "rev-c", "job_0000000000c1", "2026-10-02T08:30:00+00:00")
    _job(board, "job_0000000000c2", "rev-c", datetime(2026, 10, 3, 8, 30, tzinfo=UTC))
    move_to(rt, NOW)
    rows = svc(rt).insights(WHO, days=7)["days_per_revision"]
    assert rows == [{"board_id": "sn-b", "revision": "rev-c", "days": 2.0, "ended": "last_job"}]


# ------------------------------------------------------------------ hour of week, bench hours
def test_overlapping_runs_count_once(rt: BenchRuntime) -> None:
    add_run(rt, "run_a", day(1, 2), day(1, 4))
    add_run(rt, "run_b", day(1, 3), day(1, 5))
    move_to(rt, NOW)
    out = svc(rt).insights(WHO, days=7)
    assert busy_cells(out["hour_of_week"]) == {(1, 2): 1.0, (1, 3): 1.0, (1, 4): 1.0}
    assert out["bench_hours_per_week"] == 3.0


def test_runs_are_clipped_to_the_window_and_a_running_run_ends_now(rt: BenchRuntime) -> None:
    add_run(rt, "run_old", day(-1, 23), day(0, 1))  # Sunday 23:00 to Monday 01:00
    add_run(rt, "run_now", day(6, 23, 30), None, status="running")  # Sunday 23:30, still going
    add_run(rt, "run_lost", day(2, 10), None, status="aborted")  # final, no end: adds nothing
    move_to(rt, NOW)
    out = svc(rt).insights(WHO, days=7)
    assert busy_cells(out["hour_of_week"]) == {(0, 0): 1.0, (6, 23): 0.5}
    assert out["bench_hours_per_week"] == 1.5


def test_a_share_is_over_every_occurrence_of_the_hour(rt: BenchRuntime) -> None:
    # 28 days hold four Tuesdays: one busy Tuesday 02:00 to 03:00 is a quarter of that hour
    add_run(rt, "run_a", day(1, 2), day(1, 3))
    move_to(rt, NOW)
    out = svc(rt).insights(WHO, days=28)
    assert busy_cells(out["hour_of_week"]) == {(1, 2): 0.25}
    assert out["bench_hours_per_week"] == 0.25


def test_night_or_weekend_share(rt: BenchRuntime) -> None:
    add_run(rt, "run_day", day(2, 10), day(2, 12))  # Wednesday daytime
    add_run(rt, "run_sat", day(5, 12), day(5, 13))  # Saturday noon
    add_run(rt, "run_eve", day(3, 17), day(3, 19))  # Thursday 17:00 to 19:00: half at night
    move_to(rt, NOW)
    out = svc(rt).insights(WHO, days=7)
    assert out["night_or_weekend_share"] == pytest.approx(2 / 5)
    assert out["bench_hours_per_week"] == 5.0


def test_no_busy_time_has_no_share(rt: BenchRuntime) -> None:
    move_to(rt, NOW)
    out = svc(rt).insights(WHO, days=7)
    assert out["night_or_weekend_share"] is None
    assert out["bench_hours_per_week"] == 0.0
    assert busy_cells(out["hour_of_week"]) == {}
    assert out["days_per_revision"] == [] and out["denied_by_rule"] == []
    assert out["days"] == 7
    assert out["until"] == "2026-10-05T00:00:00Z"
    assert out["since"] == "2026-09-28T00:00:00Z"


# ------------------------------------------------------------------ days and access
def test_days_outside_one_to_365_are_refused(rt: BenchRuntime) -> None:
    for bad in (0, -1, MAX_INSIGHT_DAYS + 1):
        with pytest.raises(ServiceError) as err:
            svc(rt).insights(WHO, days=bad)
        assert err.value.code is ReasonCode.INVALID_PARAMS
        assert err.value.hint


def test_parse_days() -> None:
    assert parse_days(None) == 28
    assert parse_days("") == 28
    assert parse_days("7") == 7
    for bad in ("abc", "1.5", "0", "366", "9" * 5000, "\u0663"):
        with pytest.raises(ServiceError) as err:
            parse_days(bad)
        assert err.value.code is ReasonCode.INVALID_PARAMS
        assert err.value.hint


def test_insights_need_an_admin(rt: BenchRuntime) -> None:
    with pytest.raises(ServiceError) as err:
        svc(rt).insights(AGENT, days=7)
    assert err.value.code is ReasonCode.ROLE_FORBIDS


def test_insights_route(rt: BenchRuntime) -> None:
    move_to(rt, NOW)
    app = build_http_app(rt, "127.0.0.1", 7341)
    with TestClient(app, base_url="http://127.0.0.1:7341") as c:
        assert c.get("/admin/insights").status_code == 401
        assert c.get("/admin/insights", headers=bearer(agent_token(rt))).status_code == 403
        ok = c.get("/admin/insights", headers=bearer(admin_token(rt)))
        assert ok.status_code == 200
        assert ok.headers["cache-control"] == "no-store"
        assert ok.json()["days"] == 28
        week = c.get("/admin/insights?days=7", headers=bearer(admin_token(rt)))
        assert week.json()["since"] == "2026-09-28T00:00:00Z"
        for bad in ("0", "366", "a-month"):
            refused = c.get(f"/admin/insights?days={bad}", headers=bearer(admin_token(rt)))
            assert refused.status_code == 400
            assert refused.json()["code"] == "INVALID_PARAMS"
            assert refused.json()["hint"]


def test_a_damaged_signature_leaves_its_revision_out(rt: BenchRuntime, board: Path) -> None:
    # a damaged signature.json must never read as "not released"
    _job(board, "job_0000000000c1", "rev-c", datetime(2026, 10, 1, 9, 0, tzinfo=UTC))
    folder = board / "revisions" / "rev-c" / "signed" / "1"
    folder.mkdir(parents=True)
    (folder / "signature.json").write_text("{not json", encoding="utf-8")
    move_to(rt, NOW)
    assert svc(rt).insights(WHO, days=7)["days_per_revision"] == []


def test_a_deny_without_a_reason_groups_under_no_code(rt: BenchRuntime) -> None:
    move_to(rt, day(0, 9))
    decide(rt, "run_a", {"outcome": "deny", "reasons": [], "policy_hash": "sha256:" + "cd" * 32})
    move_to(rt, NOW)
    out = svc(rt).insights(WHO, days=7)
    assert out["denied_by_rule"] == [{"code": None, "rule": None, "count": 1}]
    assert out["denied"] == 1


def test_days_must_be_an_int(rt: BenchRuntime) -> None:
    for bad in (True, 7.0, "7"):
        with pytest.raises(ServiceError):
            svc(rt).insights(WHO, days=bad)  # type: ignore[arg-type]


# ------------------------------------------------------------------ fix round 1
def _failed_job(board: Path, job_id: str, revision: str, started: datetime) -> None:
    """A job that failed before it wrote any results: job.json only."""
    out = board / "runs" / started.strftime("%Y%m%d-%H%M%S")
    out.mkdir(parents=True)
    record = {
        "id": job_id,
        "board_id": board.name,
        "revision": revision,
        "status": "failed",
        "started_at": started.isoformat(),
        "finished_at": (started + timedelta(minutes=5)).isoformat(),
        "error": "RuntimeError: the bench went away",
    }
    (out / "job.json").write_text(json.dumps(record), encoding="utf-8")


def test_days_per_revision_start_at_an_earlier_failed_job(rt: BenchRuntime, board: Path) -> None:
    # Ruling 33: the failed job read the documents first, on 2026-09-30 08:00
    _failed_job(board, "job_0000000000f1", "rev-c", datetime(2026, 9, 30, 8, 0, tzinfo=UTC))
    _job(board, "job_0000000000c1", "rev-c", datetime(2026, 10, 1, 9, 0, tzinfo=UTC))
    _sign(board / "revisions" / "rev-c", "job_0000000000c1", "2026-10-03T08:30:00+00:00")
    move_to(rt, NOW)
    rows = svc(rt).insights(WHO, days=7)["days_per_revision"]
    # 2026-09-30 08:00 to the release on 2026-10-03 08:30: 3 days and 30 minutes
    assert rows == [{"board_id": "sn-b", "revision": "rev-c", "days": 3.02, "ended": "released"}]


def test_a_revision_with_only_a_failed_job_is_left_out(rt: BenchRuntime, board: Path) -> None:
    _failed_job(board, "job_0000000000f1", "rev-c", datetime(2026, 9, 30, 8, 0, tzinfo=UTC))
    move_to(rt, NOW)
    assert svc(rt).insights(WHO, days=7)["days_per_revision"] == []


def test_hours_the_window_never_holds_are_null(rt: BenchRuntime) -> None:
    move_to(rt, NOW)  # one day: Sunday 4 Oct only
    grid = svc(rt).insights(WHO, days=1)["hour_of_week"]
    assert all(v is None for row in grid[:6] for v in row)
    assert grid[6] == [0.0] * 24


def test_a_mid_hour_now(rt: BenchRuntime) -> None:
    # now is Monday 00:30: Monday 00:00 to 01:00 is held twice for half an hour, one hour in all
    add_run(rt, "run_now", NOW, None, status="running")
    move_to(rt, NOW + timedelta(minutes=30))
    out = svc(rt).insights(WHO, days=7)
    assert out["since"] == "2026-09-28T00:30:00Z" and out["until"] == "2026-10-05T00:30:00Z"
    assert busy_cells(out["hour_of_week"]) == {(0, 0): 0.5}
    assert out["bench_hours_per_week"] == 0.5


def test_a_run_across_the_week_boundary_inside_the_window(rt: BenchRuntime) -> None:
    # Sunday 27 Sep 23:00 to Monday 28 Sep 01:00, inside a 14-day window (two of each hour)
    add_run(rt, "run_a", day(-1, 23), day(0, 1))
    move_to(rt, NOW)
    out = svc(rt).insights(WHO, days=14)
    assert busy_cells(out["hour_of_week"]) == {(6, 23): 0.5, (0, 0): 0.5}
    assert out["bench_hours_per_week"] == 1.0
    assert out["night_or_weekend_share"] == 1.0


def test_a_denied_run_start_is_not_a_bench_command(rt: BenchRuntime) -> None:
    move_to(rt, day(0, 9))
    start_cmd = {**ACTUATION, "op": "run.start", "device": None, "channel": None, "params": {}}
    rt.audit.append(AuditKind.DECISION, principal=AGENT, command=start_cmd, decision=DENY)
    move_to(rt, NOW)
    out = svc(rt).insights(WHO, days=7)
    assert out["denied"] == 0 and out["denied_by_rule"] == []


def test_a_deny_with_two_reasons_counts_under_both_and_once_in_total(rt: BenchRuntime) -> None:
    move_to(rt, day(0, 9))
    two = {
        "outcome": "deny",
        "reasons": [
            {"code": "LIMIT_EXCEEDED", "message": "v", "rule_id": "limits.voltage", "details": {}},
            {"code": "LIMIT_EXCEEDED", "message": "i", "rule_id": "limits.current", "details": {}},
            {"code": "LIMIT_EXCEEDED", "message": "v", "rule_id": "limits.voltage", "details": {}},
        ],
        "policy_hash": "sha256:" + "cd" * 32,
    }
    decide(rt, "run_a", two)
    move_to(rt, NOW)
    out = svc(rt).insights(WHO, days=7)
    assert out["denied"] == 1
    assert out["denied_by_rule"] == [
        {"code": "LIMIT_EXCEEDED", "rule": "limits.current", "count": 1},
        {"code": "LIMIT_EXCEEDED", "rule": "limits.voltage", "count": 1},
    ]

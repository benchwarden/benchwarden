"""ConsoleService.overview and GET /admin/overview: the Today screen's window and queue."""

from __future__ import annotations

import json
import shutil
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import pytest
from starlette.testclient import TestClient

from benchwarden.board import guards
from benchwarden.board.analyse import analyse
from benchwarden.board.bench import parse_describe
from benchwarden.board.fake import snb_plan, snb_test_basis
from benchwarden.board.run import EXAMPLE_BOARD
from benchwarden.clock import FakeClock
from benchwarden.core.audit import AuditKind
from benchwarden.core.store import CaseRow, PlanRow, RunRow, StepRow
from benchwarden.errors import ReasonCode
from benchwarden.serve import build_http_app
from benchwarden.services.admin import AdminService
from benchwarden.services.bench import BenchRuntime, ServiceError
from benchwarden.services.boards import BoardsService
from benchwarden.services.console import (
    MAX_WINDOW_DAYS,
    ConsoleService,
    _finding_item,
    parse_since,
)
from benchwarden.services.tokens import Actor
from tests.integration.conftest import make_project, start
from tests.mcp_server.test_http_app import admin_token, agent_token, bearer
from tests.unit.audit.helpers import ACTUATION, ALLOW, DENY
from tests.unit.board.conftest import snb_describe
from tests.unit.board.runsim import nominal, simulate

WHO = "lab-admin"
AGENT = "claude-agent"
EVENING = datetime(2026, 10, 1, 16, 0, tzinfo=UTC)
APPROVAL = {
    "outcome": "approval_required",
    "reasons": [{"code": "APPROVAL_REQUIRED", "message": "ask", "rule_id": "y", "details": {}}],
    "policy_hash": "sha256:" + "cd" * 32,
}


@pytest.fixture
def rt(tmp_path: Path) -> Iterator[BenchRuntime]:
    """A bench whose clock reads 2026-10-02 12:00 UTC."""
    runtime = start(make_project(tmp_path), tmp_path / "data")
    yield runtime
    runtime.shutdown()


@pytest.fixture
def evening(tmp_path: Path) -> Iterator[BenchRuntime]:
    """A bench whose clock starts at 2026-10-01 16:00 UTC, before the default window."""
    runtime = start(make_project(tmp_path), tmp_path / "data", clock=FakeClock(EVENING, 100.0))
    yield runtime
    runtime.shutdown()


def svc(rt: BenchRuntime) -> ConsoleService:
    admin = AdminService(rt)
    return ConsoleService(rt, admin, BoardsService(rt, admin))


def clock(rt: BenchRuntime) -> FakeClock:
    assert isinstance(rt.clock, FakeClock)
    return rt.clock


def at(hour: int, minute: int = 0, day: int = 1) -> datetime:
    return datetime(2026, 10, day, hour, minute, tzinfo=UTC)


def move_to(rt: BenchRuntime, when: datetime) -> None:
    clock(rt).advance(when - rt.clock.now_utc())


def add_run(
    rt: BenchRuntime,
    run_id: str,
    started: datetime | None,
    finished: datetime | None,
    *,
    first: int | None = None,
    last: int | None = None,
    status: str = "completed",
) -> None:
    rt.store.add_plan(PlanRow("sha256:p", "p", "", {}, EVENING))
    rt.store.add_run(
        RunRow(
            run_id,
            "sha256:p",
            status,
            False,
            AGENT,
            started or EVENING,
            started_at=started,
            finished_at=finished,
            audit_seq_first=first,
            audit_seq_last=last,
        )
    )


def decide(rt: BenchRuntime, run_id: str, decision: dict[str, Any]) -> int:
    rec = rt.audit.append(
        AuditKind.DECISION, principal=AGENT, run_id=run_id, command=ACTUATION, decision=decision
    )
    return rec.seq


def executed(rt: BenchRuntime, run_id: str, decision_seq: int) -> int:
    rec = rt.audit.append(
        AuditKind.RESULT,
        principal=AGENT,
        run_id=run_id,
        command=ACTUATION,
        result={"ok": True, "error_code": None, "decision_seq": decision_seq},
    )
    return rec.seq


def add_steps(rt: BenchRuntime, run_id: str, n: int, when: datetime) -> None:
    rt.store.put_case(CaseRow(run_id, 0, "case", "passed", started_at=when))
    for i in range(n):
        rt.store.add_step(
            StepRow(run_id, 0, 1, i, f"s{i}", "ok", op="psu.set", started_at=when, finished_at=when)
        )


def night_run(rt: BenchRuntime) -> tuple[int, int]:
    """Run B: 19:00 to 21:00 UTC on 2026-10-01, two allowed commands, one denied and one that
    waits for approval, three steps. Returns the run's audit range."""
    move_to(rt, at(19))
    add_run(rt, "run_b", at(19), at(21))
    first = decide(rt, "run_b", ALLOW)
    executed(rt, "run_b", first)
    second = decide(rt, "run_b", ALLOW)
    executed(rt, "run_b", second)
    decide(rt, "run_b", DENY)
    last = decide(rt, "run_b", APPROVAL)
    add_steps(rt, "run_b", 3, at(19, 5))
    rt.store.update_run("run_b", audit_seq_first=first, audit_seq_last=last)
    move_to(rt, at(21))
    return first, last


def test_overview_window_counts(evening: BenchRuntime) -> None:
    rt = evening
    add_run(rt, "run_a", at(16), at(17))
    seq = decide(rt, "run_a", ALLOW)  # 16:00: before the window
    last = executed(rt, "run_a", seq)
    add_steps(rt, "run_a", 5, at(16, 5))
    rt.store.update_run("run_a", audit_seq_first=seq, audit_seq_last=last)
    move_to(rt, at(17))
    night_run(rt)
    move_to(rt, at(7, day=2))

    data = svc(rt).overview(WHO, None)

    assert data["since"] == "2026-10-01T18:00:00Z"
    assert data["until"] == "2026-10-02T07:00:00Z"
    assert data["runs_started"] == 1
    assert data["runs_finished"] == 1
    assert data["steps"] == 3
    assert data["commands"] == {
        "requested": 4,
        "allowed": 2,
        "denied": 1,
        "approval_required": 1,
    }
    c = data["commands"]
    assert c["requested"] == c["allowed"] + c["denied"] + c["approval_required"]
    assert data["limit_violations_reaching_hardware"] == 0
    assert data["bench_hours_busy"] == 2.0
    json.dumps(data)  # plain JSON


def test_limit_violations_are_the_run_reports_number(evening: BenchRuntime) -> None:
    """A run wholly inside the window counts exactly its report's figure."""
    rt = evening
    move_to(rt, at(19))
    denied = decide(rt, "run_b", DENY)
    executed(rt, "run_b", denied)  # executed without an allow before it
    last = rt.audit.append(
        AuditKind.SAFE_STATE, event="triggered", details={"trigger": "monitor_violation"}
    ).seq
    move_to(rt, at(20))
    add_run(rt, "run_b", at(19), at(20), first=denied, last=last)
    move_to(rt, at(7, day=2))

    report = rt.runs.report_data("run_b")["safety"]["limit_violations_reaching_hardware"]
    assert report == 2
    assert svc(rt).overview(WHO, None)["limit_violations_reaching_hardware"] == report


def test_violations_before_since_are_not_the_windows(evening: BenchRuntime) -> None:
    """Ruling 20: a run from 17:00 to 19:00 with violations at 17:00 adds none to the window
    from 18:00. Its allowed command executed at 18:30 is still authorized by the 17:00 allow."""
    rt = evening
    move_to(rt, at(17))
    add_run(rt, "run_x", at(17), at(19))
    denied = decide(rt, "run_x", DENY)
    executed(rt, "run_x", denied)  # executed without an allow: a violation, before since
    rt.audit.append(
        AuditKind.SAFE_STATE, event="triggered", details={"trigger": "monitor_violation"}
    )
    allowed = decide(rt, "run_x", ALLOW)
    move_to(rt, at(18, 30))
    last = executed(rt, "run_x", allowed)  # in the window, authorized before it
    rt.store.update_run("run_x", audit_seq_first=denied, audit_seq_last=last)
    move_to(rt, at(7, day=2))  # the default window: 2026-10-01 18:00 to now

    assert rt.runs.report_data("run_x")["safety"]["limit_violations_reaching_hardware"] == 2
    window = svc(rt).overview(WHO, None)
    assert window["limit_violations_reaching_hardware"] == 0
    whole = svc(rt).overview(WHO, at(16, 30))
    assert whole["limit_violations_reaching_hardware"] == 2


def test_a_deny_before_since_executed_after_it_is_the_windows(evening: BenchRuntime) -> None:
    """The deny is written at 17:30, before the window. The execution at 18:30 is in it: the
    violation reached the hardware in the window."""
    rt = evening
    move_to(rt, at(17, 30))
    add_run(rt, "run_y", at(17, 30), at(19))
    denied = decide(rt, "run_y", DENY)
    move_to(rt, at(18, 30))
    last = executed(rt, "run_y", denied)
    rt.store.update_run("run_y", audit_seq_first=denied, audit_seq_last=last)
    move_to(rt, at(7, day=2))

    assert rt.runs.report_data("run_y")["safety"]["limit_violations_reaching_hardware"] == 1
    assert svc(rt).overview(WHO, None)["limit_violations_reaching_hardware"] == 1


def test_a_backward_clock_step_does_not_move_a_violation_out(evening: BenchRuntime) -> None:
    """The log is in seq order, not ts order. The deny is at 18:30. The clock then steps back
    to 17:50, so the execution after it carries an earlier ts. The window cuts the run's
    records as seq prefixes, so the execution stays in the window with its deny."""
    rt = evening
    move_to(rt, at(18, 30))
    add_run(rt, "run_z", at(18, 30), at(19))
    denied = decide(rt, "run_z", DENY)
    clock(rt).set_utc(at(17, 50))  # an NTP step backwards
    last = executed(rt, "run_z", denied)
    rt.store.update_run("run_z", audit_seq_first=denied, audit_seq_last=last)
    move_to(rt, at(7, day=2))

    assert rt.runs.report_data("run_z")["safety"]["limit_violations_reaching_hardware"] == 1
    assert svc(rt).overview(WHO, None)["limit_violations_reaching_hardware"] == 1


def test_a_window_longer_than_the_cap_is_refused(rt: BenchRuntime) -> None:
    with pytest.raises(ServiceError) as err:
        svc(rt).overview(WHO, rt.clock.now_utc() - timedelta(days=MAX_WINDOW_DAYS, seconds=1))
    assert err.value.code is ReasonCode.INVALID_PARAMS
    ok = svc(rt).overview(WHO, rt.clock.now_utc() - timedelta(days=MAX_WINDOW_DAYS))
    assert ok["runs_started"] == 0


def test_bench_hours_are_clipped_to_the_window(evening: BenchRuntime) -> None:
    rt = evening
    add_run(rt, "run_c", at(17, 30), at(18, 30))  # half an hour inside the window
    add_run(rt, "run_d", at(6, day=2), None, status="running")  # still running at 07:00
    add_run(rt, "run_e", at(16), at(17))  # before the window
    move_to(rt, at(7, day=2))
    data = svc(rt).overview(WHO, None)
    assert data["bench_hours_busy"] == 1.5
    assert data["runs_started"] == 1
    assert data["runs_finished"] == 1


def test_overview_since_default(rt: BenchRuntime) -> None:
    data = svc(rt).overview(WHO, None)  # the clock reads 2026-10-02 12:00 UTC
    assert data["since"] == "2026-10-01T18:00:00Z"
    assert data["until"] == "2026-10-02T12:00:00Z"
    explicit = svc(rt).overview(WHO, datetime(2026, 10, 2, 9, 30, tzinfo=UTC))
    assert explicit["since"] == "2026-10-02T09:30:00Z"
    assert data["needs_you"] == [] and data["runs_started"] == 0
    assert data["commands"] == {
        "requested": 0,
        "allowed": 0,
        "denied": 0,
        "approval_required": 0,
    }


def test_parse_since() -> None:
    assert parse_since(None) is None
    assert parse_since("") is None
    assert parse_since("2026-11-27T18:00:00Z") == datetime(2026, 11, 27, 18, tzinfo=UTC)
    assert parse_since("2026-11-27T19:00:00+01:00") == datetime(2026, 11, 27, 18, tzinfo=UTC)
    assert parse_since("2026-11-27T18:00") == datetime(2026, 11, 27, 18, tzinfo=UTC)  # UTC
    for bad in ("yesterday", "2026-13-01", "18:00"):
        with pytest.raises(ServiceError) as err:
            parse_since(bad)
        assert err.value.code is ReasonCode.INVALID_PARAMS


def test_since_in_the_future_is_refused(rt: BenchRuntime) -> None:
    with pytest.raises(ServiceError) as err:
        svc(rt).overview(WHO, rt.clock.now_utc() + timedelta(minutes=1))
    assert err.value.code is ReasonCode.INVALID_PARAMS


def test_overview_needs_an_admin(rt: BenchRuntime) -> None:
    with pytest.raises(ServiceError) as err:
        svc(rt).overview(AGENT, None)
    assert err.value.code is ReasonCode.ROLE_FORBIDS


# ------------------------------------------------------------------ the Needs you queue
def _results(revision: str, **values: float) -> list[dict[str, Any]]:
    bench = parse_describe(snb_describe())
    basis = snb_test_basis(revision)
    guards.check_testability(basis, bench)
    spec = snb_plan(basis, bench, 0.25)
    report, ev = simulate(spec, nominal() | values)
    return [r.model_dump(mode="json") for r in analyse(basis, spec, report, ev)]


def _job(board: Path, job_id: str, revision: str, finished: datetime, **values: float) -> None:
    out = board / "runs" / finished.strftime("%Y%m%d-%H%M%S")
    out.mkdir(parents=True)
    record = {
        "id": job_id,
        "board_id": board.name,
        "revision": revision,
        "status": "finished",
        "started_at": (finished - timedelta(minutes=30)).isoformat(),
        "finished_at": finished.isoformat(),
    }
    (out / "job.json").write_text(json.dumps(record), encoding="utf-8")
    rows = _results(revision[-1].upper(), **values)
    (out / "results.json").write_text(json.dumps(rows), encoding="utf-8")


@pytest.fixture
def board(rt: BenchRuntime) -> Path:
    """SN-B: rev-b before the window with a failing 3V3 rail; rev-c in the window, first with
    the idle current passing, then failing (a new fail, and flaky across the two jobs), the 3V3
    rail failing again (not new) and the active current near its limit."""
    target = rt.data_dir / "boards" / "sn-b"
    shutil.copytree(EXAMPLE_BOARD, target, ignore=shutil.ignore_patterns("bench"))
    _job(target, "job_00000000000b", "rev-b", at(9), i_idle=0.0363, v3v3=3.0)
    _job(target, "job_0000000000c1", "rev-c", at(8, day=2), i_idle=0.0363, v3v3=3.0)
    _job(
        target,
        "job_0000000000c2",
        "rev-c",
        at(9, day=2),
        i_idle=0.0428,
        i_active=0.0889,
        v3v3=3.0,
    )
    return target


def test_needs_you_order(rt: BenchRuntime, board: Path) -> None:
    rt.approvals.request_plan(
        plan_hash="sha256:" + "1" * 64,
        binding_hash="b" * 64,
        principal=AGENT,
        summary={"text": "Run plan sn-b-regression"},
    )
    rt.bench_safe_state(AGENT, "e-stop pressed.")  # latches (manual_agent)

    items = svc(rt).overview(WHO, None)["needs_you"]

    kinds = [i["type"] for i in items]
    assert kinds[:2] == ["latched", "approval"]
    order = ["latched", "approval", "fail", "near_limit", "flaky", "not_tested"]
    assert kinds == sorted(kinds, key=order.index)
    assert set(kinds) == set(order)
    fails = [i for i in items if i["type"] == "fail"]
    assert len(fails) >= 2
    news = [i["new"] for i in fails]
    assert news == sorted(news, reverse=True) and news[0] is True and news[-1] is False
    idle = fails[0]
    assert idle["title"].startswith("REQ-PWR-04")
    assert idle["board_id"] == "sn-b" and idle["revision"] == "rev-c"
    assert idle["target"] == "#findings/sn-b/rev-c/REQ-PWR-04a%3Afail"
    assert "42.8 mA" in idle["detail"]
    assert items[0]["target"] == "#bench"
    assert items[0]["detail"].startswith("manual_agent: e-stop pressed. Outputs stay off")
    approval = items[1]
    assert approval["title"] == "Run plan sn-b-regression"
    assert approval["approval"]["status"] == "pending"
    assert approval["target"] == f"#today/approval/{approval['approval']['approval_id']}"
    for item in items:
        assert set(item) >= {"type", "new", "title", "detail", "board_id", "revision", "target"}
        assert "\u2014" not in item["detail"]  # no em dash in copy
        assert ".." not in item["detail"] and "None" not in item["detail"]


def test_fails_come_from_the_window(rt: BenchRuntime, board: Path) -> None:
    """A fail measured before `since` is not on the queue; the other kinds are the latest
    revision's findings whatever their time."""
    items = svc(rt).overview(WHO, datetime(2026, 10, 2, 9, 30, tzinfo=UTC))["needs_you"]
    kinds = {i["type"] for i in items}
    assert "fail" not in kinds
    assert {"near_limit", "flaky", "not_tested"} <= kinds


def test_fails_from_any_revision_in_the_window(rt: BenchRuntime) -> None:
    """A fail whose job finished in the window is listed from any revision; near limit, flaky
    and not tested come from the latest revision only."""
    target = rt.data_dir / "boards" / "sn-b"
    shutil.copytree(EXAMPLE_BOARD, target, ignore=shutil.ignore_patterns("bench"))
    _job(target, "job_00000000000b", "rev-b", at(8, day=2), v3v3=3.0, i_active=0.0889)
    _job(target, "job_00000000000c", "rev-c", at(9, day=2), i_idle=0.0428)
    items = svc(rt).overview(WHO, None)["needs_you"]
    fails = {(i["revision"], i["requirement_id"]) for i in items if i["type"] == "fail"}
    assert ("rev-c", "REQ-PWR-04") in fails and ("rev-b", "REQ-PWR-03") in fails
    assert {i["revision"] for i in items if i["type"] != "fail"} == {"rev-c"}
    assert not any(i["type"] == "near_limit" for i in items)  # rev-b's is not the latest
    # a rev-b job before the window adds no fails
    late = svc(rt).overview(WHO, at(8, 30, day=2))["needs_you"]
    assert {i["revision"] for i in late if i["type"] == "fail"} == {"rev-c"}


def _near(limits: str, measured: str | None = "88.9 mA", kind: str | None = "max") -> str:
    finding = {
        "limit_kind": kind,
        "id": "R-1a:near_limit",
        "kind": "near_limit",
        "requirement_id": "R-1",
        "criterion_id": "R-1a",
        "title": "Current",
        "measured": measured,
        "limits": limits,
        "new": False,
        "reason": None,
        "job_id": "job_1",
    }
    return str(_finding_item(finding, "b", "rev")["detail"])


def _limits(**crit: Any) -> str:
    """The limits text `criterion_limits` writes for a criterion with these fields."""
    from benchwarden.board.analyse import criterion_limits
    from benchwarden.board.models import Criterion

    base = {
        "id": "R-1a",
        "description": "d",
        "quantity": "dc_current",
        "point": "input",
        "condition": {"input_voltage_v": None, "mode": None, "note": None},
        "min": None,
        "max": None,
        "unit": "A",
        "expected_text": None,
        "within_ms": None,
    }
    return criterion_limits(Criterion.model_validate(base | crit))


def test_near_limit_wording_follows_the_rule() -> None:
    """The rule comes from the finding's limit_kind (from its criterion), never from the text."""
    at_most = _limits(max=0.09)
    assert _near(at_most) == f"Passed at 88.9 mA against {at_most}: within 10 % below the maximum."
    ready = _limits(quantity="uart_text", unit=None, expected_text="READY", within_ms=500)
    assert _near(ready, "480 ms").endswith("within 10 % below the maximum.")
    assert _near(_limits(min=3.0, unit="V", quantity="dc_voltage"), "3.20 V", "min").endswith(
        "within 10 % above the minimum."
    )
    band = _limits(min=3.2, max=3.4, unit="V", quantity="dc_voltage")
    assert _near(band, "3.21 V", "band").endswith("within 10 % of the band from an edge.")
    assert _near(at_most, None) == f"Passed against {at_most}: within 10 % below the maximum."
    assert _near(at_most, "\u2014").startswith("Passed against")
    # a text that looks like a band says nothing: the kind decides
    assert _near("3.20 V to 3.40 V", "3.39 V", "max").endswith("within 10 % below the maximum.")
    assert _near(at_most, "88.9 mA", None).endswith("near its limit.")


def test_boards_in_validation(rt: BenchRuntime, board: Path) -> None:
    [entry] = svc(rt).overview(WHO, None)["boards"]
    assert entry["board_id"] == "sn-b" and entry["revision"] == "rev-c"
    assert entry["job_id"] == "job_0000000000c2"
    assert entry["target"] == "#boards/sn-b"
    counts = entry["counts"]
    assert counts["fail"] >= 2 and counts["near_limit"] == 1 and counts["not_tested"] == 1
    assert counts["pass"] > 0
    grid = BoardsService(rt, AdminService(rt)).revisions(WHO, "sn-b")
    total = sum(1 for r in grid["rows"] for c in r["criteria"] if c["cells"][-1] is not None)
    assert sum(counts.values()) == total  # every criterion once, near limit not also a pass


# ------------------------------------------------------------------ the route
def client(rt: BenchRuntime) -> TestClient:
    return TestClient(build_http_app(rt, "127.0.0.1", 7341), base_url="http://127.0.0.1:7341")


def test_overview_route(rt: BenchRuntime) -> None:
    with client(rt) as c:
        assert c.get("/admin/overview").status_code == 401
        assert c.get("/admin/overview", headers=bearer(agent_token(rt))).status_code == 403
        ok = c.get("/admin/overview", headers=bearer(admin_token(rt)))
        assert ok.status_code == 200
        assert ok.headers["cache-control"] == "no-store"
        assert ok.json()["since"] == "2026-10-01T18:00:00Z"
        given = c.get(
            "/admin/overview",
            params={"since": "2026-10-02T06:00:00Z"},
            headers=bearer(admin_token(rt)),
        )
        assert given.json()["since"] == "2026-10-02T06:00:00Z"
        bad = c.get("/admin/overview?since=yesterday", headers=bearer(admin_token(rt)))
        assert bad.status_code == 400
        assert bad.json()["code"] == "INVALID_PARAMS"
        old = c.get(
            "/admin/overview",
            params={"since": "2026-01-01T00:00:00Z"},
            headers=bearer(admin_token(rt)),
        )
        assert old.status_code == 400 and old.json()["code"] == "INVALID_PARAMS"
        assert old.json()["hint"]


def test_a_board_without_a_job_or_unreadable_adds_no_items(
    rt: BenchRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A board with no counting job has no counts; a board whose findings cannot be read is
    listed with its error. Neither puts anything on the queue."""
    boards = rt.data_dir / "boards"
    shutil.copytree(EXAMPLE_BOARD, boards / "sn-b", ignore=shutil.ignore_patterns("bench"))
    data = svc(rt).overview(WHO, None)
    [entry] = data["boards"]
    assert entry["counts"] is None and entry["job_id"] is None and entry["error"] is None
    assert entry["revision"] == "rev-c"
    assert data["needs_you"] == []

    def broken(self: BoardsService, who: str, board_id: str, revision: str | None) -> Any:
        raise ServiceError(ReasonCode.INVALID_PARAMS, "The revision folder cannot be read.")

    monkeypatch.setattr(BoardsService, "findings", broken)
    [entry] = svc(rt).overview(WHO, None)["boards"]
    assert entry["error"] == "The revision folder cannot be read."
    assert entry["counts"] is None


def test_an_earlier_revision_with_damaged_decisions_sets_the_board_error(rt: BenchRuntime) -> None:
    """Its fails can't be told decided or not: the board entry says so instead of dropping them
    silently. The latest revision's items are still listed."""
    target = rt.data_dir / "boards" / "sn-b"
    shutil.copytree(EXAMPLE_BOARD, target, ignore=shutil.ignore_patterns("bench"))
    _job(target, "job_00000000000b", "rev-b", at(8, day=2), v3v3=3.0, i_active=0.0889)
    _job(target, "job_00000000000c", "rev-c", at(9, day=2), i_idle=0.0428)
    (target / "revisions" / "rev-b" / "decisions.json").write_text("{oops", encoding="utf-8")
    data = svc(rt).overview(WHO, None)
    [entry] = data["boards"]
    assert entry["error"] is not None
    assert "rev-b" in entry["error"] and "decisions.json" in entry["error"]
    assert entry["revision"] == "rev-c" and entry["counts"] is not None
    fails = {(i["revision"], i["requirement_id"]) for i in data["needs_you"] if i["type"] == "fail"}
    assert fails == {("rev-c", "REQ-PWR-04")}


# ------------------------------------------------------------------ decided findings (Ruling 26)
ADA = Actor(WHO, "tok_0000000a", "Ada Lovelace")
DECIDED = ("REQ-PWR-04a:fail", "REQ-PWR-05a:near_limit")


def _queued(rt: BenchRuntime) -> set[str]:
    """The finding ids on the Needs you queue (from each item's target)."""
    items = svc(rt).overview(WHO, None)["needs_you"]
    return {unquote(i["target"].rsplit("/", 1)[1]) for i in items if "#findings/" in i["target"]}


def test_a_decided_finding_leaves_the_queue(rt: BenchRuntime, board: Path) -> None:
    assert set(DECIDED) <= _queued(rt)
    boards = BoardsService(rt, AdminService(rt))
    for finding_id in DECIDED:
        boards.decide(ADA, "sn-b", finding_id, "Known on rev C.")
    queued = _queued(rt)
    assert not set(DECIDED) & queued
    assert "REQ-PWR-04a:flaky" in queued  # its own finding, not decided


def test_a_decision_that_stops_applying_brings_the_finding_back(
    rt: BenchRuntime, board: Path
) -> None:
    BoardsService(rt, AdminService(rt)).decide(ADA, "sn-b", "REQ-PWR-04a:fail", "Known on rev C.")
    assert "REQ-PWR-04a:fail" not in _queued(rt)
    _job(board, "job_0000000000c3", "rev-c", at(10, day=2), i_idle=0.0431, i_active=0.0889)
    assert "REQ-PWR-04a:fail" in _queued(rt)  # 43.1 mA, not the 42.8 mA that was decided

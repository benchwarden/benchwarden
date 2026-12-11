"""BoardsService.revisions and .findings, and their admin routes, over stored jobs.

The jobs are written to disk the way BoardsService persists them (`runs/<stamp>/job.json`,
`results.json`, `test-basis.json`) with results from the canned SN-B plan run on paper."""

from __future__ import annotations

import json
import os
import shutil
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest
from starlette.testclient import TestClient

from benchwarden.board import guards, signoff
from benchwarden.board.analyse import analyse
from benchwarden.board.bench import parse_describe
from benchwarden.board.fake import snb_plan, snb_test_basis
from benchwarden.board.run import EXAMPLE_BOARD
from benchwarden.errors import AuditUnavailable, ReasonCode
from benchwarden.serve import build_http_app
from benchwarden.services.admin import AdminService
from benchwarden.services.bench import BenchRuntime, ServiceError
from benchwarden.services.boards import BoardsService, Job
from benchwarden.services.tokens import Actor
from tests.integration.conftest import make_project, start
from tests.mcp_server.test_http_app import admin_token, agent_token, bearer
from tests.unit.board.conftest import snb_describe
from tests.unit.board.runsim import nominal, simulate

WHO = "lab-admin"


@pytest.fixture
def rt(tmp_path: Path) -> Iterator[BenchRuntime]:
    runtime = start(make_project(tmp_path), tmp_path / "data")
    yield runtime
    runtime.shutdown()


def _results(revision: str, **values: float) -> list[dict[str, Any]]:
    bench = parse_describe(snb_describe())
    basis = snb_test_basis(revision)
    guards.check_testability(basis, bench)
    spec = snb_plan(basis, bench, 0.25)
    report, ev = simulate(spec, nominal() | values)
    return [r.model_dump(mode="json") for r in analyse(basis, spec, report, ev)]


def _job(
    board: Path,
    stamp: str,
    job_id: str,
    revision: str | None,
    *,
    status: str = "finished",
    rows: list[dict[str, Any]] | None = None,
    basis_revision: str | None = None,
) -> None:
    out = board / "runs" / stamp
    out.mkdir(parents=True)
    record: dict[str, Any] = {
        "id": job_id,
        "board_id": board.name,
        "status": status,
        "started_at": f"2026-11-27T{stamp[-6:-4]}:{stamp[-4:-2]}:{stamp[-2:]}+00:00",
    }
    if revision is not None:
        record["revision"] = revision
    (out / "job.json").write_text(json.dumps(record), encoding="utf-8")
    if rows is not None:
        (out / "results.json").write_text(json.dumps(rows), encoding="utf-8")
    if basis_revision is not None:
        basis = snb_test_basis(basis_revision).model_dump(mode="json")
        (out / "test-basis.json").write_text(json.dumps(basis), encoding="utf-8")


@pytest.fixture
def board(rt: BenchRuntime) -> Path:
    """The SN-B example with a rev-b job (idle 36.3 mA, PASS) and rev-c jobs: a finished one
    (idle 42.8 mA, FAIL), a later failed job and a later stopped job (no results)."""
    target = rt.data_dir / "boards" / "sn-b"
    shutil.copytree(EXAMPLE_BOARD, target, ignore=shutil.ignore_patterns("bench"))
    _job(
        target,
        "20261127-090000",
        "job_00000000000b",
        "rev-b",
        rows=_results("B", i_idle=0.0363),
        basis_revision="B",
    )
    _job(
        target,
        "20261127-100000",
        "job_00000000000c",
        "rev-c",
        rows=_results("C", i_idle=0.0428, i_active=0.0889),
        basis_revision="C",
    )
    _job(target, "20261127-110000", "job_0000000000f1", "rev-c", status="failed", rows=[])
    _job(target, "20261127-120000", "job_0000000000f2", "rev-c")  # denied plan: no results
    _job(target, "20261127-130000", "job_0000000000f3", "rev-c", status="running")
    return target


def svc(rt: BenchRuntime) -> BoardsService:
    return BoardsService(rt, AdminService(rt))


def test_revisions_grid(rt: BenchRuntime, board: Path) -> None:
    data = svc(rt).revisions(WHO, "sn-b")
    assert data["revisions"] == [
        {
            "label": "rev-b",
            "doc_revision": "B",
            "job_id": "job_00000000000b",
            "verdicts": {"PASS": 11, "FAIL": 0, "NOT TESTED": 1},
        },
        {
            "label": "rev-c",
            "doc_revision": "C",
            "job_id": "job_00000000000c",  # the failed, stopped and running jobs are skipped
            "verdicts": {"PASS": 10, "FAIL": 1, "NOT TESTED": 1},
        },
    ]
    rows = {r["requirement_id"]: r for r in data["rows"]}
    assert len(rows) == 12
    [idle] = rows["REQ-PWR-04"]["criteria"]
    assert idle["criterion_id"] == "REQ-PWR-04a"
    assert [c["verdict"] for c in idle["cells"]] == ["PASS", "FAIL"]
    assert [c["measured"] for c in idle["cells"]] == ["36.3 mA", "42.8 mA"]


def test_revision_without_a_finished_job(rt: BenchRuntime, board: Path) -> None:
    shutil.rmtree(board / "runs" / "20261127-090000")
    data = svc(rt).revisions(WHO, "sn-b")
    assert data["revisions"][0] == {
        "label": "rev-b",
        "doc_revision": None,
        "job_id": None,
        "verdicts": None,
    }
    assert all(c["cells"][0] is None for r in data["rows"] for c in r["criteria"])


def _nothing_tested(revision: str) -> list[dict[str, Any]]:
    """Results of a job whose plan approval was denied: the report step still ran and wrote
    every criterion NOT TESTED."""
    rows = _results(revision)
    for row in rows:
        row["verdict"] = "NOT TESTED"
        row["reason"] = "The run was not approved."
        for crit in row["criteria"]:
            crit.update(verdict="NOT TESTED", measured="—", checks=[], reason="Did not run.")
    return rows


def test_a_job_that_tested_nothing_does_not_count(rt: BenchRuntime, board: Path) -> None:
    """Ruling 16: a later all-NOT-TESTED job of rev-c never replaces its real column or hides
    its findings."""
    _job(
        board,
        "20261127-140000",
        "job_0000000000f4",
        "rev-c",
        rows=_nothing_tested("C"),
        basis_revision="C",
    )
    s = svc(rt)
    grid = s.revisions(WHO, "sn-b")
    rev_c = grid["revisions"][1]
    assert rev_c["job_id"] == "job_00000000000c"
    assert rev_c["verdicts"] == {"PASS": 10, "FAIL": 1, "NOT TESTED": 1}
    [idle] = next(r for r in grid["rows"] if r["requirement_id"] == "REQ-PWR-04")["criteria"]
    assert idle["cells"][1]["verdict"] == "FAIL"
    found = {f["id"]: f for f in s.findings(WHO, "sn-b", "rev-c")["findings"]}
    assert set(found) == {"REQ-PWR-04a:fail", "REQ-PWR-05a:near_limit", "REQ-CLK-01a:not_tested"}
    assert found["REQ-PWR-04a:fail"]["job_id"] == "job_00000000000c"
    assert found["REQ-PWR-04a:fail"]["new"] is True  # still against rev-b's real job
    # a revision whose only job tested nothing has no column
    shutil.rmtree(board / "runs" / "20261127-090000")
    _job(board, "20261127-150000", "job_0000000000f5", "rev-b", rows=_nothing_tested("B"))
    assert s.revisions(WHO, "sn-b")["revisions"][0]["job_id"] is None
    assert s.findings(WHO, "sn-b", "rev-b")["findings"] == []


def test_findings_of_the_latest_revision(rt: BenchRuntime, board: Path) -> None:
    data = svc(rt).findings(WHO, "sn-b", None)
    assert data["revision"] == "rev-c"
    found = {f["id"]: f for f in data["findings"]}
    assert set(found) == {"REQ-PWR-04a:fail", "REQ-PWR-05a:near_limit", "REQ-CLK-01a:not_tested"}
    fail = found["REQ-PWR-04a:fail"]
    assert fail["new"] is True and fail["job_id"] == "job_00000000000c"
    assert fail["kind"] == "fail" and fail["measured"] == "42.8 mA"
    assert isinstance(fail["audit_seqs"], list) and fail["evidence_steps"] == ["i_idle_max"]
    json.dumps(data)  # plain JSON


def test_new_reaches_past_a_revision_without_a_counting_job(rt: BenchRuntime, board: Path) -> None:
    """Ruling 19 through the service: rev-d fails, rev-c tested nothing, rev-b passed."""
    shutil.copytree(board / "revisions" / "rev-c", board / "revisions" / "rev-d")
    shutil.rmtree(board / "runs" / "20261127-100000")  # rev-c's real job
    _job(board, "20261127-140000", "job_0000000000f4", "rev-c", rows=_nothing_tested("C"))
    _job(board, "20261127-150000", "job_00000000000d", "rev-d", rows=_results("C", i_idle=0.0428))
    found = {f["id"]: f for f in svc(rt).findings(WHO, "sn-b", "rev-d")["findings"]}
    assert found["REQ-PWR-04a:fail"]["new"] is True


def test_findings_of_the_first_revision(rt: BenchRuntime, board: Path) -> None:
    data = svc(rt).findings(WHO, "sn-b", "rev-b")
    found = {f["id"]: f for f in data["findings"]}
    assert data["revision"] == "rev-b"
    assert set(found) == {"REQ-PWR-04a:near_limit", "REQ-CLK-01a:not_tested"}  # 36.3 >= 36.0


def test_unknown_board_or_revision(rt: BenchRuntime, board: Path) -> None:
    s = svc(rt)
    for call in (
        lambda: s.findings(WHO, "sn-b", "rev-Z"),
        lambda: s.findings(WHO, "sn-b", "../sn-b"),
        lambda: s.findings(WHO, "nope", None),
        lambda: s.revisions(WHO, "nope"),
        lambda: s.revisions(WHO, "../x"),
    ):
        with pytest.raises(ServiceError) as exc:
            call()
        assert exc.value.code is ReasonCode.INVALID_PARAMS
    with pytest.raises(ServiceError):
        s.findings("claude-agent", "sn-b", None)


def test_legacy_board_has_one_implicit_revision(rt: BenchRuntime) -> None:
    target = rt.data_dir / "boards" / "old-board"
    shutil.copytree(EXAMPLE_BOARD / "revisions" / "rev-b" / "docs", target / "docs")
    _job(target, "20261127-090000", "job_000000000001", None, rows=_results("B", i_idle=0.0428))
    data = svc(rt).revisions(WHO, "old-board")
    assert [(r["label"], r["job_id"]) for r in data["revisions"]] == [
        ("old-board", "job_000000000001")
    ]
    findings = svc(rt).findings(WHO, "old-board", None)
    assert findings["revision"] == "old-board"
    assert {f["id"] for f in findings["findings"]} >= {"REQ-PWR-04a:fail"}


def test_routes_need_admin_and_use_the_error_shape(rt: BenchRuntime, board: Path) -> None:
    with TestClient(build_http_app(rt, "127.0.0.1", 7341), base_url="http://127.0.0.1:7341") as c:
        for path in ("/admin/boards/sn-b/revisions", "/admin/boards/sn-b/findings"):
            assert c.get(path).status_code == 401
            assert c.get(path, headers=bearer(agent_token(rt))).status_code == 403
        admin = bearer(admin_token(rt))
        grid = c.get("/admin/boards/sn-b/revisions", headers=admin)
        assert grid.status_code == 200 and grid.headers["cache-control"] == "no-store"
        assert [r["label"] for r in grid.json()["revisions"]] == ["rev-b", "rev-c"]
        latest = c.get("/admin/boards/sn-b/findings", headers=admin).json()
        assert latest["revision"] == "rev-c"
        empty = c.get("/admin/boards/sn-b/findings?revision=", headers=admin).json()
        assert empty == latest
        first = c.get("/admin/boards/sn-b/findings?revision=rev-b", headers=admin).json()
        assert first["revision"] == "rev-b"
        bad = c.get("/admin/boards/sn-b/findings?revision=rev-Z", headers=admin)
        assert bad.status_code == 400
        assert bad.json()["code"] == "INVALID_PARAMS" and set(bad.json()) == {
            "error",
            "code",
            "hint",
        }
        missing = c.get("/admin/boards/nope/revisions", headers=admin)
        assert missing.status_code == 400 and missing.json()["code"] == "INVALID_PARAMS"


# ------------------------------------------------------------------ finding decisions (Task 12)
ADA = Actor(WHO, "tok_0000000a", "Ada Lovelace")
FAIL_ID = "REQ-PWR-04a:fail"
DECISIONS = Path("revisions") / "rev-c" / "decisions.json"


def _records(rt: BenchRuntime, event: str) -> list[dict[str, Any]]:
    rt.audit.flush()
    lines = "".join(p.read_text() for p in sorted((rt.data_dir / "audit").glob("*.jsonl")))
    records = [json.loads(x) for x in lines.splitlines() if x.strip()]
    return [r for r in records if r["kind"] == "admin" and r["event"] == event]


def test_a_decision_is_stored_and_returned_on_the_finding(rt: BenchRuntime, board: Path) -> None:
    s = svc(rt)
    out = s.decide(ADA, "sn-b", FAIL_ID, "  Known: the rev C regulator.  ")
    assert out["revision"] == "rev-c"
    decision = out["finding"]["decision"]
    assert decision["reason"] == "Known: the rev C regulator."
    assert decision["by"] == "Ada Lovelace" and decision["token_id"] == ADA.token_id
    assert decision["verdict"] == "FAIL" and decision["measured"] == "42.8 mA"
    assert decision["decision"] == "accept_known"
    assert datetime.fromisoformat(decision["at"]).utcoffset() == timedelta(0)
    found = {f["id"]: f for f in s.findings(WHO, "sn-b", None)["findings"]}
    assert found[FAIL_ID]["decision"] == decision
    assert found["REQ-PWR-05a:near_limit"]["decision"] is None
    stored = json.loads((board / DECISIONS).read_text(encoding="utf-8"))
    assert stored["decisions"] == [decision]
    json.dumps(s.findings(WHO, "sn-b", None))


def test_a_decision_stops_applying_when_a_job_changes_the_value(
    rt: BenchRuntime, board: Path
) -> None:
    s = svc(rt)
    first = s.decide(ADA, "sn-b", FAIL_ID, "known")["finding"]["decision"]
    _job(
        board,
        "20261127-140000",
        "job_00000000000e",
        "rev-c",
        rows=_results("C", i_idle=0.0431, i_active=0.0889),
    )
    found = {f["id"]: f for f in s.findings(WHO, "sn-b", "rev-c")["findings"]}
    assert found[FAIL_ID]["measured"] == "43.1 mA"
    assert found[FAIL_ID]["decision"] is None  # the finding asks again
    again = s.decide(ADA, "sn-b", FAIL_ID, "still known")["finding"]["decision"]
    stored = json.loads((board / DECISIONS).read_text(encoding="utf-8"))["decisions"]
    assert stored == [first, again]  # the superseded one is kept for history


def test_the_reason_is_required_and_bounded(rt: BenchRuntime, board: Path) -> None:
    s = svc(rt)
    for reason in ("", "   \n", None, 42, "x" * 501):
        with pytest.raises(ServiceError) as exc:
            s.decide(ADA, "sn-b", FAIL_ID, reason)
        assert exc.value.code is ReasonCode.INVALID_PARAMS
    assert not (board / DECISIONS).exists()
    assert _records(rt, "finding_decision") == []
    assert s.decide(ADA, "sn-b", FAIL_ID, "x" * 500)["finding"]["decision"] is not None


def test_only_known_decisions_and_findings(rt: BenchRuntime, board: Path) -> None:
    s = svc(rt)
    for call in (
        lambda: s.decide(ADA, "sn-b", "REQ-PWR-04a:near_limit", "r"),  # not a finding now
        lambda: s.decide(ADA, "sn-b", "nope", "r"),
        lambda: s.decide(ADA, "sn-b", FAIL_ID, "r", decision="waive"),
        lambda: s.decide(ADA, "sn-b", FAIL_ID, "r", revision="rev-Z"),
        lambda: s.decide(ADA, "nope", FAIL_ID, "r"),
    ):
        with pytest.raises(ServiceError) as exc:
            call()
        assert exc.value.code is ReasonCode.INVALID_PARAMS
    with pytest.raises(ServiceError) as exc:
        s.decide(Actor("claude-agent", "tok_0000000c", None), "sn-b", FAIL_ID, "r")
    assert exc.value.code is ReasonCode.ROLE_FORBIDS
    assert not (board / DECISIONS).exists()
    # an earlier revision is decided in its own folder
    out = s.decide(ADA, "sn-b", "REQ-PWR-04a:near_limit", "r", revision="rev-b")
    assert out["revision"] == "rev-b"
    assert (board / "revisions" / "rev-b" / "decisions.json").is_file()


def test_the_audit_record_is_written_before_the_file(
    rt: BenchRuntime, board: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[bool] = []
    append = rt.audit.append

    def spy(kind: Any, **kw: Any) -> Any:
        if kw.get("event") == "finding_decision":
            seen.append((board / DECISIONS).exists())
            assert kw["sync"] is True
        return append(kind, **kw)

    monkeypatch.setattr(rt.audit, "append", spy)
    svc(rt).decide(ADA, "sn-b", FAIL_ID, "known")
    assert seen == [False]
    [record] = _records(rt, "finding_decision")
    assert record["principal"] == WHO
    assert record["details"] == {
        "board": "sn-b",
        "revision": "rev-c",
        "finding_id": FAIL_ID,
        "decision": "accept_known",
        "reason": "known",
        "by": "Ada Lovelace",
        "by_id": ADA.token_id,
        "verdict": "FAIL",
        "measured": "42.8 mA",
        "reason_bound": None,
    }
    assert not any("token" in key for key in record["details"])  # AUD-6 would redact it


def test_a_not_tested_decision_records_the_reason_it_binds(rt: BenchRuntime, board: Path) -> None:
    out = svc(rt).decide(ADA, "sn-b", "REQ-CLK-01a:not_tested", "known")
    bound = out["finding"]["decision"]["reason_bound"]
    assert bound == out["finding"]["reason"] and bound
    [record] = _records(rt, "finding_decision")
    assert record["details"]["verdict"] == "NOT TESTED"
    assert record["details"]["reason_bound"] == bound


def test_an_audit_failure_changes_nothing(
    rt: BenchRuntime, board: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(kind: Any, **kw: Any) -> Any:
        raise AuditUnavailable("disk full")

    s = svc(rt)
    s.decide(ADA, "sn-b", FAIL_ID, "first")
    before = (board / DECISIONS).read_bytes()
    monkeypatch.setattr(rt.audit, "append", broken)
    with pytest.raises(AuditUnavailable):
        s.decide(ADA, "sn-b", FAIL_ID, "second")
    assert (board / DECISIONS).read_bytes() == before


def _signature(board: Path, job_id: str) -> None:
    folder = board / "revisions" / "rev-c" / "signed" / "1"
    folder.mkdir(parents=True)
    entry = {
        "role": "validated",
        "by": "Grace Hopper",
        "token_id": "tok_0000000b",
        "at": "2026-12-02T10:00:00+00:00",
        "sha256": "1" * 64,
    }
    (folder / signoff.SIGNATURE_FILE).write_text(
        json.dumps({"job_id": job_id, "signatures": [entry]}), encoding="utf-8"
    )


def test_a_signed_draft_refuses_decisions(rt: BenchRuntime, board: Path) -> None:
    (board / "revisions" / "rev-c" / "signed" / "1").mkdir(parents=True)  # nobody signed it
    svc(rt).decide(ADA, "sn-b", FAIL_ID, "known")
    shutil.rmtree(board / "revisions" / "rev-c" / "signed")
    _signature(board, "job_00000000000c")  # the latest counting job of rev-c
    before = (board / DECISIONS).read_bytes()
    with pytest.raises(ServiceError) as exc:
        svc(rt).decide(ADA, "sn-b", FAIL_ID, "again")
    assert exc.value.code is ReasonCode.NOT_ALLOWED and exc.value.hint
    assert "read-only" in exc.value.message
    assert (board / DECISIONS).read_bytes() == before
    assert len(_records(rt, "finding_decision")) == 1


def test_a_signature_on_an_earlier_job_does_not_freeze_the_new_draft(
    rt: BenchRuntime, board: Path
) -> None:
    _signature(board, "job_000000000001")
    out = svc(rt).decide(ADA, "sn-b", FAIL_ID, "known")
    assert out["finding"]["decision"]["reason"] == "known"


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="POSIX permissions, not root")
def test_a_read_only_board_folder_is_a_clear_refusal(rt: BenchRuntime, board: Path) -> None:
    folder = board / "revisions" / "rev-c"
    folder.chmod(0o555)
    try:
        with pytest.raises(ServiceError) as exc:
            svc(rt).decide(ADA, "sn-b", FAIL_ID, "known")
    finally:
        folder.chmod(0o755)
    assert exc.value.code is ReasonCode.NOT_ALLOWED and exc.value.hint
    assert _records(rt, "finding_decision") == []


def test_a_failed_write_after_the_audit_is_recorded(
    rt: BenchRuntime, board: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: Any) -> Any:
        raise signoff.DecisionError(
            "decisions.json can't be written (disk full).", cause="disk full"
        )

    monkeypatch.setattr(signoff, "add_decision", broken)
    with pytest.raises(ServiceError) as exc:
        svc(rt).decide(ADA, "sn-b", FAIL_ID, "known")
    assert exc.value.code is ReasonCode.NOT_ALLOWED and "disk full" in exc.value.message
    assert len(_records(rt, "finding_decision")) == 1
    [failed] = _records(rt, "finding_decision_failed")
    assert failed["details"]["finding_id"] == FAIL_ID and "disk full" in failed["details"]["error"]
    for key, value in (("by", "Ada Lovelace"), ("by_id", ADA.token_id), ("verdict", "FAIL")):
        assert failed["details"][key] == value
    assert failed["details"]["measured"] == "42.8 mA"
    assert not (board / DECISIONS).exists()


def test_a_failed_write_whose_failure_record_fails_too_is_an_audit_error(
    rt: BenchRuntime, board: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The endpoint maps AuditUnavailable to 503: the failure could not be recorded."""

    def broken(*args: Any) -> Any:
        raise signoff.DecisionError("decisions.json can't be written (disk full).")

    append = rt.audit.append

    def no_failure_record(kind: Any, **kw: Any) -> Any:
        if kw.get("event") == "finding_decision_failed":
            raise AuditUnavailable("disk full")
        return append(kind, **kw)

    monkeypatch.setattr(signoff, "add_decision", broken)
    monkeypatch.setattr(rt.audit, "append", no_failure_record)
    with pytest.raises(AuditUnavailable):
        svc(rt).decide(ADA, "sn-b", FAIL_ID, "known")
    assert not (board / DECISIONS).exists()


def test_a_damaged_decisions_file_is_a_clear_refusal(rt: BenchRuntime, board: Path) -> None:
    (board / DECISIONS).write_text("{oops", encoding="utf-8")
    s = svc(rt)
    for call in (
        lambda: s.decide(ADA, "sn-b", FAIL_ID, "known"),
        lambda: s.findings(WHO, "sn-b", "rev-c"),
    ):
        with pytest.raises(ServiceError) as exc:
            call()
        assert exc.value.code is ReasonCode.NOT_ALLOWED
    assert (board / DECISIONS).read_text(encoding="utf-8") == "{oops"


def test_decisions_are_never_written_into_the_installed_package(rt: BenchRuntime) -> None:
    s = svc(rt)
    s.boards_dir.mkdir(parents=True)  # a link made by hand: register refuses the package
    (s.boards_dir / "sn-b").symlink_to(EXAMPLE_BOARD, target_is_directory=True)
    with pytest.raises(ServiceError) as exc:
        s.decide(ADA, "sn-b", FAIL_ID, "known")
    assert exc.value.code is ReasonCode.NOT_ALLOWED and exc.value.hint
    assert "is part of the installed BenchWarden package" in exc.value.message
    assert "Import the example" in exc.value.hint
    assert not list(EXAMPLE_BOARD.rglob("decisions.json"))


def test_the_example_is_not_replaced_over_decisions_or_a_sign_off(rt: BenchRuntime) -> None:
    """Ruling 24: importing the example again would delete decisions.json and signed/."""
    s = svc(rt)
    s.import_example(WHO)
    target = s.boards_dir / "sn-b"
    s.import_example(WHO)  # nothing decided yet: replaced as before
    for keep in (
        target / "revisions" / "rev-b" / "decisions.json",
        target / "decisions.json",
        target / "signed" / "1",
        target / "revisions" / "rev-c" / "signed" / "2",
    ):
        if keep.parent.name == "signed":  # a numbered signed copy (an empty signed/ is not)
            keep.mkdir(parents=True)
        else:
            keep.write_text('{"decisions": []}', encoding="utf-8")
        with pytest.raises(ServiceError) as exc:
            s.import_example(WHO)
        assert exc.value.code is ReasonCode.NOT_ALLOWED and exc.value.hint
        assert keep.exists()
        shutil.rmtree(keep) if keep.is_dir() else keep.unlink()
    s.import_example(WHO)  # the empty signed/ folders left above do not block


def _repeat_an_id(board: Path, stamp: str) -> str:
    """Rewrite a stored job's results and test basis so two criteria share one id, as a job
    made before Ruling 37 could have them. Returns the repeated id."""
    out = board / "runs" / stamp
    rows = json.loads((out / "results.json").read_text(encoding="utf-8"))
    first = rows[0]["criteria"][0]["criterion"]["id"]
    rows[1]["criteria"][0]["criterion"]["id"] = first
    (out / "results.json").write_text(json.dumps(rows), encoding="utf-8")
    basis = json.loads((out / "test-basis.json").read_text(encoding="utf-8"))
    basis["requirements"][1]["criteria"][0]["id"] = first
    (out / "test-basis.json").write_text(json.dumps(basis), encoding="utf-8")
    (out / "report.html").write_text("<html>job report</html>", encoding="utf-8")
    return str(first)


def test_a_stored_job_with_a_repeated_id_keeps_its_report_but_not_its_findings(
    rt: BenchRuntime, board: Path
) -> None:
    """Ruling 37: the job's own report renders as before. The revision's findings, decisions
    and report answer 409 with the ids that repeat and what to do."""
    twice = _repeat_an_id(board, "20261127-100000")
    s = svc(rt)
    content, media = s.report(WHO, "sn-b", "job_00000000000c", "html")
    assert content == b"<html>job report</html>" and media.startswith("text/html")
    ticket, _, _ = s.ticket(WHO, "sn-b", "job_00000000000c", "REQ-PWR-04")
    assert b"REQ-PWR-04" in ticket  # the per-job report data still reads its basis
    for call in (
        lambda: s.findings(WHO, "sn-b", "rev-c"),
        lambda: s.decide(ADA, "sn-b", FAIL_ID, "known"),
        lambda: s.revision_report(WHO, "sn-b", "rev-c", "json"),
    ):
        with pytest.raises(ServiceError) as exc:
            call()
        assert exc.value.code is ReasonCode.NOT_ALLOWED
        assert twice in exc.value.hint and "again" in exc.value.hint
    assert not (board / DECISIONS).exists()
    assert s.findings(WHO, "sn-b", "rev-b")["findings"]  # another revision is unaffected
    with TestClient(build_http_app(rt, "127.0.0.1", 7341), base_url="http://127.0.0.1:7341") as c:
        path = "/admin/boards/sn-b/findings?revision=rev-c"
        answer = c.get(path, headers=bearer(admin_token(rt)))
        assert answer.status_code == 409 and answer.json()["code"] == "NOT_ALLOWED"
        assert twice in answer.json()["hint"]


def test_import_example_is_audited_before_the_copy_is_replaced(
    rt: BenchRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = svc(rt)
    target = s.boards_dir / "sn-b"
    seen: list[bool] = []
    append = rt.audit.append

    def spy(kind: Any, **kw: Any) -> Any:
        if kw.get("event") == "board_imported":
            seen.append(target.exists())
            assert kw["sync"] is True
        return append(kind, **kw)

    monkeypatch.setattr(rt.audit, "append", spy)
    s.import_example(WHO)
    (target / "marker").write_text("x", encoding="utf-8")
    s.import_example(WHO)
    assert seen == [False, True]
    assert not (target / "marker").exists()  # replaced after its record
    records = _records(rt, "board_imported")
    assert [r["details"] for r in records] == [{"board": "sn-b"}, {"board": "sn-b"}]
    assert all(r["principal"] == WHO for r in records)


def test_a_refused_import_writes_no_record(rt: BenchRuntime) -> None:
    s = svc(rt)
    s.import_example(WHO)
    (s.boards_dir / "sn-b" / "decisions.json").write_text('{"decisions": []}', encoding="utf-8")
    with pytest.raises(ServiceError):
        s.import_example(WHO)
    assert len(_records(rt, "board_imported")) == 1


def test_an_import_audit_failure_changes_nothing(
    rt: BenchRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = svc(rt)
    s.import_example(WHO)
    target = s.boards_dir / "sn-b"
    (target / "marker").write_text("x", encoding="utf-8")

    def broken(kind: Any, **kw: Any) -> Any:
        raise AuditUnavailable("disk full")

    monkeypatch.setattr(rt.audit, "append", broken)
    with pytest.raises(AuditUnavailable):
        s.import_example(WHO)
    assert (target / "marker").exists()


def test_a_failed_import_after_the_audit_is_recorded(
    rt: BenchRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: Any, **kw: Any) -> Any:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(shutil, "copytree", broken)
    with pytest.raises(ServiceError) as exc:
        svc(rt).import_example(WHO)
    assert exc.value.code is ReasonCode.NOT_ALLOWED and exc.value.hint
    assert "No space left" in exc.value.message
    assert len(_records(rt, "board_imported")) == 1
    [failed] = _records(rt, "board_import_failed")
    assert failed["details"]["board"] == "sn-b" and "No space left" in failed["details"]["error"]


def test_import_example_takes_the_board_lock(rt: BenchRuntime) -> None:
    """A re-import waits for a decision or a sign-off of the board in progress."""
    import threading

    s = svc(rt)
    s.import_example(WHO)
    target = s.boards_dir / "sn-b"
    done = threading.Event()
    with s._board_lock(target):
        worker = threading.Thread(target=lambda: (s.import_example(WHO), done.set()))
        worker.start()
        assert not done.wait(0.3)
    worker.join(10)
    assert done.is_set()


def test_decision_route(rt: BenchRuntime, board: Path) -> None:
    path = f"/admin/boards/sn-b/findings/{FAIL_ID}/decision"
    with TestClient(build_http_app(rt, "127.0.0.1", 7341), base_url="http://127.0.0.1:7341") as c:
        assert c.post(path, json={"reason": "r"}).status_code == 401
        denied = c.post(path, json={"reason": "r"}, headers=bearer(agent_token(rt)))
        assert denied.status_code == 403
        admin = bearer(admin_token(rt))
        empty = c.post(path, json={"reason": " "}, headers=admin)
        assert empty.status_code == 400 and empty.json()["code"] == "INVALID_PARAMS"
        unknown = c.post(
            "/admin/boards/sn-b/findings/REQ-X:fail/decision", json={"reason": "r"}, headers=admin
        )
        assert unknown.status_code == 400 and unknown.json()["code"] == "INVALID_PARAMS"
        ok = c.post(path, json={"reason": "known"}, headers=admin)
        assert ok.status_code == 200 and ok.headers["cache-control"] == "no-store"
        decision = ok.json()["finding"]["decision"]
        assert decision["by"] == "bootstrap admin token"
        assert decision["token_id"].startswith("tok_")
        encoded = c.post(  # the ":" percent-encoded, an explicit revision and decision
            "/admin/boards/sn-b/findings/REQ-PWR-04a%3Afail/decision",
            json={"reason": "again", "revision": "rev-c", "decision": "accept_known"},
            headers=admin,
        )
        assert encoded.status_code == 200
        assert encoded.json()["finding"]["decision"]["reason"] == "again"
        bad = c.post(path, json={"reason": "r", "revision": 3}, headers=admin)
        assert bad.status_code == 400
        found = c.get("/admin/boards/sn-b/findings", headers=admin).json()["findings"]
        assert next(f for f in found if f["id"] == FAIL_ID)["decision"]["reason"] == "again"


def test_decision_route_fails_closed_without_the_audit(
    rt: BenchRuntime, board: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin = bearer(admin_token(rt))
    append = rt.audit.append

    def broken(kind: Any, **kw: Any) -> Any:
        if kw.get("event") == "finding_decision":
            raise AuditUnavailable("disk full")
        return append(kind, **kw)

    monkeypatch.setattr(rt.audit, "append", broken)
    with TestClient(build_http_app(rt, "127.0.0.1", 7341), base_url="http://127.0.0.1:7341") as c:
        r = c.post(
            f"/admin/boards/sn-b/findings/{FAIL_ID}/decision", json={"reason": "r"}, headers=admin
        )
    assert r.status_code == 503 and r.json()["code"] == "AUDIT_UNAVAILABLE"
    assert not (board / DECISIONS).exists()


# ------------------------------------------------------------------ the full audit (Ruling 39)
SEEN = {"job_id": "job_00000000000c", "verdict": "FAIL", "measured": "42.8 mA"}


def test_a_stale_decision_is_refused_before_any_record(rt: BenchRuntime, board: Path) -> None:
    """B-I1: the finding changed since the caller read it. Nothing is audited or written."""
    s = svc(rt)
    for key, other in (("job_id", "job_0000000000aa"), ("verdict", "PASS"), ("measured", "1 mA")):
        with pytest.raises(ServiceError) as exc:
            s.decide(ADA, "sn-b", FAIL_ID, "known", expected={**SEEN, key: other})
        assert exc.value.code is ReasonCode.NOT_ALLOWED
        assert exc.value.message == "The report changed since you loaded it."
        assert exc.value.hint == "Read the findings again, then decide."
    for bad in ("x", {"job_id": "job_00000000000c"}, {**SEEN, "measured": 42.8}, {**SEEN, "x": ""}):
        with pytest.raises(ServiceError) as exc:
            s.decide(ADA, "sn-b", FAIL_ID, "known", expected=bad)
        assert exc.value.code is ReasonCode.INVALID_PARAMS
    assert _records(rt, "finding_decision") == []
    assert not (board / DECISIONS).exists()
    out = s.decide(ADA, "sn-b", FAIL_ID, "known", expected=dict(SEEN))
    assert out["finding"]["decision"]["reason"] == "known"
    assert len(_records(rt, "finding_decision")) == 1


def test_decision_route_passes_expected(rt: BenchRuntime, board: Path) -> None:
    path = f"/admin/boards/sn-b/findings/{FAIL_ID}/decision"
    admin = bearer(admin_token(rt))
    with TestClient(build_http_app(rt, "127.0.0.1", 7341), base_url="http://127.0.0.1:7341") as c:
        stale = {**SEEN, "measured": "43.1 mA"}
        r = c.post(path, json={"reason": "known", "expected": stale}, headers=admin)
        assert r.status_code == 409 and r.json() == {
            "error": "The report changed since you loaded it.",
            "code": "NOT_ALLOWED",
            "hint": "Read the findings again, then decide.",
        }
        r = c.post(path, json={"reason": "known", "expected": SEEN}, headers=admin)
        assert r.status_code == 200, r.text
    assert len(_records(rt, "finding_decision")) == 1


def test_the_findings_answer_names_its_job(rt: BenchRuntime, board: Path) -> None:
    """B-I3: the latest counting job of the revision, None before one."""
    s = svc(rt)
    assert s.findings(WHO, "sn-b", "rev-c")["job_id"] == "job_00000000000c"
    assert s.findings(WHO, "sn-b", "rev-b")["job_id"] == "job_00000000000b"
    shutil.rmtree(board / "runs" / "20261127-090000")
    assert s.findings(WHO, "sn-b", "rev-b") == {"revision": "rev-b", "job_id": None, "findings": []}


def _running_job(s: BoardsService, board_id: str = "sn-b") -> Job:
    job = Job(
        id="job_0000000000aa",
        board_id=board_id,
        out_dir=s.boards_dir / board_id / "runs" / "x",
        model_label="FAKE MODEL",
        fake=True,
        started_at="2026-11-27T13:00:00+00:00",
        revision="rev-c",
    )
    s._jobs[job.id] = job
    return job


def test_the_example_is_not_imported_while_its_validation_runs(rt: BenchRuntime) -> None:
    """B-I2: a running job of sn-b reads its files; a job of another board does not count."""
    s = svc(rt)
    s.import_example(WHO)
    target = s.boards_dir / "sn-b"
    (target / "marker").write_text("x", encoding="utf-8")
    other = _running_job(s, "other-board")
    job = _running_job(s)
    with pytest.raises(ServiceError) as exc:
        s.import_example(WHO)
    assert exc.value.code is ReasonCode.NOT_ALLOWED
    assert "Wait for validation job_0000000000aa to finish." in exc.value.message
    assert exc.value.hint and "job_0000000000aa" in exc.value.hint
    assert (target / "marker").exists() and len(_records(rt, "board_imported")) == 1
    job.status = "finished"
    assert other.status == "running"
    s.import_example(WHO)
    assert not (target / "marker").exists()


def test_no_validation_starts_while_the_example_is_imported(rt: BenchRuntime) -> None:
    s = svc(rt)
    s.import_example(WHO)
    s._importing.add("sn-b")
    with pytest.raises(ServiceError) as exc:
        s.validate(WHO, "sn-b", fake=True)
    assert exc.value.code is ReasonCode.NOT_ALLOWED and "being imported" in exc.value.message


def test_the_import_is_staged_and_a_failure_keeps_the_old_board(
    rt: BenchRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B-M6: the new copy is made beside the board and renamed in. A failure at any step
    leaves the old board as it was and no hidden folder behind. R38-3: the failure record
    names no path."""
    s = svc(rt)
    s.import_example(WHO)
    target = s.boards_dir / "sn-b"
    (target / "marker").write_text("x", encoding="utf-8")
    rename = Path.rename

    def no_rename_in(self: Path, dst: Any) -> Any:
        if Path(dst) == target and self.name.startswith(".sn-b.tmp-"):
            raise OSError(28, "No space left on device", str(dst))
        return rename(self, dst)

    monkeypatch.setattr(Path, "rename", no_rename_in)
    with pytest.raises(ServiceError):
        s.import_example(WHO)
    assert (target / "marker").exists()  # the old copy is back in place
    assert sorted(p.name for p in s.boards_dir.iterdir()) == ["sn-b"]
    [failed] = _records(rt, "board_import_failed")
    assert failed["details"] == {"board": "sn-b", "error": "OSError: No space left on device"}
    monkeypatch.undo()
    s.import_example(WHO)
    assert not (target / "marker").exists()
    assert sorted(p.name for p in s.boards_dir.iterdir()) == ["sn-b"]
    assert s.list(WHO)[0]["id"] == "sn-b" and len(s.list(WHO)) == 1


def test_a_failed_decision_record_carries_no_path(
    rt: BenchRuntime, board: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R38-3: the error of finding_decision_failed is the class name and the OS text only."""

    def full(path: Path, data: bytes) -> None:
        raise OSError(28, "No space left on device", str(path))

    monkeypatch.setattr(signoff, "replace_file", full)
    with pytest.raises(ServiceError) as exc:
        svc(rt).decide(ADA, "sn-b", FAIL_ID, "known")
    assert "decisions.json" in exc.value.message  # the answer to the admin still names it
    [failed] = _records(rt, "finding_decision_failed")
    assert failed["details"]["error"] == "DecisionError: No space left on device"
    assert str(board) not in json.dumps(failed)


def test_register_refuses_the_installed_package(rt: BenchRuntime) -> None:
    """B-M3: decisions and sign-offs are never written there; the example is imported."""
    s = svc(rt)
    for path in (EXAMPLE_BOARD, EXAMPLE_BOARD / "revisions" / "rev-c"):
        with pytest.raises(ServiceError) as exc:
            s.register(WHO, str(path))
        assert exc.value.code is ReasonCode.NOT_ALLOWED
        assert exc.value.hint and exc.value.hint.startswith("Use Add the SN-B example.")
    assert not s.boards_dir.exists() or list(s.boards_dir.iterdir()) == []


def test_routes_take_ids_with_a_slash(rt: BenchRuntime, board: Path) -> None:
    """B-M2: the finding and requirement ids are path segments that may hold "/"."""
    admin = bearer(admin_token(rt))
    with TestClient(build_http_app(rt, "127.0.0.1", 7341), base_url="http://127.0.0.1:7341") as c:
        r = c.post(
            "/admin/boards/sn-b/findings/REQ/1a:fail/decision", json={"reason": "r"}, headers=admin
        )
        assert r.status_code == 400 and "'REQ/1a:fail'" in r.json()["error"]
        r = c.get("/admin/boards/sn-b/jobs/job_00000000000c/tickets/REQ/1", headers=admin)
        assert r.status_code == 400 and "REQ/1" in r.json()["error"]


def test_a_stored_job_shows_its_documents_and_test_basis(rt: BenchRuntime, board: Path) -> None:
    """A51: from report-data.json and test-basis.json, in the live job's shape."""
    s = svc(rt)
    out = board / "runs" / "20261127-100000"
    (out / "report-data.json").write_text(
        json.dumps(
            {
                "documents": [
                    {"name": "revisions/rev-c/docs/requirements.md", "sha256": "a" * 64},
                    {
                        "name": "revisions/rev-c/datasheets/ldo.md",
                        "sha256": "b" * 64,
                        "kind": "datasheets",
                        "chars": 1234,
                    },
                    {"sha256": "c" * 64},  # no name: left out
                ]
            }
        ),
        encoding="utf-8",
    )
    state = s.job(WHO, "sn-b", "job_00000000000c")["state"]
    assert state["documents"] == [
        {"name": "revisions/rev-c/docs/requirements.md", "kind": "docs", "chars": None},
        {"name": "revisions/rev-c/datasheets/ldo.md", "kind": "datasheets", "chars": 1234},
    ]
    basis = state["basis"]
    assert basis["revision"] == "C" and set(basis) == {
        "board",
        "revision",
        "requirements",
        "absolute_maximums",
    }
    idle = next(r for r in basis["requirements"] if r["id"] == "REQ-PWR-04")
    assert set(idle) == {"id", "title", "testable", "reason", "criteria"}
    assert s.job(WHO, "sn-b", "job_0000000000f1")["state"] == {}  # an old job: no files
    (out / "report-data.json").write_text("{oops", encoding="utf-8")
    assert set(s.job(WHO, "sn-b", "job_00000000000c")["state"]) == {"basis"}


def test_a_job_ends_with_its_agent_token_revoked_and_job_json_written_in_one_step(
    rt: BenchRuntime, board: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B-M4 and B-M5."""
    s = svc(rt)
    issued = rt.tokens.create("claude-agent", label="board validation sn-b", by=WHO)
    job = _running_job(s)
    job.agent_token_id = issued.id

    class Done:
        def run(self) -> int:
            assert rt.tokens.lookup(issued.value, touch=False) is not None  # usable meanwhile
            return 0

    written: list[Path] = []
    replace_file = signoff.replace_file

    def spy(path: Path, data: bytes) -> None:
        written.append(path)
        replace_file(path, data)

    monkeypatch.setattr(signoff, "replace_file", spy)
    job.pipeline = cast(Any, Done())
    s._run_job(job)
    assert job.status == "finished" and job.agent_token_id == issued.id
    assert rt.tokens.lookup(issued.value, touch=False) is None
    assert written == [job.out_dir / "job.json"]
    assert json.loads(written[0].read_text(encoding="utf-8"))["status"] == "finished"
    assert [p.name for p in job.out_dir.iterdir()] == ["job.json"]  # no temporary file left


def test_a_job_counts_as_running_until_its_job_json_is_written(
    rt: BenchRuntime, board: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R41: an import can't slip in between the job's end and its job.json, so no late
    runs/<stamp>/job.json lands inside a freshly imported copy."""
    s = svc(rt)
    job = _running_job(s)

    class Done:
        def run(self) -> int:
            return 0

    seen: list[str] = []
    replace_file = signoff.replace_file

    def spy(path: Path, data: bytes) -> None:
        seen.append(job.status)
        with pytest.raises(ServiceError) as exc:
            s.import_example(WHO)
        assert exc.value.code is ReasonCode.NOT_ALLOWED and job.id in exc.value.message
        replace_file(path, data)

    monkeypatch.setattr(signoff, "replace_file", spy)
    job.pipeline = cast(Any, Done())
    s._run_job(job)
    assert seen == ["running"] and job.status == "finished"
    assert json.loads((job.out_dir / "job.json").read_text(encoding="utf-8"))["status"] == (
        "finished"
    )


def test_an_import_sweeps_leftover_staging_folders(rt: BenchRuntime) -> None:
    """R41: a staged copy left by a crash is deleted, and so are old copies set aside when
    the board is in place."""
    s = svc(rt)
    s.import_example(WHO)
    for name in (".sn-b.tmp-aaaa0001", ".sn-b.tmp-aaaa0002", ".sn-b.old-aaaa0003"):
        (s.boards_dir / name / "docs").mkdir(parents=True)
    (s.boards_dir / ".other.tmp-aaaa0004").mkdir()  # not the example's: left alone
    s.import_example(WHO)
    assert sorted(p.name for p in s.boards_dir.iterdir()) == [".other.tmp-aaaa0004", "sn-b"]


def test_an_import_restores_the_old_copy_when_the_board_is_missing(rt: BenchRuntime) -> None:
    """R41: a crash between the two renames leaves no sn-b and one .sn-b.old-*. The import
    puts it back first, so its checks (decisions, sign-off) see the real board."""
    s = svc(rt)
    s.import_example(WHO)
    target = s.boards_dir / "sn-b"
    (target / "decisions.json").write_text("{}", encoding="utf-8")
    target.rename(s.boards_dir / ".sn-b.old-aaaa0001")
    with pytest.raises(ServiceError) as exc:  # restored, so the decisions are protected
        s.import_example(WHO)
    assert exc.value.code is ReasonCode.NOT_ALLOWED and "decisions" in exc.value.message
    assert (target / "decisions.json").is_file()
    assert sorted(p.name for p in s.boards_dir.iterdir()) == ["sn-b"]


def test_an_import_keeps_the_newest_of_several_old_copies(rt: BenchRuntime) -> None:
    s = svc(rt)
    s.boards_dir.mkdir(parents=True)
    mtimes = {".sn-b.old-aaaa0001": 1_000_000, ".sn-b.old-aaaa0002": 1_000_200}
    mtimes[".sn-b.old-aaaa0003"] = 1_000_100  # 0002 is the newest
    for name, mtime in mtimes.items():
        folder = s.boards_dir / name
        folder.mkdir()
        (folder / "decisions.json").write_text(name, encoding="utf-8")
        os.utime(folder, (mtime, mtime))
    with pytest.raises(ServiceError):
        s.import_example(WHO)
    target = s.boards_dir / "sn-b"
    assert (target / "decisions.json").read_text(encoding="utf-8") == ".sn-b.old-aaaa0002"
    assert sorted(p.name for p in s.boards_dir.iterdir()) == ["sn-b"]


def test_a_failed_import_over_a_link_puts_the_link_back(
    rt: BenchRuntime, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R41: the docs promise that a failure leaves the old board as it was, a link too."""
    s = svc(rt)
    s.boards_dir.mkdir(parents=True)
    elsewhere = tmp_path / "my-board"
    (elsewhere / "docs").mkdir(parents=True)
    target = s.boards_dir / "sn-b"
    target.symlink_to(elsewhere, target_is_directory=True)
    rename = Path.rename

    def no_rename_in(self: Path, dst: Any) -> Any:
        if Path(dst) == target and self.name.startswith(".sn-b.tmp-"):
            raise OSError(28, "No space left on device", str(dst))
        return rename(self, dst)

    monkeypatch.setattr(Path, "rename", no_rename_in)
    with pytest.raises(ServiceError):
        s.import_example(WHO)
    assert target.is_symlink() and target.resolve() == elsewhere.resolve()
    assert sorted(p.name for p in s.boards_dir.iterdir()) == ["sn-b"]
    assert (elsewhere / "docs").is_dir()
    monkeypatch.undo()
    s.import_example(WHO)
    assert not target.is_symlink() and (target / "revisions").is_dir()
    assert (elsewhere / "docs").is_dir()  # the linked folder's files stay where they are

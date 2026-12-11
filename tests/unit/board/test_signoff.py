"""The two-person sign-off (spec §7, Rulings 27 and 28): *validated by* and *released by*, each
signed by a named person (the admin token's label). Signing needs a decision on every fail and
not-tested finding. *Validated* freezes the revision report and its decisions in
`signed/<n>/` with the report's SHA-256, and the decisions of that draft become read-only.
*Released* needs *validated* first, a different person and an unchanged frozen copy. Every
sign-off is audited (synced) before anything is written. A new counting job starts draft n+1
and leaves `signed/<n>/` as it was."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from benchwarden.board import signoff
from benchwarden.board.revisions import Revision, find_revision
from benchwarden.board.run import EXAMPLE_BOARD
from benchwarden.errors import AuditUnavailable, ReasonCode
from benchwarden.serve import build_http_app
from benchwarden.services.admin import AdminService
from benchwarden.services.bench import BenchRuntime, ServiceError
from benchwarden.services.boards import BoardsService
from benchwarden.services.tokens import Actor
from tests.integration.conftest import make_project, start
from tests.mcp_server.test_http_app import admin_token, agent_token, bearer

from .test_revision_report import REV_C_JOB, _results, write_job

WHO = "lab-admin"
ADA = Actor(WHO, "tok_0000000a", "Ada Lovelace")
GRACE = Actor(WHO, "tok_0000000b", "Grace Hopper")
ADA_AGAIN = Actor(WHO, "tok_0000000c", "  ada LOVELACE ")  # her second token
NO_LABEL = Actor(WHO, "tok_0000000d", None)
BLANK_LABEL = Actor(WHO, "tok_0000000e", "   ")
BLOCKING = ("REQ-PWR-04a:fail", "REQ-CLK-01a:not_tested")
REV_C = Path("revisions") / "rev-c"
SIGNED_1 = REV_C / "signed" / "1"
JOB_2 = "job_0000000000c2"


@pytest.fixture
def rt(tmp_path: Path) -> Iterator[BenchRuntime]:
    runtime = start(make_project(tmp_path), tmp_path / "data")
    yield runtime
    runtime.shutdown()


@pytest.fixture
def board(rt: BenchRuntime) -> Path:
    """SN-B with a rev-b job and a rev-c job (idle 42.8 mA FAIL, REQ-CLK-01 NOT TESTED)."""
    target = rt.data_dir / "boards" / "sn-b"
    shutil.copytree(EXAMPLE_BOARD, target, ignore=shutil.ignore_patterns("bench"))
    write_job(target, "20261127-090000", "job_00000000000b", "rev-b", _results("B", i_idle=0.0363))
    write_job(
        target, "20261127-100000", REV_C_JOB, "rev-c", _results("C", i_idle=0.0428, i_active=0.0889)
    )
    return target


def svc(rt: BenchRuntime) -> BoardsService:
    return BoardsService(rt, AdminService(rt))


def named_token(rt: BenchRuntime, label: str) -> str:
    """A token of the admin principal that carries a person's name, as `token create` makes."""
    return str(AdminService(rt).token_create(WHO, WHO, label=label)["token"])


def decide_all(s: BoardsService, actor: Actor = ADA) -> None:
    for finding_id in BLOCKING:
        s.decide(actor, "sn-b", finding_id, "Known on rev C.")


def records(rt: BenchRuntime, event: str) -> list[dict[str, Any]]:
    rt.audit.flush()
    lines = "".join(p.read_text() for p in sorted((rt.data_dir / "audit").glob("*.jsonl")))
    found = [json.loads(x) for x in lines.splitlines() if x.strip()]
    return [r for r in found if r["kind"] == "admin" and r["event"] == event]


def refused(call: Any) -> ServiceError:
    with pytest.raises(ServiceError) as exc:
        call()
    assert exc.value.code is ReasonCode.NOT_ALLOWED, exc.value.message
    assert exc.value.message.endswith(".") and exc.value.hint, exc.value.message
    for word in ("—", "!", "certified", "safety function"):
        assert word not in exc.value.message + exc.value.hint
    return exc.value


def snapshot(folder: Path) -> dict[str, bytes]:
    return {
        p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file()
    }


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def rev_c(board: Path) -> Revision:
    return find_revision(board, "rev-c")


# ------------------------------------------------------------------ the brief's tests
def test_a_token_without_a_label_is_refused(rt: BenchRuntime, board: Path) -> None:
    s = svc(rt)
    decide_all(s)
    for actor in (NO_LABEL, BLANK_LABEL):
        err = refused(lambda a=actor: s.sign(a, "sn-b", "rev-c", "validated"))
        assert "label" in err.message
        assert err.hint is not None
        assert '`benchwarden token create --principal lab-admin --label "Your Name"`' in err.hint
    assert not (board / REV_C / "signed").exists()
    assert records(rt, "report_signed") == []


def test_an_open_fail_finding_is_refused(rt: BenchRuntime, board: Path) -> None:
    s = svc(rt)
    s.decide(ADA, "sn-b", "REQ-CLK-01a:not_tested", "No clock probe on this bench.")
    err = refused(lambda: s.sign(ADA, "sn-b", "rev-c", "validated"))
    assert "REQ-PWR-04a:fail" in err.message and "REQ-CLK-01a" not in err.message
    s.decide(ADA, "sn-b", "REQ-PWR-04a:fail", "Known on rev C.")
    s.sign(ADA, "sn-b", "rev-c", "validated")  # now every blocking finding has a decision
    assert (board / SIGNED_1 / "report.html").is_file()


def test_an_open_not_tested_finding_is_refused_and_near_limit_does_not_block(
    rt: BenchRuntime, board: Path
) -> None:
    s = svc(rt)
    s.decide(ADA, "sn-b", "REQ-PWR-04a:fail", "Known on rev C.")
    err = refused(lambda: s.sign(ADA, "sn-b", "rev-c", "validated"))
    assert "REQ-CLK-01a:not_tested" in err.message
    open_kinds = {f["kind"] for f in s.findings(WHO, "sn-b", "rev-c")["findings"]}
    assert "near_limit" in open_kinds  # undecided, and it does not block
    s.decide(ADA, "sn-b", "REQ-CLK-01a:not_tested", "No clock probe.")
    assert s.sign(ADA, "sn-b", "rev-c", "validated")["status"] == "validated"


def test_released_before_validated_is_refused(rt: BenchRuntime, board: Path) -> None:
    s = svc(rt)
    decide_all(s)
    err = refused(lambda: s.sign(GRACE, "sn-b", "rev-c", "released"))
    assert "not validated yet" in err.message
    assert not (board / REV_C / "signed").exists()
    assert records(rt, "report_signed") == []


def test_the_same_person_cannot_sign_both_roles(rt: BenchRuntime, board: Path) -> None:
    s = svc(rt)
    decide_all(s)
    s.sign(ADA, "sn-b", "rev-c", "validated")
    before = snapshot(board / SIGNED_1)
    for same in (ADA, Actor(WHO, ADA.token_id, "Someone Else"), ADA_AGAIN):
        err = refused(lambda a=same: s.sign(a, "sn-b", "rev-c", "released"))
        assert "different person" in err.message
    assert snapshot(board / SIGNED_1) == before
    assert len(records(rt, "report_signed")) == 1


def test_happy_path_writes_both_signatures_with_the_hash_of_the_frozen_file(
    rt: BenchRuntime, board: Path
) -> None:
    s = svc(rt)
    decide_all(s)
    decisions_then = (board / REV_C / "decisions.json").read_bytes()
    out = s.sign(ADA, "sn-b", "rev-c", "validated")
    folder = board / SIGNED_1
    assert sorted(p.name for p in folder.iterdir()) == [
        "decisions.json",
        "report.html",
        "signature.json",
    ]
    assert sorted(p.name for p in folder.parent.iterdir()) == ["1"]  # no temp folder left
    digest = sha(folder / "report.html")
    assert out["signature"] == {
        "role": "validated",
        "by": "Ada Lovelace",
        "token_id": ADA.token_id,
        "at": out["signature"]["at"],
        "sha256": digest,
        "number": 1,
        "job_id": REV_C_JOB,
        "decisions_sha256": sha(folder / "decisions.json"),
    }
    assert out["status"] == "validated" and out["draft"] == 1 and out["revision"] == "rev-c"
    assert (folder / "decisions.json").read_bytes() == decisions_then

    released = s.sign(GRACE, "sn-b", "rev-c", "released")
    assert released["status"] == "released"
    assert released["signature"]["sha256"] == digest
    stored = json.loads((folder / "signature.json").read_text(encoding="utf-8"))
    assert stored["job_id"] == REV_C_JOB
    assert stored["decisions_sha256"] == hashlib.sha256(decisions_then).hexdigest()
    assert released["signature"]["decisions_sha256"] == stored["decisions_sha256"]
    assert [(e["role"], e["by"], e["sha256"]) for e in stored["signatures"]] == [
        ("validated", "Ada Lovelace", digest),
        ("released", "Grace Hopper", digest),
    ]
    assert sha(folder / "report.html") == digest  # released attests the frozen copy as it is
    got = signoff.load_signatures(rev_c(board))
    assert [(g.role, g.by, g.number, g.job_id) for g in got] == [
        ("validated", "Ada Lovelace", 1, REV_C_JOB),
        ("released", "Grace Hopper", 1, REV_C_JOB),
    ]
    assert [p.name for p in folder.iterdir() if p.name.startswith(".")] == []


def test_decisions_are_read_only_from_the_first_signature(rt: BenchRuntime, board: Path) -> None:
    """Ruling 28: from *validated*, not only after *released*."""
    s = svc(rt)
    decide_all(s)
    s.sign(ADA, "sn-b", "rev-c", "validated")
    path = board / REV_C / "decisions.json"
    before = path.read_bytes()
    err = refused(lambda: s.decide(ADA, "sn-b", "REQ-PWR-05a:near_limit", "fine"))
    assert "read-only" in err.message and "draft 2" in (err.hint or "")
    s.sign(GRACE, "sn-b", "rev-c", "released")
    err = refused(lambda: s.decide(GRACE, "sn-b", "REQ-PWR-04a:fail", "changed my mind"))
    assert "read-only" in err.message
    assert path.read_bytes() == before
    assert len(records(rt, "finding_decision")) == len(BLOCKING)


def test_a_new_job_creates_draft_2_and_leaves_signed_1_byte_identical(
    rt: BenchRuntime, board: Path
) -> None:
    s = svc(rt)
    decide_all(s)
    s.sign(ADA, "sn-b", "rev-c", "validated")
    s.sign(GRACE, "sn-b", "rev-c", "released")
    before = snapshot(board / SIGNED_1)
    write_job(board, "20261127-140000", JOB_2, "rev-c", _results("C", i_idle=0.0431))

    report = json.loads(s.revision_report(WHO, "sn-b", "rev-c", "json")[0])
    assert report["job_id"] == JOB_2
    assert report["sign_off"]["status"] == "draft" and report["sign_off"]["other_copies"] == [1]
    # the new draft takes decisions again, and released still needs validated first
    err = refused(lambda: s.sign(GRACE, "sn-b", "rev-c", "released"))
    assert "draft 2" in err.message.lower()
    s.decide(ADA, "sn-b", "REQ-PWR-04a:fail", "Still the rev C regulator.")
    out = s.sign(GRACE, "sn-b", "rev-c", "validated")  # a different role per draft is fine
    assert out["draft"] == 2 and out["signature"]["job_id"] == JOB_2
    assert snapshot(board / SIGNED_1) == before
    assert sorted(p.name for p in (board / REV_C / "signed").iterdir()) == ["1", "2"]


def test_a_new_job_starts_a_new_draft_whatever_the_state_of_the_last_one(
    rt: BenchRuntime, board: Path
) -> None:
    s = svc(rt)
    decide_all(s)
    s.sign(ADA, "sn-b", "rev-c", "validated")  # validated, never released
    write_job(board, "20261127-140000", JOB_2, "rev-c", _results("C", i_idle=0.0428))
    err = refused(lambda: s.sign(GRACE, "sn-b", "rev-c", "released"))
    assert "Draft 2" in err.message
    state = signoff.draft_state(rev_c(board), JOB_2)
    assert state.number == 2 and not state.frozen and state.status == "draft"


# ------------------------------------------------------------------ more refusals
def test_a_second_signature_of_the_same_role_is_refused(rt: BenchRuntime, board: Path) -> None:
    s = svc(rt)
    decide_all(s)
    s.sign(ADA, "sn-b", "rev-c", "validated")
    err = refused(lambda: s.sign(GRACE, "sn-b", "rev-c", "validated"))
    assert "already validated by Ada Lovelace" in err.message
    s.sign(GRACE, "sn-b", "rev-c", "released")
    other = Actor(WHO, "tok_0000000f", "Katherine Johnson")
    err = refused(lambda: s.sign(other, "sn-b", "rev-c", "released"))
    assert "already released by Grace Hopper" in err.message
    assert len(records(rt, "report_signed")) == 2


def test_a_revision_without_a_counting_job_is_refused(rt: BenchRuntime, board: Path) -> None:
    shutil.rmtree(board / "runs" / "20261127-100000")
    err = refused(lambda: svc(rt).sign(ADA, "sn-b", "rev-c", "validated"))
    assert "no job that tested anything" in err.message
    assert not (board / REV_C / "signed").exists()


def test_released_refuses_a_changed_frozen_copy(rt: BenchRuntime, board: Path) -> None:
    s = svc(rt)
    decide_all(s)
    s.sign(ADA, "sn-b", "rev-c", "validated")
    frozen = board / SIGNED_1 / "report.html"
    frozen.write_bytes(frozen.read_bytes().replace(b"Ada Lovelace", b"Ada L."))
    err = refused(lambda: s.sign(GRACE, "sn-b", "rev-c", "released"))
    assert "no longer matches" in err.message
    frozen.unlink()
    err = refused(lambda: s.sign(GRACE, "sn-b", "rev-c", "released"))
    assert "signed/1/report.html" in err.message
    assert len(records(rt, "report_signed")) == 1


def test_released_refuses_changed_frozen_decisions(rt: BenchRuntime, board: Path) -> None:
    """Ruling 30: the frozen decisions.json has its own SHA-256; changed alone, it blocks."""
    s = svc(rt)
    decide_all(s)
    s.sign(ADA, "sn-b", "rev-c", "validated")
    frozen = board / SIGNED_1 / "decisions.json"
    report_before = (board / SIGNED_1 / "report.html").read_bytes()
    frozen.write_bytes(frozen.read_bytes().replace(b"Known on rev C.", b"Known on rev D."))
    err = refused(lambda: s.sign(GRACE, "sn-b", "rev-c", "released"))
    assert "signed/1/decisions.json no longer matches" in err.message
    assert (board / SIGNED_1 / "report.html").read_bytes() == report_before  # untouched
    assert len(records(rt, "report_signed")) == 1


def test_a_signed_copy_without_a_decisions_hash_is_never_released(
    rt: BenchRuntime, board: Path
) -> None:
    """A Task 13 style file (no decisions_sha256) still reads, but released can't attest it."""
    s = svc(rt)
    decide_all(s)
    s.sign(ADA, "sn-b", "rev-c", "validated")
    path = board / SIGNED_1 / "signature.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    del data["decisions_sha256"]
    path.write_text(json.dumps(data), encoding="utf-8")
    [validated] = signoff.load_signatures(rev_c(board))
    assert validated.decisions_sha256 is None
    err = refused(lambda: s.sign(GRACE, "sn-b", "rev-c", "released"))
    assert "no SHA-256 for decisions.json" in err.message
    data["decisions_sha256"] = "xyz"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(signoff.SignatureError, match="decisions_sha256"):
        signoff.load_signatures(rev_c(board))


def test_role_and_principal_are_checked(rt: BenchRuntime, board: Path) -> None:
    s = svc(rt)
    for role in ("approved", None, 3, "Validated"):
        with pytest.raises(ServiceError) as exc:
            s.sign(ADA, "sn-b", "rev-c", role)
        assert exc.value.code is ReasonCode.INVALID_PARAMS
    with pytest.raises(ServiceError) as exc:
        s.sign(Actor("claude-agent", "tok_00000001", "agent"), "sn-b", "rev-c", "validated")
    assert exc.value.code is ReasonCode.ROLE_FORBIDS
    for args in (("nope", "rev-c"), ("sn-b", "rev-Z")):
        with pytest.raises(ServiceError) as exc:
            s.sign(ADA, *args, "validated")
        assert exc.value.code is ReasonCode.INVALID_PARAMS


def test_a_board_in_the_installed_package_is_never_signed(rt: BenchRuntime) -> None:
    s = svc(rt)
    s.boards_dir.mkdir(parents=True)  # a link made by hand: register refuses the package
    (s.boards_dir / "sn-b").symlink_to(EXAMPLE_BOARD, target_is_directory=True)
    err = refused(lambda: s.sign(ADA, "sn-b", "rev-c", "validated"))
    assert "installed BenchWarden package" in err.message
    assert not list(EXAMPLE_BOARD.rglob("signed"))


def test_a_damaged_signature_file_refuses_signing_and_deciding(
    rt: BenchRuntime, board: Path
) -> None:
    s = svc(rt)
    decide_all(s)
    s.sign(ADA, "sn-b", "rev-c", "validated")
    (board / SIGNED_1 / "signature.json").write_bytes(b"\xff\xfe not utf-8")
    for call in (  # the hint names the audit record's keys, by_id among them (Ruling 29)
        lambda: s.sign(GRACE, "sn-b", "rev-c", "released"),
        lambda: s.decide(ADA, "sn-b", "REQ-PWR-05a:near_limit", "fine"),
        lambda: s.revision_report(WHO, "sn-b", "rev-c", "json"),
    ):
        err = refused(call)
        assert "signature.json" in err.message
        assert err.hint is not None and "by_id" in err.hint and "report_signed" in err.hint
        assert "report_sign_failed record follows" in err.hint and "record's ts" in err.hint


# ------------------------------------------------------------------ audit and atomic writes
def test_the_audit_record_comes_before_the_files(
    rt: BenchRuntime, board: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = svc(rt)
    decide_all(s)
    seen: list[bool] = []
    append = rt.audit.append

    def spy(kind: Any, **kw: Any) -> Any:
        if kw.get("event") == "report_signed":
            assert kw["sync"] is True
            seen.append((board / SIGNED_1 / "signature.json").is_file())
        return append(kind, **kw)

    monkeypatch.setattr(rt.audit, "append", spy)
    out = s.sign(ADA, "sn-b", "rev-c", "validated")
    s.sign(GRACE, "sn-b", "rev-c", "released")
    assert seen == [False, True]  # released appends to the file validated wrote
    validated, released = records(rt, "report_signed")
    assert validated["principal"] == WHO
    assert validated["details"] == {
        "board": "sn-b",
        "revision": "rev-c",
        "role": "validated",
        "by": "Ada Lovelace",
        "by_id": ADA.token_id,  # not "token_id": the audit redacts "token" keys (AUD-6)
        "sha256": out["signature"]["sha256"],
        "decisions_sha256": sha(board / SIGNED_1 / "decisions.json"),
        "number": 1,
        "job_id": REV_C_JOB,
    }
    assert released["details"]["decisions_sha256"] == validated["details"]["decisions_sha256"]
    assert released["details"]["role"] == "released"
    assert released["details"]["by"] == "Grace Hopper"
    assert released["details"]["sha256"] == out["signature"]["sha256"]


def test_an_audit_failure_writes_nothing(
    rt: BenchRuntime, board: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = svc(rt)
    decide_all(s)
    append = rt.audit.append

    def broken(kind: Any, **kw: Any) -> Any:
        if kw.get("event") == "report_signed":
            raise AuditUnavailable("disk full")
        return append(kind, **kw)

    monkeypatch.setattr(rt.audit, "append", broken)
    with pytest.raises(AuditUnavailable):
        s.sign(ADA, "sn-b", "rev-c", "validated")
    assert not (board / REV_C / "signed").exists()
    monkeypatch.setattr(rt.audit, "append", append)
    s.sign(ADA, "sn-b", "rev-c", "validated")
    before = snapshot(board / SIGNED_1)
    monkeypatch.setattr(rt.audit, "append", broken)
    with pytest.raises(AuditUnavailable):
        s.sign(GRACE, "sn-b", "rev-c", "released")
    assert snapshot(board / SIGNED_1) == before


def test_a_failed_validated_write_leaves_no_half_folder_and_is_audited(
    rt: BenchRuntime, board: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = svc(rt)
    decide_all(s)

    def broken(src: object, dst: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "rename", broken)
    err = refused(lambda: s.sign(ADA, "sn-b", "rev-c", "validated"))
    assert "could not be saved" in err.message and "No space left" in err.message
    # the first copy creates signed/ with it: no signed/, no 1/, no temp folder is left
    assert not (board / REV_C / "signed").exists()
    assert [p.name for p in (board / REV_C).iterdir() if p.name.startswith(".")] == []
    assert len(records(rt, "report_signed")) == 1
    [failed] = records(rt, "report_sign_failed")
    assert (
        failed["details"]["role"] == "validated" and "No space left" in failed["details"]["error"]
    )
    monkeypatch.undo()
    s.sign(ADA, "sn-b", "rev-c", "validated")  # the same draft number once it can be written
    assert (board / SIGNED_1 / "signature.json").is_file()


def test_a_failed_released_write_leaves_the_signature_file_as_it_was(
    rt: BenchRuntime, board: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = svc(rt)
    decide_all(s)
    s.sign(ADA, "sn-b", "rev-c", "validated")
    before = snapshot(board / SIGNED_1)

    def broken(src: object, dst: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "replace", broken)
    err = refused(lambda: s.sign(GRACE, "sn-b", "rev-c", "released"))
    assert "could not be saved" in err.message
    assert snapshot(board / SIGNED_1) == before
    assert [r["details"]["role"] for r in records(rt, "report_sign_failed")] == ["released"]


def test_a_failed_write_whose_failure_record_fails_too_is_503(
    rt: BenchRuntime, board: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = svc(rt)
    decide_all(s)
    append = rt.audit.append

    def broken_failure(kind: Any, **kw: Any) -> Any:
        if kw.get("event") == "report_sign_failed":
            raise AuditUnavailable("disk full")
        return append(kind, **kw)

    def broken_rename(src: object, dst: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(rt.audit, "append", broken_failure)
    monkeypatch.setattr(os, "rename", broken_rename)
    with pytest.raises(AuditUnavailable):
        s.sign(ADA, "sn-b", "rev-c", "validated")
    assert not (board / REV_C / "signed").exists()


# ------------------------------------------------------------------ the frozen report
def test_the_frozen_report_shows_the_validated_signature_without_its_hash(
    rt: BenchRuntime, board: Path
) -> None:
    s = svc(rt)
    decide_all(s)
    out = s.sign(ADA, "sn-b", "rev-c", "validated")
    html = (board / SIGNED_1 / "report.html").read_text(encoding="utf-8")
    block = html.split('id="h-signoff"', 1)[1].split("</section>", 1)[0]
    assert "Validated by Ada Lovelace on " in block and "Draft" not in block
    assert "Released by" not in block
    assert out["signature"]["sha256"] not in html and out["signature"]["sha256"][:8] not in block
    assert "signed copy 1" in block and "signature.json" in block
    assert "tamper-evident" in block
    # rendered with a fixed time: the signing time, the same as the signature's
    stamp = datetime.fromisoformat(out["signature"]["at"]).strftime("%Y-%m-%d %H:%M:%S UTC")
    assert f"Generated {stamp}" in html
    assert "Accepted by Ada Lovelace" in html  # the decisions it froze


def test_the_report_shows_the_signed_state_once_signed(rt: BenchRuntime, board: Path) -> None:
    s = svc(rt)
    decide_all(s)
    digest = s.sign(ADA, "sn-b", "rev-c", "validated")["signature"]["sha256"]
    s.sign(GRACE, "sn-b", "rev-c", "released")
    html = s.revision_report(WHO, "sn-b", "rev-c", "html")[0].decode("utf-8")
    block = html.split('id="h-signoff"', 1)[1].split("</section>", 1)[0]
    assert "Validated by Ada Lovelace on " in block and "Released by Grace Hopper on " in block
    assert f"{digest[:8]}…" in block and "Draft" not in block
    doc = json.loads(s.revision_report(WHO, "sn-b", "rev-c", "json")[0])
    sign_off = doc["sign_off"]
    assert sign_off["status"] == "released" and sign_off["copy"] == 1
    assert sign_off["released_at"] == sign_off["signatures"][1]["at"]
    assert sign_off["other_copies"] == []


# ------------------------------------------------------------------ draft_state
def test_draft_state_follows_the_job_and_the_signed_copies(board: Path) -> None:
    rev = rev_c(board)
    state = signoff.draft_state(rev, REV_C_JOB)
    assert (state.number, state.job_id, state.signatures, state.frozen) == (1, REV_C_JOB, (), False)
    assert state.status == "draft" and state.signed("validated") is None
    folder = board / SIGNED_1
    folder.mkdir(parents=True)
    entry = {
        "role": "validated",
        "by": "Ada Lovelace",
        "token_id": "tok_0000000a",
        "at": "2026-12-02T10:00:00+00:00",
        "sha256": "1" * 64,
    }
    (folder / "signature.json").write_text(
        json.dumps({"job_id": REV_C_JOB, "signatures": [entry]}), encoding="utf-8"
    )
    state = signoff.draft_state(rev, REV_C_JOB)
    assert state.number == 1 and state.frozen and state.status == "validated"
    validated = state.signed("validated")
    assert validated is not None and validated.by == "Ada Lovelace"
    later = signoff.draft_state(rev, JOB_2)
    assert later.number == 2 and not later.frozen
    (board / REV_C / "signed" / "3").mkdir()  # a folder nobody signed is never reused
    assert signoff.draft_state(rev, JOB_2).number == 4
    assert signoff.draft_state(rev, None).frozen is False


@pytest.mark.parametrize(
    ("label", "token_id", "same"),
    [
        ("Ada Lovelace", "tok_0000000a", True),
        ("Someone", "tok_0000000a", True),
        ("  ada lovelace\t", "tok_0000000z", True),
        ("ADA LOVELACE", "tok_0000000z", True),
        ("Ada Lovelace-King", "tok_0000000z", False),
        ("Grace Hopper", "tok_0000000b", False),
    ],
)
def test_same_person_is_the_same_token_or_the_same_label(
    label: str, token_id: str, same: bool
) -> None:
    signed = signoff.Signature(
        role="validated",
        by="Ada Lovelace",
        token_id="tok_0000000a",  # noqa: S106 - a token id, not a secret
        at="2026-12-02T10:00:00+00:00",
        sha256="1" * 64,
        number=1,
        job_id=REV_C_JOB,
    )
    assert signoff.same_person(signed, Actor(WHO, token_id, label)) is same


def test_unreadable_text_is_a_signature_or_decision_error(board: Path) -> None:
    rev = rev_c(board)
    folder = board / SIGNED_1
    folder.mkdir(parents=True)
    (folder / "signature.json").write_bytes(b'{"job_id": "\xff"}')
    with pytest.raises(signoff.SignatureError, match=r"signature\.json"):
        signoff.load_signatures(rev)
    (board / REV_C / "decisions.json").write_bytes(b'{"decisions": ["\xff"]}')
    with pytest.raises(signoff.DecisionError, match=r"decisions\.json"):
        signoff.load_decisions(rev)


# ------------------------------------------------------------------ the route
def test_sign_route(rt: BenchRuntime, board: Path) -> None:
    path = "/admin/boards/sn-b/revisions/rev-c/sign"
    with TestClient(build_http_app(rt, "127.0.0.1", 7341), base_url="http://127.0.0.1:7341") as c:
        assert c.post(path, json={"role": "validated"}).status_code == 401
        denied = c.post(path, json={"role": "validated"}, headers=bearer(agent_token(rt)))
        assert denied.status_code == 403
        admin = bearer(admin_token(rt))
        bad = c.post(path, json={"role": "approved"}, headers=admin)
        assert bad.status_code == 400 and bad.json()["code"] == "INVALID_PARAMS"
        open_ = c.post(path, json={"role": "validated"}, headers=admin)
        assert open_.status_code == 409 and open_.json()["code"] == "NOT_ALLOWED"
        assert open_.json()["hint"]
        for finding_id in BLOCKING:
            got = c.post(
                f"/admin/boards/sn-b/findings/{finding_id}/decision",
                json={"reason": "known", "revision": "rev-c"},
                headers=admin,
            )
            assert got.status_code == 200
        ok = c.post(path, json={"role": "validated"}, headers=admin)
        # Ruling 31: the shared bootstrap token is no person, whatever its label says
        assert ok.status_code == 409 and ok.json()["code"] == "NOT_ALLOWED"
        assert "bootstrap admin token" in ok.json()["error"]
        assert "--label" in ok.json()["hint"]
        ada = bearer(named_token(rt, "Ada Lovelace"))
        ok = c.post(path, json={"role": "validated"}, headers=ada)
        assert ok.status_code == 200, ok.text
        assert ok.headers["cache-control"] == "no-store"
        assert ok.json()["signature"]["by"] == "Ada Lovelace"
        assert ok.json()["status"] == "validated"
        same = c.post(path, json={"role": "released"}, headers=ada)
        assert same.status_code == 409 and "different person" in same.json()["error"]
        grace = bearer(named_token(rt, "Grace Hopper"))
        released = c.post(path, json={"role": "released"}, headers=grace)
        assert released.status_code == 200 and released.json()["status"] == "released"
        report = c.get("/admin/boards/sn-b/revisions/rev-c/report?format=json", headers=admin)
        assert report.json()["sign_off"]["status"] == "released"


def test_sign_route_fails_closed_without_the_audit(
    rt: BenchRuntime, board: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    decide_all(svc(rt))
    append = rt.audit.append

    def broken(kind: Any, **kw: Any) -> Any:
        if kw.get("event") == "report_signed":
            raise AuditUnavailable("disk full")
        return append(kind, **kw)

    monkeypatch.setattr(rt.audit, "append", broken)
    with TestClient(build_http_app(rt, "127.0.0.1", 7341), base_url="http://127.0.0.1:7341") as c:
        r = c.post(
            "/admin/boards/sn-b/revisions/rev-c/sign",
            json={"role": "validated"},
            headers=bearer(named_token(rt, "Ada Lovelace")),
        )
    assert r.status_code == 503 and r.json()["code"] == "AUDIT_UNAVAILABLE"
    assert not (board / REV_C / "signed").exists()


def test_signing_is_serialised_with_the_decisions(rt: BenchRuntime, board: Path) -> None:
    """The sign-off takes the same per-board lock as the decisions."""
    import threading

    s = svc(rt)
    decide_all(s)
    lock = s._board_lock(board)
    done = threading.Event()
    with lock:
        worker = threading.Thread(
            target=lambda: (s.sign(ADA, "sn-b", "rev-c", "validated"), done.set())
        )
        worker.start()
        assert not done.wait(0.3)
        assert not (board / REV_C / "signed").exists()
    worker.join(10)
    assert done.is_set() and (board / SIGNED_1).is_dir()


def test_the_signing_time_is_utc_from_the_bench_clock(rt: BenchRuntime, board: Path) -> None:
    s = svc(rt)
    decide_all(s)
    at = s.sign(ADA, "sn-b", "rev-c", "validated")["signature"]["at"]
    assert at == rt.clock.now_utc().astimezone(UTC).isoformat(timespec="seconds")


def test_a_job_that_finishes_while_signing_is_refused(
    rt: BenchRuntime, board: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The frozen report must show the job the draft was read for."""
    s = svc(rt)
    decide_all(s)
    check = signoff.check_sign

    def late_job(*args: Any) -> None:
        check(*args)
        write_job(board, "20261127-140000", JOB_2, "rev-c", _results("C", i_idle=0.0428))

    monkeypatch.setattr(signoff, "check_sign", late_job)
    err = refused(lambda: s.sign(ADA, "sn-b", "rev-c", "validated"))
    assert "finished while signing" in err.message
    assert not (board / REV_C / "signed").exists()
    assert records(rt, "report_signed") == []


def test_write_signature_refuses_what_check_sign_would_not_pass(board: Path) -> None:
    rev = rev_c(board)
    state = signoff.draft_state(rev, REV_C_JOB)
    now = datetime(2026, 12, 2, 10, 0, tzinfo=UTC)
    released = signoff.new_signature(state, "released", GRACE, "1" * 64, now)
    with pytest.raises(signoff.SignatureError, match="no validated signature"):
        signoff.write_signature(rev, released)  # no signed/1/ yet
    validated = signoff.new_signature(state, "validated", ADA, "1" * 64, now)
    with pytest.raises(ValueError, match="SHA-256"):
        signoff.write_signature(rev, validated, report_html="<p>x</p>", decisions=b"{}")
    html = "<p>frozen</p>"
    wrong = signoff.new_signature(
        state, "validated", ADA, signoff.report_sha256(html), now, decisions_sha256="2" * 64
    )
    with pytest.raises(ValueError, match="SHA-256"):
        signoff.write_signature(rev, wrong, report_html=html, decisions=b"{}")
    with pytest.raises(ValueError, match="label"):
        signoff.new_signature(state, "validated", NO_LABEL, "1" * 64, now)
    good = signoff.new_signature(
        state,
        "validated",
        ADA,
        signoff.report_sha256(html),
        now,
        decisions_sha256=signoff.decisions_sha256(b"{}"),
    )
    (board / SIGNED_1).mkdir(parents=True)  # someone made the folder by hand
    with pytest.raises(signoff.SignatureError, match="can't be written"):
        signoff.write_signature(rev, good, report_html=html, decisions=b"{}")
    assert list((board / SIGNED_1).iterdir()) == []
    assert sorted(p.name for p in (board / REV_C / "signed").iterdir()) == ["1"]  # no temp left


def test_a_damaged_decisions_file_is_never_frozen(rt: BenchRuntime, board: Path) -> None:
    s = svc(rt)
    decide_all(s)
    (board / REV_C / "decisions.json").write_text("{oops", encoding="utf-8")
    err = refused(lambda: s.sign(ADA, "sn-b", "rev-c", "validated"))
    assert "decisions.json" in err.message
    assert not (board / REV_C / "signed").exists()


# ------------------------------------------------------------------ fix round 1
def test_the_shared_bootstrap_token_never_signs(rt: BenchRuntime, board: Path) -> None:
    """Ruling 31: known by its record id from the token store, never by its label."""
    s = svc(rt)
    decide_all(s)
    bootstrap = rt.tokens.lookup(admin_token(rt))
    assert bootstrap is not None and bootstrap.bootstrap is True
    for actor in (bootstrap, Actor(WHO, bootstrap.token_id, "Ada Lovelace", bootstrap=True)):
        err = refused(lambda a=actor: s.sign(a, "sn-b", "rev-c", "validated"))
        assert "shared bootstrap admin token" in err.message
        assert '--label "Your Name"' in (err.hint or "")
    assert not (board / REV_C / "signed").exists()
    assert records(rt, "report_signed") == []
    # a named token is never the bootstrap one, whatever label it carries
    lookalike = rt.tokens.lookup(named_token(rt, "bootstrap admin token"))
    assert lookalike is not None and lookalike.bootstrap is False
    ada = rt.tokens.lookup(named_token(rt, "Ada Lovelace"))
    assert ada is not None and ada.bootstrap is False
    assert s.sign(ada, "sn-b", "rev-c", "validated")["signature"]["by"] == "Ada Lovelace"


def test_a_bootstrap_token_from_before_the_flag_is_marked_at_start(rt: BenchRuntime) -> None:
    """An admin.token written before the store kept bootstrap ids is marked at the next start
    (`bootstrap_admin`), so an older bench can't dodge the rule."""
    from benchwarden.services.tokens import BOOTSTRAP_IDS

    value = admin_token(rt)
    assert rt.store.delete_runtime(BOOTSTRAP_IDS)
    before = rt.tokens.lookup(value)
    assert before is not None and before.bootstrap is False
    rt.tokens.bootstrap_admin(rt.data_dir, rt.first_human_admin())
    after = rt.tokens.lookup(value)
    assert after is not None and after.bootstrap is True
    assert rt.tokens.bootstrap_ids() == frozenset({after.token_id})


@pytest.mark.parametrize("tamper", ["report.html", "decisions.json", "gone"])
def test_the_live_report_checks_the_signed_copy(rt: BenchRuntime, board: Path, tamper: str) -> None:
    s = svc(rt)
    decide_all(s)
    s.sign(ADA, "sn-b", "rev-c", "validated")

    def block() -> tuple[str, dict[str, Any]]:
        html = s.revision_report(WHO, "sn-b", "rev-c", "html")[0].decode("utf-8")
        doc = json.loads(s.revision_report(WHO, "sn-b", "rev-c", "json")[0])
        return html.split('id="h-signoff"', 1)[1].split("</section>", 1)[0], doc["sign_off"]

    text, sign_off = block()
    assert "as they were validated" in text and sign_off["copy_intact"] is True
    assert "no longer matches" not in text
    if tamper == "gone":
        (board / SIGNED_1 / "report.html").unlink()
    else:
        path = board / SIGNED_1 / tamper
        path.write_bytes(path.read_bytes() + b" ")
    text, sign_off = block()
    assert "The signed copy no longer matches its recorded hash." in text
    assert "as they were validated" not in text
    assert sign_off["copy_intact"] is False and sign_off["status"] == "validated"


def test_an_empty_signed_folder_never_blocks_a_re_import(rt: BenchRuntime) -> None:
    """Ruling 24 looks for numbered signed copies, not for the bare folder."""
    s = svc(rt)
    s.import_example(WHO)
    target = s.boards_dir / "sn-b"
    (target / REV_C / "signed").mkdir()
    (target / REV_C / "signed" / ".tmp-1-abcd1234").mkdir()  # not a copy
    s.import_example(WHO)
    (target / REV_C / "signed" / "1").mkdir(parents=True)
    with pytest.raises(ServiceError) as exc:
        s.import_example(WHO)
    assert exc.value.code is ReasonCode.NOT_ALLOWED
    assert "revisions/rev-c/signed/1" in exc.value.message


def test_two_signers_racing_for_one_draft(rt: BenchRuntime, board: Path) -> None:
    """Two people sign *validated* on the same draft at once: one wins, the other is refused,
    and the audit holds one report_signed record."""
    import threading

    s = svc(rt)
    decide_all(s)
    start = threading.Barrier(2)
    outcomes: dict[str, object] = {}

    def sign(actor: Actor) -> None:
        start.wait(5)
        try:
            outcomes[actor.label or ""] = s.sign(actor, "sn-b", "rev-c", "validated")
        except ServiceError as exc:
            outcomes[actor.label or ""] = exc

    workers = [threading.Thread(target=sign, args=(a,)) for a in (ADA, GRACE)]
    for w in workers:
        w.start()
    for w in workers:
        w.join(30)
    won = [k for k, v in outcomes.items() if isinstance(v, dict)]
    lost = [v for v in outcomes.values() if isinstance(v, ServiceError)]
    assert len(won) == 1 and len(lost) == 1
    assert lost[0].code is ReasonCode.NOT_ALLOWED and "already validated" in lost[0].message
    [record] = records(rt, "report_signed")
    assert record["details"]["by"] == won[0]
    assert sorted(p.name for p in (board / REV_C / "signed").iterdir()) == ["1"]


# ------------------------------------------------------------------ the full audit (Ruling 39)
def test_a_stale_sign_is_refused_before_any_record(rt: BenchRuntime, board: Path) -> None:
    """B-I1: the signer read the report of another job. Nothing is audited or written."""
    s = svc(rt)
    decide_all(s)
    err = refused(lambda: s.sign(ADA, "sn-b", "rev-c", "validated", job_id="job_0000000000aa"))
    assert err.message == "The report changed since you loaded it."
    assert err.hint == "Read it again, then sign."
    assert records(rt, "report_signed") == [] and records(rt, "report_sign_failed") == []
    assert not (board / REV_C / "signed").exists()
    with pytest.raises(ServiceError) as bad:
        s.sign(ADA, "sn-b", "rev-c", "validated", job_id=12)
    assert bad.value.code is ReasonCode.INVALID_PARAMS
    out = s.sign(ADA, "sn-b", "rev-c", "validated", job_id=REV_C_JOB)  # the draft it read
    assert out["signature"]["job_id"] == REV_C_JOB
    write_job(board, "20261127-140000", JOB_2, "rev-c", _results("C", i_idle=0.0428))
    err = refused(lambda: s.sign(GRACE, "sn-b", "rev-c", "released", job_id=REV_C_JOB))
    assert err.message == "The report changed since you loaded it."  # draft 2 shows JOB_2
    assert len(records(rt, "report_signed")) == 1


def test_sign_route_passes_the_job_id(rt: BenchRuntime, board: Path) -> None:
    decide_all(svc(rt))
    path = "/admin/boards/sn-b/revisions/rev-c/sign"
    ada = bearer(named_token(rt, "Ada Lovelace"))
    with TestClient(build_http_app(rt, "127.0.0.1", 7341), base_url="http://127.0.0.1:7341") as c:
        stale = c.post(path, json={"role": "validated", "job_id": JOB_2}, headers=ada)
        assert stale.status_code == 409 and stale.json() == {
            "error": "The report changed since you loaded it.",
            "code": "NOT_ALLOWED",
            "hint": "Read it again, then sign.",
        }
        bad = c.post(path, json={"role": "validated", "job_id": ["x"]}, headers=ada)
        assert bad.status_code == 400 and bad.json()["code"] == "INVALID_PARAMS"
        ok = c.post(path, json={"role": "validated", "job_id": REV_C_JOB}, headers=ada)
        assert ok.status_code == 200, ok.text
    assert len(records(rt, "report_signed")) == 1


def test_an_undecided_finding_on_a_frozen_draft_says_its_decisions_are_read_only(
    rt: BenchRuntime, board: Path
) -> None:
    """R38-1: a not-tested decision written before reason_bound no longer applies. The draft
    is validated, so it can't be decided again: the refusal says to validate again."""
    s = svc(rt)
    decide_all(s)
    s.sign(ADA, "sn-b", "rev-c", "validated")
    path = board / REV_C / "decisions.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    for entry in data["decisions"]:
        entry.pop("reason_bound", None)  # as a file written before the field existed
    path.write_text(json.dumps(data), encoding="utf-8")
    err = refused(lambda: s.sign(GRACE, "sn-b", "rev-c", "released"))
    assert "REQ-CLK-01a:not_tested" in err.message
    assert "the decisions of draft 1 are read-only" in err.message
    assert err.hint == "Run a new validation of revision rev-c to start draft 2, decide, then sign."
    assert [r["details"]["role"] for r in records(rt, "report_signed")] == ["validated"]


def test_a_failed_sign_record_carries_no_path(
    rt: BenchRuntime, board: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R38-3: the error of report_sign_failed is the class name and the OS text only."""
    s = svc(rt)
    decide_all(s)

    def broken(src: object, dst: object) -> None:
        raise OSError(28, "No space left on device", str(src))

    monkeypatch.setattr(os, "rename", broken)
    refused(lambda: s.sign(ADA, "sn-b", "rev-c", "validated"))
    [failed] = records(rt, "report_sign_failed")
    assert failed["details"]["error"] == "SignatureError: No space left on device"
    assert str(rt.data_dir) not in json.dumps(failed)

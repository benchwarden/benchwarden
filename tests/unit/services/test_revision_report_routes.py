"""BoardsService.revision_report and .ticket, and their admin routes: the revision report as
HTML, CSV or JSON, and a job's draft ticket as Markdown. Admin only, the admin error shape, safe
download names, and a clear refusal for a revision without a counting job."""

from __future__ import annotations

import csv
import io
import json
import shutil
import sys
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import quote

import pytest
from starlette.testclient import TestClient

from benchwarden.board import signoff
from benchwarden.board.revisions import find_revision
from benchwarden.board.run import EXAMPLE_BOARD
from benchwarden.errors import ReasonCode
from benchwarden.serve import build_http_app
from benchwarden.services.admin import AdminService
from benchwarden.services.bench import BenchRuntime, ServiceError
from benchwarden.services.boards import BoardsService, download_name
from benchwarden.services.tokens import Actor
from tests.integration.conftest import make_project, start
from tests.mcp_server.test_http_app import admin_token, agent_token, bearer
from tests.unit.board.test_revision_report import REV_C_JOB, _results, write_job

WHO = "lab-admin"
ADA = Actor(WHO, "tok_0000000a", "Ada Lovelace")
BASE = "http://127.0.0.1:7341"


@pytest.fixture
def rt(tmp_path: Path) -> Iterator[BenchRuntime]:
    runtime = start(make_project(tmp_path), tmp_path / "data")
    yield runtime
    runtime.shutdown()


@pytest.fixture
def board(rt: BenchRuntime) -> Path:
    target = rt.data_dir / "boards" / "sn-b"
    shutil.copytree(EXAMPLE_BOARD, target, ignore=shutil.ignore_patterns("bench"))
    write_job(target, "20261127-090000", "job_00000000000b", "rev-b", _results("B", i_idle=0.0363))
    write_job(
        target,
        "20261127-100000",
        REV_C_JOB,
        "rev-c",
        _results("C", i_idle=0.0428, i_active=0.0889),
    )
    return target


def svc(rt: BenchRuntime) -> BoardsService:
    return BoardsService(rt, AdminService(rt))


def client(rt: BenchRuntime) -> TestClient:
    return TestClient(build_http_app(rt, "127.0.0.1", 7341), base_url=BASE)


# ------------------------------------------------------------------ service
def test_the_report_carries_the_current_decisions(rt: BenchRuntime, board: Path) -> None:
    s = svc(rt)
    s.decide(ADA, "sn-b", "REQ-PWR-04a:fail", "Known: <b>rev C</b> regulator.")
    content, media, name = s.revision_report(WHO, "sn-b", "rev-c", "json")
    assert media == "application/json" and name is None
    doc = json.loads(content)
    fail = next(f for f in doc["findings"] if f["id"] == "REQ-PWR-04a:fail")
    assert fail["decision"]["by"] == "Ada Lovelace"
    assert doc["checklist"]["open"] == ["REQ-CLK-01a:not_tested"]
    html, media, name = s.revision_report(WHO, "sn-b", "rev-c", "html")
    assert media == "text/html; charset=utf-8" and name is None
    assert b"Known: &lt;b&gt;rev C&lt;/b&gt; regulator." in html


def test_a_revision_without_a_counting_job_says_validate_first(
    rt: BenchRuntime, board: Path
) -> None:
    shutil.rmtree(board / "runs" / "20261127-100000")
    with pytest.raises(ServiceError) as refused:
        svc(rt).revision_report(WHO, "sn-b", "rev-c", "html")
    assert refused.value.code is ReasonCode.NOT_ALLOWED
    assert "rev-c" in refused.value.message
    assert refused.value.hint is not None and "Validate this revision first" in refused.value.hint


def test_unknown_board_revision_or_format(rt: BenchRuntime, board: Path) -> None:
    s = svc(rt)
    for args in (("nope", "rev-c", "html"), ("sn-b", "rev-Z", "html"), ("sn-b", "rev-c", "pdf")):
        with pytest.raises(ServiceError) as refused:
            s.revision_report(WHO, *args)
        assert refused.value.code is ReasonCode.INVALID_PARAMS, args


def test_signatures_reach_the_report(rt: BenchRuntime, board: Path) -> None:
    folder = board / "revisions" / "rev-c" / "signed" / "1"
    folder.mkdir(parents=True)
    (folder / signoff.SIGNATURE_FILE).write_text(
        json.dumps(
            {
                "job_id": REV_C_JOB,
                "signatures": [
                    {
                        "role": "validated",
                        "by": "Ada Lovelace",
                        "token_id": "tok_0000000a",
                        "at": "2026-12-01T10:00:00+00:00",
                        "sha256": "1" * 64,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    html, _, _ = svc(rt).revision_report(WHO, "sn-b", "rev-c", "html")
    assert b"Validated by Ada Lovelace on 2026-12-01" in html
    (folder / signoff.SIGNATURE_FILE).write_text("{", encoding="utf-8")
    with pytest.raises(ServiceError) as refused:
        svc(rt).revision_report(WHO, "sn-b", "rev-c", "html")
    assert refused.value.code is ReasonCode.NOT_ALLOWED
    assert "signature.json" in refused.value.message


def test_ticket_of_a_job(rt: BenchRuntime, board: Path) -> None:
    content, media, name = svc(rt).ticket(WHO, "sn-b", REV_C_JOB, "REQ-PWR-04")
    assert media == "text/markdown; charset=utf-8"
    assert name == f"sn-b-{REV_C_JOB}-REQ-PWR-04-ticket.md"
    text = content.decode("utf-8")
    assert "At nominal input, in idle mode, the input current is at most 40 mA." in text


def test_ticket_refusals(rt: BenchRuntime, board: Path) -> None:
    s = svc(rt)
    for job, req in (
        (REV_C_JOB, "REQ-NOPE"),
        ("job_000000000999", "REQ-PWR-04"),
        ("not-a-job", "REQ-PWR-04"),
    ):
        with pytest.raises(ServiceError) as refused:
            s.ticket(WHO, "sn-b", job, req)
        assert refused.value.code is ReasonCode.INVALID_PARAMS, (job, req)
    (board / "runs" / "20261127-100000" / "results.json").unlink()
    with pytest.raises(ServiceError, match="no results"):
        s.ticket(WHO, "sn-b", REV_C_JOB, "REQ-PWR-04")


@pytest.mark.parametrize(
    ("parts", "expected"),
    [
        (("sn-b", "rev-c", "results"), "sn-b-rev-c-results"),
        (("sn-b", 'rev "x"/\\é\r\nZ', "report"), "sn-b-rev-x-Z-report"),
        (("..", "...", "ticket"), "x-x-ticket"),
        (("a" * 200, "b"), "a" * 64 + "-b"),
    ],
)
def test_download_names_are_safe(parts: tuple[str, ...], expected: str) -> None:
    name = download_name(*parts, ext="csv")
    assert name == f"{expected}.csv"
    assert name.isascii()
    assert not set(name) & set("\"'/\\\r\n ;")


# ------------------------------------------------------------------ routes
def test_report_routes(rt: BenchRuntime, board: Path) -> None:
    path = "/admin/boards/sn-b/revisions/rev-c/report"
    with client(rt) as c:
        assert c.get(path).status_code == 401
        assert c.get(path, headers=bearer(agent_token(rt))).status_code == 403
        admin = bearer(admin_token(rt))

        html = c.get(path, headers=admin)  # html is the default
        assert html.status_code == 200
        assert html.headers["content-type"] == "text/html; charset=utf-8"
        assert "default-src 'none'" in html.headers["content-security-policy"]
        assert html.headers["cache-control"] == "no-store"
        assert "content-disposition" not in html.headers
        assert "REQ-PWR-04" in html.text
        assert "Draft" in html.text.split('id="h-signoff"', 1)[1].split("</section>", 1)[0]

        got = c.get(path + "?format=csv", headers=admin)
        assert got.status_code == 200
        assert got.headers["content-type"] == "text/csv; charset=utf-8"
        assert got.headers["content-disposition"] == (
            'attachment; filename="sn-b-rev-c-results.csv"'
        )
        assert got.headers["x-content-type-options"] == "nosniff"
        assert got.content.startswith(b"\xef\xbb\xbf")  # a BOM: spreadsheets read UTF-8
        rows = list(csv.reader(io.StringIO(got.content.decode("utf-8-sig"))))
        assert rows[0][0] == "requirement_id" and len(rows) > 12

        doc = c.get(path + "?format=json", headers=admin)
        assert doc.status_code == 200
        assert doc.headers["content-type"] == "application/json"
        assert doc.json()["job_id"] == REV_C_JOB

        bad = c.get(path + "?format=pdf", headers=admin)
        assert bad.status_code == 400 and bad.json()["code"] == "INVALID_PARAMS"
        unknown = c.get("/admin/boards/sn-b/revisions/rev-Z/report", headers=admin)
        assert unknown.status_code == 400 and unknown.json()["code"] == "INVALID_PARAMS"

        shutil.rmtree(board / "runs" / "20261127-100000")
        none = c.get(path, headers=admin)
        assert none.status_code == 409
        assert none.json()["code"] == "NOT_ALLOWED"
        assert "Validate this revision first" in none.json()["hint"]


def test_ticket_route(rt: BenchRuntime, board: Path) -> None:
    path = f"/admin/boards/sn-b/jobs/{REV_C_JOB}/tickets/REQ-PWR-04"
    with client(rt) as c:
        assert c.get(path).status_code == 401
        assert c.get(path, headers=bearer(agent_token(rt))).status_code == 403
        admin = bearer(admin_token(rt))
        got = c.get(path, headers=admin)
        assert got.status_code == 200
        assert got.headers["content-type"] == "text/markdown; charset=utf-8"
        assert got.headers["content-disposition"] == (
            f'attachment; filename="sn-b-{REV_C_JOB}-REQ-PWR-04-ticket.md"'
        )
        assert "REQ-PWR-04" in got.text
        unknown = c.get(f"/admin/boards/sn-b/jobs/{REV_C_JOB}/tickets/REQ-NOPE", headers=admin)
        assert unknown.status_code == 400 and unknown.json()["code"] == "INVALID_PARAMS"


def test_an_odd_revision_label_gives_a_safe_download_name(rt: BenchRuntime, board: Path) -> None:
    # A revision label is a directory name, and Windows forbids '"' in one.
    label = "rev 'q'é" if sys.platform == "win32" else 'rev "q"é'
    shutil.copytree(board / "revisions" / "rev-c", board / "revisions" / label)
    rows = _results("C", i_idle=0.0428)
    write_job(board, "20261127-110000", "job_0000000000d1", label, rows, doc_revision="C")
    assert find_revision(board, label).label == label
    with client(rt) as c:
        got = c.get(
            f"/admin/boards/sn-b/revisions/{quote(label)}/report?format=csv",
            headers=bearer(admin_token(rt)),
        )
        assert got.status_code == 200, got.content.decode("utf-8-sig")
        assert got.headers["content-disposition"] == 'attachment; filename="sn-b-rev-q-results.csv"'

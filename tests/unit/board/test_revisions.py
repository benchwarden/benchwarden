"""Board revisions (one test basis per revision): the implicit revision of a legacy board, the
natural order of `revisions/*`, the datasheets fallback and the reuse of a stored test basis.

The service tests run the console's validation job with the canned model and a stub bench: the
pipeline's steps after READ need a real server and are covered by tests/e2e/test_board_console.py.
"""

from __future__ import annotations

import io
import json
import shutil
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import anyio
import pytest

from benchwarden.board.bench import BenchClient, BenchInfo
from benchwarden.board.console import Console
from benchwarden.board.documents import Document, DocumentError
from benchwarden.board.fake import FakeModel, snb_test_basis
from benchwarden.board.llm import ClaudeModel
from benchwarden.board.models import TestBasis
from benchwarden.board.pipeline import EXIT_STOPPED, Options, Pipeline, Stop
from benchwarden.board.revisions import (
    Revision,
    RevisionError,
    docs_digest,
    find_revision,
    job_revision,
    list_revisions,
    load_basis,
    read_simulator,
    store_basis,
)
from benchwarden.board.run import EXAMPLE_BOARD
from benchwarden.errors import ReasonCode
from benchwarden.services.admin import AdminService
from benchwarden.services.bench import BenchRuntime, ServiceError
from benchwarden.services.boards import BoardsService
from tests.integration.conftest import make_project, start
from tests.unit.board.conftest import snb_describe

WHO = "lab-admin"


def _docs(target: Path, *, datasheets: bool = True) -> None:
    """The SN-B documents (the canned model only knows SN-B) under `target`."""
    shutil.copytree(EXAMPLE_BOARD / "revisions" / "rev-b" / "docs", target / "docs")
    if datasheets:
        shutil.copytree(EXAMPLE_BOARD / "datasheets", target / "datasheets")


class StubBench:
    """The one bench call of step 1."""

    async def expect(self, tool: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        assert tool == "bench_describe"
        return snb_describe()


class NoNetwork:
    """A Claude client that refuses every request: these tests never reach the API."""

    @property
    def beta(self) -> Any:
        raise AssertionError("no API call in this test")


def _claude() -> ClaudeModel:
    return ClaudeModel(docs=[], client=NoNetwork(), model="claude-test-model")


def _pipeline(board: Path, model: Any, tmp_path: Path) -> tuple[Pipeline, io.StringIO]:
    """A pipeline that keeps the test basis per revision, as the console's jobs do."""
    out = io.StringIO()
    opts = Options(
        board,
        tmp_path / "b.yaml",
        tmp_path / "p.yaml",
        tmp_path / "out",
        tmp_path,
        cache_basis=True,
    )
    return Pipeline(opts, model, Console(out, color=False)), out


def _read(p: Pipeline) -> None:
    """Steps 0 and 1: load the documents, read the bench (a stub) and get the test basis."""
    p._load()
    anyio.run(p._read, cast(BenchClient, StubBench()))


@pytest.fixture
def extract_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    real = FakeModel.extract

    def counting(self: FakeModel, docs: list[Document], bench: BenchInfo) -> TestBasis:
        calls.append(docs[0].name)
        return real(self, docs, bench)

    monkeypatch.setattr(FakeModel, "extract", counting)
    return calls


@pytest.fixture
def svc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[BoardsService]:
    """The console's board service; the job stops after READ (no MCP server in a unit test)."""
    runtime: BenchRuntime = start(make_project(tmp_path), tmp_path / "data")
    run = runtime.data_dir / "run"
    run.mkdir(parents=True, exist_ok=True)
    (run / "server.json").write_text(json.dumps({"mcp_url": "http://127.0.0.1:9/mcp"}))

    async def read_only(self: Pipeline) -> int:
        await self._read(cast(BenchClient, StubBench()))
        return 0

    monkeypatch.setattr(Pipeline, "_steps", read_only)
    yield BoardsService(runtime, AdminService(runtime))
    runtime.shutdown()


def _board(svc: BoardsService, name: str) -> Path:
    path = svc.boards_dir / name
    path.mkdir(parents=True)
    return path


def _finish(svc: BoardsService, board_id: str, revision: str | None = None) -> dict[str, Any]:
    job = svc.validate(WHO, board_id, fake=True, revision=revision)
    deadline = time.monotonic() + 30
    while job["status"] == "running" and time.monotonic() < deadline:
        time.sleep(0.05)
        job = svc.job(WHO, board_id, job["id"])
    assert job["status"] == "finished", job.get("error")
    assert job["exit_code"] == 0, "\n".join(job["log"])
    return job


# ------------------------------------------------------------------ revisions
def test_implicit_revision_for_legacy_board(svc: BoardsService) -> None:
    board = _board(svc, "legacy")
    _docs(board)
    stored = {
        "id": "job_0123456789ab",
        "board_id": "legacy",
        "status": "finished",
        "exit_code": 1,
        "started_at": "2026-01-01T00:00:00+00:00",
    }
    (board / "runs" / "20260101-000000").mkdir(parents=True)
    (board / "runs" / "20260101-000000" / "job.json").write_text(json.dumps(stored))

    assert list_revisions(board) == [
        Revision("legacy", board / "docs", board / "datasheets", implicit=True)
    ]
    assert find_revision(board, None) == find_revision(board, "legacy")
    assert job_revision(stored, board) == "legacy"
    assert job_revision({**stored, "revision": "rev-B"}, board) == "rev-B"

    info = svc.get(WHO, "legacy")
    assert info["revisions"] == [{"label": "legacy", "implicit": True}]
    assert info["jobs"][0]["revision"] == "legacy"
    assert svc.job(WHO, "legacy", "job_0123456789ab")["revision"] == "legacy"

    job = _finish(svc, "legacy")
    assert job["revision"] == "legacy"
    assert (board / "test-basis.json").is_file()
    records = [json.loads(p.read_text()) for p in (board / "runs").glob("*/job.json")]
    assert {r["id"]: r.get("revision") for r in records}[job["id"]] == "legacy"


def test_natural_sort(tmp_path: Path) -> None:
    for label in ("rev-10", "rev-2", "rev-1", ".hidden"):
        (tmp_path / "revisions" / label / "docs").mkdir(parents=True)
    (tmp_path / "revisions" / "notes.txt").write_text("not a revision")
    labels = [r.label for r in list_revisions(tmp_path)]
    assert labels == ["rev-1", "rev-2", "rev-10"]
    latest = find_revision(tmp_path, None)
    assert latest.label == "rev-10" and not latest.implicit
    assert latest.docs_dir == tmp_path / "revisions" / "rev-10" / "docs"
    with pytest.raises(RevisionError, match="no revision 'rev-3'"):
        find_revision(tmp_path, "rev-3")
    for bad in ("", "../rev-1", "rev-1/docs", "..", "rev\\1"):
        with pytest.raises(RevisionError):
            find_revision(tmp_path, bad)

    # a digit-like name that is not a decimal number ("²".isdigit() is True) sorts as text
    odd = tmp_path / "odd"
    for label in ("rev-\u0663", "\u00b2", "rev-2", "rev-\u00b2"):  # Arabic-Indic three
        (odd / "revisions" / label / "docs").mkdir(parents=True)
    assert [r.label for r in list_revisions(odd)] == ["rev-2", "rev-\u0663", "rev-\u00b2", "\u00b2"]


def test_implicit_label_with_dots(tmp_path: Path) -> None:
    """An exact listed label is accepted even with ".." inside; traversal is still refused."""
    board = tmp_path / "board..v2"
    (board / "docs").mkdir(parents=True)
    rev = find_revision(board, "board..v2")
    assert rev.implicit and rev.docs_dir == board / "docs"
    for bad in ("..", "../board..v2", "board..v2/..", "."):
        with pytest.raises(RevisionError):
            find_revision(board, bad)


def test_datasheets_fallback(tmp_path: Path) -> None:
    (tmp_path / "datasheets").mkdir()
    (tmp_path / "revisions" / "A" / "docs").mkdir(parents=True)
    (tmp_path / "revisions" / "B" / "docs").mkdir(parents=True)
    (tmp_path / "revisions" / "B" / "datasheets").mkdir()
    a, b = list_revisions(tmp_path)
    assert a.datasheets_dir == tmp_path / "datasheets"
    assert b.datasheets_dir == tmp_path / "revisions" / "B" / "datasheets"


def test_docs_digest_and_stored_basis(tmp_path: Path) -> None:
    _docs(tmp_path)
    rev = find_revision(tmp_path, None)
    digest = docs_digest(rev)
    assert len(digest) == 64 and digest == docs_digest(rev)
    assert load_basis(rev) is None
    basis = FakeModel().extract([Document("docs/x.md", "docs", "SN-B")], cast(BenchInfo, None))
    store_basis(rev, basis, source="fake")
    stored = json.loads((tmp_path / "test-basis.json").read_text())
    assert stored["docs_sha256"] == digest and stored["basis"]["board"] == basis.board
    assert stored["source"] == "fake"
    assert load_basis(rev, source="fake") == basis == load_basis(rev)
    assert load_basis(rev, source="claude-test-model") is None  # only with its own source
    assert load_basis(rev, source="fake", digest="0" * 64) is None
    (tmp_path / "datasheets" / "new.md").write_text("one more datasheet")
    assert docs_digest(rev) != digest and load_basis(rev) is None
    (tmp_path / "test-basis.json").write_text("{not json")
    assert load_basis(rev) is None


def test_pipeline_reads_the_latest_revision(tmp_path: Path) -> None:
    """Without a chosen revision (the CLI) the pipeline reads the latest revision's documents."""
    board = tmp_path / "board"
    _docs(board / "revisions" / "rev-1")
    _docs(board / "revisions" / "rev-2", datasheets=False)
    (board / "revisions" / "rev-2" / "docs" / "change.md").write_text("rev-2 change note")
    (board / "datasheets").mkdir()
    (board / "datasheets" / "shared.md").write_text("shared datasheet")

    def pipeline(board_dir: Path) -> Pipeline:
        opts = Options(board_dir, tmp_path / "b.yaml", tmp_path / "p.yaml", tmp_path, tmp_path)
        return Pipeline(opts, FakeModel(), Console(io.StringIO(), color=False))

    p = pipeline(board)
    p._load()
    assert p.rev is not None and p.rev.label == "rev-2"
    names = [d.name for d in p.s.docs]
    assert "docs/change.md" in names and "datasheets/shared.md" in names
    with pytest.raises(DocumentError, match="does not exist"):
        pipeline(tmp_path / "missing")._load()


def test_store_basis_removes_its_tmp_file_on_a_failed_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "docs").mkdir()
    rev = find_revision(tmp_path, None)

    def full_disk(self: Path, target: Path) -> Path:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(Path, "replace", full_disk)
    with pytest.raises(OSError, match="No space left"):
        store_basis(rev, snb_test_basis(), source="fake")
    assert sorted(p.name for p in tmp_path.iterdir()) == ["docs"]


# ------------------------------------------------------------------ the test basis per revision
def test_basis_is_reused_only_by_its_source(tmp_path: Path, extract_calls: list[str]) -> None:
    """Ruling 9: a canned basis never feeds a real-model run, nor a real one a fake run."""
    board = tmp_path / "board"
    _docs(board)
    p, _ = _pipeline(board, FakeModel(), tmp_path)
    _read(p)
    assert len(extract_calls) == 1
    assert json.loads((board / "test-basis.json").read_text())["source"] == "fake"

    real, out = _pipeline(board, _claude(), tmp_path)
    with pytest.raises(AssertionError, match="no API call"):  # it asks the model again
        _read(real)
    assert "reusing" not in out.getvalue()

    rev = find_revision(board, None)
    store_basis(rev, snb_test_basis(), source="claude-test-model")
    fake, out = _pipeline(board, FakeModel(), tmp_path)
    _read(fake)
    assert len(extract_calls) == 2 and "reusing" not in out.getvalue()

    again, out = _pipeline(board, FakeModel(), tmp_path)
    _read(again)
    assert len(extract_calls) == 2 and "reusing the test basis of revision board" in out.getvalue()


def _repeating(basis: TestBasis) -> TestBasis:
    """`basis` with its second requirement's first criterion renamed to the first one's id."""
    data = basis.model_dump(mode="json")
    data["requirements"][1]["criteria"][0]["id"] = data["requirements"][0]["criteria"][0]["id"]
    return TestBasis.model_validate(data)


def test_an_extracted_basis_with_a_repeated_criterion_id_stops_the_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ruling 37: refused before a job plans or runs anything, and not kept."""
    board = tmp_path / "board"
    _docs(board)
    real = FakeModel.extract
    monkeypatch.setattr(
        FakeModel, "extract", lambda self, docs, bench: _repeating(real(self, docs, bench))
    )
    p, _ = _pipeline(board, FakeModel(), tmp_path)
    with pytest.raises(Stop) as exc:
        _read(p)
    assert exc.value.code == EXIT_STOPPED
    assert "more than once" in str(exc.value) and "REQ-" in str(exc.value)
    assert not (board / "test-basis.json").exists() and p.s.basis is None


def test_a_stored_basis_with_a_repeated_criterion_id_is_not_reused(tmp_path: Path) -> None:
    _docs(tmp_path)
    rev = find_revision(tmp_path, None)
    store_basis(rev, _repeating(snb_test_basis()), source="fake")
    assert load_basis(rev, source="fake") is None
    store_basis(rev, snb_test_basis(), source="fake")
    assert load_basis(rev, source="fake") == snb_test_basis()


def test_claude_reuse_gives_the_model_the_documents(tmp_path: Path) -> None:
    """On reuse no extract call sets `docs`; the plan and hypotheses prompts still need them."""
    board = tmp_path / "board"
    _docs(board)
    store_basis(find_revision(board, None), snb_test_basis(), source="claude-test-model")
    model = _claude()
    p, out = _pipeline(board, model, tmp_path)
    _read(p)
    assert "reusing the test basis of revision board" in out.getvalue()
    assert model.docs and model.docs == p.s.docs


def test_digest_is_taken_before_the_documents_are_read(
    tmp_path: Path, extract_calls: list[str]
) -> None:
    """Ruling 10: an edit after the hash is stored with the old digest, so the next run
    extracts again instead of reusing a basis that does not match the files."""
    board = tmp_path / "board"
    _docs(board)
    rev = find_revision(board, None)
    before = docs_digest(rev)
    p, _ = _pipeline(board, FakeModel(), tmp_path)
    p._load()
    (board / "docs" / "late-edit.md").write_text("edited while the model was reading")
    anyio.run(p._read, cast(BenchClient, StubBench()))
    assert json.loads((board / "test-basis.json").read_text())["docs_sha256"] == before

    again, out = _pipeline(board, FakeModel(), tmp_path)
    _read(again)
    assert len(extract_calls) == 2 and "reusing" not in out.getvalue()


def test_basis_reused_when_docs_unchanged(svc: BoardsService, extract_calls: list[str]) -> None:
    board = _board(svc, "snb")
    (board / "datasheets").mkdir()
    shutil.copytree(EXAMPLE_BOARD / "datasheets", board / "datasheets", dirs_exist_ok=True)
    _docs(board / "revisions" / "rev-A", datasheets=False)
    _docs(board / "revisions" / "rev-B", datasheets=False)
    info = svc.get(WHO, "snb")
    assert info["revisions"] == [
        {"label": "rev-A", "implicit": False},
        {"label": "rev-B", "implicit": False},
    ]

    first = _finish(svc, "snb", "rev-A")
    assert first["revision"] == "rev-A" and len(extract_calls) == 1
    rev = find_revision(board, "rev-A")
    stored = json.loads((board / "revisions" / "rev-A" / "test-basis.json").read_text())
    assert stored["docs_sha256"] == docs_digest(rev)
    assert not (board / "test-basis.json").exists()

    second = _finish(svc, "snb", "rev-A")
    assert len(extract_calls) == 1  # the second job did not call extract
    log = "\n".join(svc.job(WHO, "snb", second["id"])["log"])
    assert "reusing the test basis of revision rev-A" in log
    assert "test basis: 12 requirements" in log

    latest = _finish(svc, "snb")  # no revision: the latest, with its own basis
    assert latest["revision"] == "rev-B" and len(extract_calls) == 2


def test_basis_reextracted_when_docs_change(svc: BoardsService, extract_calls: list[str]) -> None:
    board = _board(svc, "snb")
    _docs(board)
    _finish(svc, "snb")
    rev = find_revision(board, None)
    before = docs_digest(rev)
    with (board / "docs" / "requirements.md").open("a", encoding="utf-8") as f:
        f.write("\nA late change to the requirements.\n")
    job = _finish(svc, "snb")
    assert len(extract_calls) == 2
    assert "reusing" not in "\n".join(svc.job(WHO, "snb", job["id"])["log"])
    stored = json.loads((board / "test-basis.json").read_text())
    assert stored["docs_sha256"] == docs_digest(rev) != before


def test_unknown_revision_is_refused(svc: BoardsService) -> None:
    board = _board(svc, "snb")
    _docs(board / "revisions" / "rev-A")
    for bad in ("rev-Z", "../snb", ""):
        with pytest.raises(ServiceError) as exc:
            svc.validate(WHO, "snb", fake=True, revision=bad)
        assert exc.value.code is ReasonCode.INVALID_PARAMS


def test_register_accepts_a_board_with_revisions_only(svc: BoardsService, tmp_path: Path) -> None:
    source = tmp_path / "elsewhere" / "my-board"
    _docs(source / "revisions" / "r1")
    info = svc.register(WHO, str(source))
    assert info["revisions"] == [{"label": "r1", "implicit": False}]


# ------------------------------------------------------------------ simulator variant
def _simulator(rev_dir: Path, data: object) -> None:
    rev_dir.mkdir(parents=True, exist_ok=True)
    text = data if isinstance(data, str) else json.dumps(data)
    (rev_dir / "simulator.json").write_text(text, encoding="utf-8")


def test_read_simulator(tmp_path: Path) -> None:
    board = tmp_path / "b"
    _docs(board / "revisions" / "r1")
    rev = find_revision(board, "r1")
    assert read_simulator(rev) is None  # no file: no change
    _simulator(board / "revisions" / "r1", {"sensor_node_variant": "rev-c"})
    assert read_simulator(rev) == "rev-c"
    for bad in (
        {"sensor_node_variant": "rev-z"},
        {"sensor_node_variant": "rev-c", "extra": 1},
        {},
        ["rev-c"],
        "not json",
    ):
        _simulator(board / "revisions" / "r1", bad)
        with pytest.raises(RevisionError, match=r"simulator\.json"):
            read_simulator(rev)


@pytest.fixture
def variants(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, str | None]]:
    """Record select_sim_variant calls; the unit test bench has no simulated SN-B board."""
    calls: list[tuple[str, str, str | None]] = []

    def record(self: BenchRuntime, who: str, variant: str, *, busy: str | None = None) -> bool:
        calls.append((who, variant, busy))
        return variant == "rev-c"

    monkeypatch.setattr(BenchRuntime, "select_sim_variant", record)
    return calls


def test_validate_applies_the_revision_simulator_variant(
    svc: BoardsService, variants: list[tuple[str, str, str | None]]
) -> None:
    board = _board(svc, "snb")
    _docs(board / "revisions" / "rev-a")
    _docs(board / "revisions" / "rev-c")
    _simulator(board / "revisions" / "rev-c", {"sensor_node_variant": "rev-c"})
    job = _finish(svc, "snb", "rev-a")
    assert variants == []  # no simulator.json: the bench is left as it is
    job = _finish(svc, "snb", "rev-c")
    assert variants == [(WHO, "rev-c", None)]
    log = svc.job(WHO, "snb", job["id"])["log"]
    assert "simulated board set to variant rev-c" in log


def test_validate_refuses_a_bad_simulator_file(
    svc: BoardsService, variants: list[tuple[str, str, str | None]]
) -> None:
    board = _board(svc, "snb")
    _docs(board / "revisions" / "rev-c")
    _simulator(board / "revisions" / "rev-c", {"sensor_node_variant": "rev-q"})
    with pytest.raises(ServiceError) as exc:
        svc.validate(WHO, "snb", fake=True, revision="rev-c")
    assert exc.value.code is ReasonCode.INVALID_PARAMS
    assert variants == []


def test_switch_names_another_running_board_job(
    svc: BoardsService, variants: list[tuple[str, str, str | None]], tmp_path: Path
) -> None:
    from benchwarden.services.boards import Job

    busy = Job("job_0123456789ab", "other", tmp_path, "FAKE MODEL", True, "t", "r1")
    svc._jobs[busy.id] = busy  # running on another board
    board = _board(svc, "snb")
    _docs(board / "revisions" / "rev-c")
    _simulator(board / "revisions" / "rev-c", {"sensor_node_variant": "rev-c"})
    _finish(svc, "snb", "rev-c")
    [(_, _, reason)] = variants
    assert reason is not None and "job_0123456789ab" in reason and "other" in reason


def test_board_info_reads_the_latest_revision(svc: BoardsService) -> None:
    """Ruling 11: the example's documents live under revisions/; name and documents come from
    the latest revision (rev-c), the datasheets from the board's shared folder."""
    info = svc.import_example(WHO)
    assert info["name"] == "SN-B Sensor Node, revision C: validation requirements"
    assert [(d["name"], d["kind"]) for d in info["documents"]] == [
        ("revisions/rev-c/docs/requirements.md", "docs"),
        ("revisions/rev-c/docs/schematic-netlist.md", "docs"),
        ("datasheets/datasheets-extract.md", "datasheets"),
    ]
    assert info["revisions"] == [
        {"label": "rev-b", "implicit": False},
        {"label": "rev-c", "implicit": False},
    ]
    assert not (svc.boards_dir / "sn-b" / "bench").exists()

"""Boards in the console: the board validator driven from the admin API (ADR-0031).

A board is a directory with `docs/` and `datasheets/` (or one such pair per revision under
`revisions/<label>/`, board/revisions.py) under `<data_dir>/boards/<id>/`: the
packaged SN-B example can be imported, and any directory on this machine can be registered by
path (a symbolic link, so the engineer's files stay where they are). A validation is a job: the
six-step pipeline (`board/pipeline.py`) runs on a worker thread against THIS server, over its
own MCP URL, as an agent principal with a token minted for the job. The plan approval is
therefore a real approval in the Approvals view, made by a human admin; nothing here approves.

Progress is read by polling (`job`): the console log as plain text, the current step and a
snapshot of the pipeline's state (documents, test basis, guards, plan, wiring, run, results).
The report files are served as they are written by the pipeline. One job per board at a time.

The revision report (board/report.py) is rendered on request from the revision's latest counting
job, its findings with their decisions and its signatures, as HTML, CSV or JSON; a job's draft
ticket for one requirement comes as Markdown. Download names are built from checked ids only.

A finding can be decided ("accept_known", with a reason): `decide` checks the reason and that the
finding exists now, writes the audit record (synced), then appends the decision to the
revision's decisions.json (board/signoff.py). They are never written into the installed package,
and a signed draft refuses them (Ruling 28).

A revision's report is signed off by two people (`sign`, spec §7): *validated*, then *released*
by another person. The rules are checked first (board/signoff.py `check_sign`), then the audit
record is written (synced), then the signed copy. *Validated* freezes the report, rendered now
with the signing time, and the decisions in `signed/<n>/`. Decisions, sign-offs and a re-import
of the example take one lock per board, so they happen one at a time.
"""

from __future__ import annotations

import contextlib
import io
import json
import logging
import os
import re
import shutil
import threading
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO, cast

import benchwarden
from benchwarden.board import server as board_server
from benchwarden.board import signoff
from benchwarden.board.console import Console
from benchwarden.board.findings import (
    Finding,
    JobResults,
    derive,
    revision_grid,
    verdict_counts,
)
from benchwarden.board.jobs import counting_jobs, finished_jobs, latest_counting, load_results
from benchwarden.board.llm import ClaudeModel, Model, ModelError, NoApiKey
from benchwarden.board.models import TestBasis, repeated_ids
from benchwarden.board.pipeline import Options, Pipeline
from benchwarden.board.report import (
    CONTEXT_FILE,
    ReportData,
    ReportError,
    job_report_data,
    render_revision_html,
    results_csv,
    revision_report_data,
    revision_report_json,
    ticket_markdown,
)
from benchwarden.board.revisions import (
    REVISIONS,
    Revision,
    RevisionError,
    find_revision,
    job_revision,
    list_revisions,
    load_basis,
    read_simulator,
    revision_dir,
)
from benchwarden.board.run import EXAMPLE_BOARD
from benchwarden.core.audit import AuditKind
from benchwarden.errors import ReasonCode
from benchwarden.services.admin import AdminService
from benchwarden.services.bench import BenchRuntime, ServiceError
from benchwarden.services.tokens import Actor

log = logging.getLogger(__name__)

BOARD_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
JOB_ID = re.compile(r"^job_[0-9a-f]{12}$")
STEP_NAMES = ("READ", "PLAN", "SET UP", "RUN", "ANALYSE", "REPORT")
MAX_LOG_LINES = 5000
REPORT_FORMATS = ("html", "csv", "json")
STALE = "The report changed since you loaded it."  # a sign or decide on a stale view (B-I1)
EXPECTED_KEYS = ("job_id", "verdict", "measured")  # what a decision's `expected` holds
REPAIR_HINT = (
    "Repair the file from the audit log's report_signed records: by is the label, by_id the "
    "token id, sha256 and decisions_sha256 the hashes, and at comes from the record's ts. "
    "Skip a report_signed record that a report_sign_failed record follows: that copy was not "
    "kept. Or move the signed copy away."
)
_UNSAFE_NAME = re.compile(r"[^A-Za-z0-9_.-]+")
_COPY = re.compile(r"^[0-9]+$")  # a numbered signed copy, signed/<n>/
PACKAGE_DIR = Path(benchwarden.__file__).resolve().parent


class JobLog(io.TextIOBase):
    """The console's stream: keeps the lines, thread-safe, bounded."""

    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []
        self._buf = ""
        self._lock = threading.Lock()

    def write(self, s: str) -> int:
        with self._lock:
            self._buf += s
            while "\n" in self._buf:
                line, _, self._buf = self._buf.partition("\n")
                if len(self.lines) < MAX_LOG_LINES:
                    self.lines.append(line)
        return len(s)

    def flush(self) -> None:
        return None

    def since(self, index: int) -> tuple[list[str], int]:
        with self._lock:
            return self.lines[index:], len(self.lines)


class JobConsole(Console):
    """The pipeline's console writing to the job log, with the current step recorded."""

    def __init__(self, job: Job) -> None:
        super().__init__(stream=cast(TextIO, job.log), color=False)
        self._job = job

    @contextmanager
    def step(self, n: int, name: str, what: str) -> Iterator[None]:
        self._job.step = n
        self._job.step_name = name
        with Console.step(self, n, name, what):
            yield


@dataclass
class InProcessBench:
    """`board.server.BenchServer` for the bench this server runs: no subprocess, and no
    auto-approval."""

    mcp_url: str
    data_dir: Path
    agent: str
    agent_token: str

    def approve_command(self, approval_id: str) -> str:
        return f"the console's Approvals view, or: benchwarden approvals approve {approval_id}"

    def admin_approve(self, approval_id: str, note: str) -> None:
        raise ServiceError(
            ReasonCode.NOT_ALLOWED, "Plans are approved by a human admin in the console."
        )

    def stop(self) -> None:
        return None


@dataclass
class Job:
    id: str
    board_id: str
    out_dir: Path
    model_label: str
    fake: bool
    started_at: str
    revision: str
    status: str = "running"  # running | finished | failed
    exit_code: int | None = None
    error: str | None = None
    step: int = 0
    step_name: str = ""
    finished_at: str | None = None
    verdicts: dict[str, int] | None = None  # counts once the results are written
    log: JobLog = field(default_factory=JobLog)
    pipeline: Pipeline | None = None
    thread: threading.Thread | None = None
    # the record id of the agent token minted for the job; revoked when the job ends
    agent_token_id: str | None = None

    def summary(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "board_id": self.board_id,
            "revision": self.revision,
            "status": self.status,
            "exit_code": self.exit_code,
            "error": self.error,
            "step": self.step,
            "step_name": self.step_name,
            "steps": list(STEP_NAMES),
            "model": self.model_label,
            "fake": self.fake,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "out_dir": str(self.out_dir),
            "verdicts": self.verdicts,
        }


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _basis_view(basis: TestBasis) -> dict[str, Any]:
    """A test basis as the job's `state.basis` shows it (live and stored jobs alike)."""
    from benchwarden.board import analyse as an

    return {
        "board": basis.board,
        "revision": basis.revision,
        "requirements": [
            {
                "id": r.id,
                "title": r.title,
                "testable": r.testable,
                "reason": r.untestable_reason,
                "criteria": [an.criterion_limits(c) for c in r.criteria],
            }
            for r in basis.requirements
        ],
        "absolute_maximums": [
            {
                "part": a.part,
                "ref": a.ref,
                "parameter": a.parameter,
                "max": a.max,
                "unit": a.unit,
                "exposed_to_supply": a.exposed_to_supply,
            }
            for a in basis.absolute_maximums
        ],
    }


def _stored_state(out_dir: Path) -> dict[str, Any]:
    """What a stored job's folder still tells of its state: the documents it read (from
    report-data.json) and its test basis (test-basis.json), each only when its file reads.
    A document's `kind` comes from the file, else from its path; `chars` is None in a file
    written before the pipeline kept it. A job folder without either file gives {}."""
    out: dict[str, Any] = {}
    try:
        raw = json.loads((out_dir / CONTEXT_FILE).read_text(encoding="utf-8"))
        docs = raw.get("documents") if isinstance(raw, dict) else None
        if isinstance(docs, list):
            out["documents"] = [
                {
                    "name": d["name"],
                    "kind": d.get("kind") if isinstance(d.get("kind"), str) else _kind(d["name"]),
                    "chars": d.get("chars") if type(d.get("chars")) is int else None,
                }
                for d in docs
                if isinstance(d, dict) and isinstance(d.get("name"), str)
            ]
    except (OSError, ValueError):
        pass
    try:
        text = (out_dir / "test-basis.json").read_text(encoding="utf-8")
        out["basis"] = _basis_view(TestBasis.model_validate_json(text))
    except (OSError, ValueError):  # pydantic's ValidationError is a ValueError
        pass
    return out


def _kind(name: str) -> str:
    """A document's kind from its path relative to the board folder."""
    return "datasheets" if "datasheets" in name.split("/")[:-1] else "docs"


def _state_snapshot(job: Job) -> dict[str, Any]:
    """What the pipeline knows so far, as JSON. Read while the worker runs: every field is
    read once and anything half-built is simply left out until the next poll."""
    p = job.pipeline
    if p is None:
        return {}
    s = p.s
    out: dict[str, Any] = {
        "documents": [{"name": d.name, "kind": d.kind, "chars": len(d.text)} for d in s.docs]
    }
    if s.bench is not None:
        out["bench"] = {
            "name": s.bench.name,
            "devices": [{"id": d.id, "type": d.type} for d in s.bench.devices.values()],
        }
    if s.basis is not None:
        out["basis"] = _basis_view(s.basis)
    if s.guard:
        out["guard"] = {k: v for k, v in s.guard.items()}
    if s.spec is not None:
        out["plan"] = {
            "name": s.spec.name,
            "description": s.spec.description,
            "hash": s.plan_hash,
            "cases": [
                {
                    "id": c.id,
                    "requirement_id": c.requirement_id,
                    "description": c.description,
                    "steps": len(c.steps),
                }
                for c in s.spec.cases
            ],
        }
    if s.wiring:
        out["wiring"] = [
            {"instrument": w.instrument, "connect_to": w.connect_to, "note": w.note}
            for w in s.wiring
        ]
    if s.run_id:
        out["run"] = {"run_id": s.run_id, "status": s.run_status, "approval": dict(s.approval)}
    if s.results:
        out["results"] = [
            {
                "id": r.requirement.id,
                "title": r.requirement.title,
                "verdict": r.verdict.value,
                "reason": r.reason,
                "criteria": [
                    {
                        "id": c.criterion.id,
                        "description": c.criterion.description,
                        "limits": c.limits,
                        "measured": c.measured,
                        "verdict": c.verdict.value,
                    }
                    for c in r.criteria
                ],
                "hypothesis": r.hypothesis.text if r.hypothesis else None,
            }
            for r in s.results
        ]
        out["evidence_source"] = s.evidence_source
    return out


class BoardsService:
    """Boards and validation jobs for one runtime. Every method checks the admin principal."""

    def __init__(self, runtime: BenchRuntime, admin: AdminService) -> None:
        self._rt = runtime
        self._admin = admin
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()
        self._board_locks: dict[Path, threading.Lock] = {}
        self._importing: set[str] = set()  # board ids being replaced by import_example

    # ------------------------------------------------------------------ boards
    @property
    def boards_dir(self) -> Path:
        return self._rt.data_dir / "boards"

    def _board_dir(self, board_id: str) -> Path:
        if not BOARD_ID.match(board_id):
            raise ServiceError(ReasonCode.INVALID_PARAMS, f"{board_id!r} is not a board id.")
        path = self.boards_dir / board_id
        if not path.is_dir():
            raise ServiceError(ReasonCode.INVALID_PARAMS, f"There is no board {board_id!r}.")
        return path

    def list(self, who: str) -> list[dict[str, Any]]:
        self._admin.require_admin(who)
        if not self.boards_dir.is_dir():
            return []
        return [
            self._board_info(p)
            for p in sorted(self.boards_dir.iterdir())
            if p.is_dir() and BOARD_ID.match(p.name)
        ]

    def get(self, who: str, board_id: str) -> dict[str, Any]:
        self._admin.require_admin(who)
        return self._board_info(self._board_dir(board_id))

    def _board_info(self, path: Path) -> dict[str, Any]:
        docs: list[dict[str, Any]] = []
        latest = _latest(path)
        folders = (
            (("docs", latest.docs_dir), ("datasheets", latest.datasheets_dir)) if latest else ()
        )
        for folder, base in folders:
            if not base.is_dir():
                continue
            for f in sorted(p for p in base.rglob("*") if p.is_file()):
                docs.append(
                    {
                        "name": f.relative_to(path).as_posix(),
                        "kind": folder,
                        "bytes": f.stat().st_size,
                    }
                )
        jobs = [j.summary() for j in self._jobs.values() if j.board_id == path.name]
        runs_dir = path / "runs"
        if runs_dir.is_dir():
            for f in sorted(runs_dir.glob("*/job.json")):
                try:
                    data = json.loads(f.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if not any(j["id"] == data.get("id") for j in jobs):
                    data["revision"] = job_revision(data, path)
                    jobs.append(data)
        jobs.sort(key=lambda j: str(j.get("started_at", "")), reverse=True)
        return {
            "id": path.name,
            "name": _board_name(path),
            "path": str(path.resolve()),
            "linked": path.is_symlink(),
            "documents": docs,
            "revisions": [{"label": r.label, "implicit": r.implicit} for r in list_revisions(path)],
            "jobs": jobs,
            "last_job": jobs[0] if jobs else None,
        }

    def import_example(self, who: str) -> dict[str, Any]:
        """Copy the packaged SN-B example to `<boards>/sn-b` (replacing an earlier copy). An
        earlier copy that holds decisions or a sign-off is not replaced (Ruling 24), nor one
        that a running validation reads: no job of sn-b starts until the import is done. Takes
        the board's lock, so it never runs during a decision or a sign-off of that board. The
        audit record (`admin` / `board_imported`, synced) is written before the copy is
        replaced; if it fails nothing changes (AuditUnavailable).

        The copy is staged: the example is copied to a hidden folder next to the board, the old
        copy is renamed aside, the new one renamed in, and only then the old one is deleted. A
        failed copy leaves the old board as it was, a linked board's link too. It is recorded
        (`board_import_failed`, the error without any path) and is a ServiceError; when that
        record fails too, AuditUnavailable.

        Folders a crash left behind are swept first, under the lock: every `.sn-b.tmp-*` is
        deleted. When `sn-b` is missing, the newest `.sn-b.old-*` is put back in its place
        before anything else; the other old copies are deleted."""
        self._admin.require_admin(who)
        target = self.boards_dir / "sn-b"
        self.boards_dir.mkdir(parents=True, exist_ok=True)
        with self._board_lock(target):
            with self._lock:
                running = self._running(target.name)
                if running is not None:
                    raise ServiceError(
                        ReasonCode.NOT_ALLOWED,
                        f"Validation {running.id} of {target.name} is running, so the example "
                        f"can't be imported now. Wait for validation {running.id} to finish.",
                        hint=f"Wait for validation {running.id} to finish, then import again.",
                    )
                self._importing.add(target.name)
            try:
                self._import_locked(who, target)
            finally:
                with self._lock:
                    self._importing.discard(target.name)
        return self._board_info(target)

    def _import_locked(self, who: str, target: Path) -> None:
        """`import_example` under the board's lock, with no job of the board running."""
        _sweep_staged(target)
        linked = target.is_symlink()
        if not linked and target.is_dir():
            kept = _decided(target)
            if kept:
                raise ServiceError(
                    ReasonCode.NOT_ALLOWED,
                    f"The example board {target} holds decisions or a sign-off "
                    f"({', '.join(kept)}). Importing it again would delete them.",
                    hint="Keep using the board as it is, or move the folder away first.",
                )
        details = {"board": target.name}
        self._rt.audit.append(
            AuditKind.ADMIN, event="board_imported", principal=who, sync=True, details=details
        )
        tag = uuid.uuid4().hex[:8]
        # hidden names: BOARD_ID never matches a leading ".", so no list shows them as boards
        staged = target.with_name(f".{target.name}.tmp-{tag}")
        aside = target.with_name(f".{target.name}.old-{tag}")
        link = target.readlink() if linked else None
        try:
            shutil.copytree(EXAMPLE_BOARD, staged, ignore=shutil.ignore_patterns("bench"))
            if link is not None:
                target.unlink()  # a link: the old board's files stay where they are
            elif target.exists():
                target.rename(aside)  # a folder, or a file in its place
            staged.rename(target)
        except OSError as exc:
            shutil.rmtree(staged, ignore_errors=True)
            if not os.path.lexists(target):
                with contextlib.suppress(OSError):
                    if link is not None:
                        target.symlink_to(link, target_is_directory=True)  # the link back
                    elif os.path.lexists(aside):
                        aside.rename(target)  # the old copy back in place
            # the record above says it was asked; this one says it was not done. When it
            # can't be written either, AuditUnavailable (503).
            self._rt.audit.append(
                AuditKind.ADMIN,
                event="board_import_failed",
                principal=who,
                sync=True,
                details={**details, "error": _failure(exc)},
            )
            raise ServiceError(
                ReasonCode.NOT_ALLOWED,
                f"The example could not be copied to {target}: {exc}",
                hint="Check that the boards folder can be written, then import again.",
            ) from None
        _remove(aside)

    def register(self, who: str, path: str) -> dict[str, Any]:
        """Register a board directory on this machine (a link under `<boards>/`). A folder of
        the installed package is refused: decisions and sign-offs are never written there, so
        the example is imported as a copy instead."""
        self._admin.require_admin(who)
        source = Path(path).expanduser()
        if source.resolve().is_relative_to(PACKAGE_DIR):
            raise ServiceError(
                ReasonCode.NOT_ALLOWED,
                f"{source} is part of the installed BenchWarden package. Its boards are not "
                "registered: decisions and sign-offs are never written there.",
                hint="Use Add the SN-B example. It copies the example under the data folder.",
            )
        if not source.is_dir() or not any((source / d).is_dir() for d in ("docs", REVISIONS)):
            raise ServiceError(
                ReasonCode.INVALID_PARAMS,
                f"{source} is not a board directory (it needs a docs/ or revisions/ folder).",
                hint="Put the requirements and the netlist in docs/, datasheets in datasheets/, "
                "or one such pair per revision in revisions/<label>/.",
            )
        board_id = re.sub(r"[^A-Za-z0-9_.-]+", "-", source.resolve().name).strip("-") or "board"
        if not BOARD_ID.match(board_id):
            board_id = "board"
        self.boards_dir.mkdir(parents=True, exist_ok=True)
        target = self.boards_dir / board_id
        n = 2
        while target.exists() and target.resolve() != source.resolve():
            target = self.boards_dir / f"{board_id}-{n}"
            n += 1
        if not target.exists():
            target.symlink_to(source.resolve(), target_is_directory=True)
        return self._board_info(target)

    # ------------------------------------------------------------------ jobs
    def validate(
        self, who: str, board_id: str, *, fake: bool, revision: str | None = None
    ) -> dict[str, Any]:
        """Start a validation of a revision of the board (None: the latest) on this bench. One
        running job per board. A revision's simulator.json first switches a simulated SN-B
        board to its variant (BenchRuntime.select_sim_variant), refused while another job or a
        run is busy on the bench."""
        self._admin.require_admin(who)
        board_dir = self._board_dir(board_id)
        rev = self._revision(board_dir, revision)
        try:
            variant = read_simulator(rev)
        except RevisionError as exc:
            raise ServiceError(
                ReasonCode.INVALID_PARAMS,
                str(exc),
                hint='Write {"sensor_node_variant": "rev-b"} or "rev-c", or remove the file.',
            ) from None
        with self._lock:
            running = self._running(board_id)
            if running is not None:
                raise ServiceError(
                    ReasonCode.NOT_ALLOWED,
                    f"A validation of {board_id} is already running ({running.id}).",
                )
            if board_id in self._importing:
                raise ServiceError(
                    ReasonCode.NOT_ALLOWED,
                    f"The board {board_id} is being imported again.",
                    hint="Validate when the import has finished.",
                )
            model = self._model(fake)
            info = self._server_info()
            switched = variant is not None and self._rt.select_sim_variant(
                who, variant, busy=self._busy()
            )
            agent = board_server.agent_principal(self._rt.policy_path)
            issued = self._rt.tokens.create(agent, label=f"board validation {board_id}", by=who)
            job_id = f"job_{uuid.uuid4().hex[:12]}"
            try:
                bench = InProcessBench(
                    mcp_url=str(info["mcp_url"]),
                    data_dir=self._rt.data_dir,
                    agent=agent,
                    agent_token=issued.value,
                )
                stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
                job = Job(
                    id=job_id,
                    board_id=board_id,
                    out_dir=board_dir / "runs" / stamp,
                    model_label=model.label,
                    fake=model.fake,
                    started_at=_now(),
                    revision=rev.label,
                    agent_token_id=issued.id,
                )
                if switched:
                    job.log.write(f"simulated board set to variant {variant}\n")
                opts = Options(
                    board_dir=board_dir.resolve(),
                    bench=self._rt.bench_path.resolve(),
                    policy=self._rt.policy_path.resolve(),
                    out_dir=job.out_dir,
                    data_dir=self._rt.data_dir,
                    auto_approve=False,
                    revision=rev,
                    cache_basis=True,
                )
                job.pipeline = Pipeline(opts, model, JobConsole(job), bench_server=bench)
                job.thread = threading.Thread(
                    target=self._run_job, args=(job,), name=f"board-{job.id}", daemon=True
                )
                self._jobs[job.id] = job
                job.thread.start()
            except BaseException:
                self._jobs.pop(job_id, None)
                self._revoke(issued.id)  # the job never started: nothing uses the token
                raise
        return self.job(who, board_id, job_id)

    def _run_job(self, job: Job) -> None:
        """Run the job's pipeline. When it ends, its agent token is revoked first, then its
        job.json is written, then the job's status changes. A poller that sees the job ended
        also sees the token gone, and the job counts as running until job.json is on disk, so
        an import of the board can't slip in and receive a late runs/<stamp>/job.json."""
        status, exit_code, error = "failed", None, None
        try:
            assert job.pipeline is not None  # noqa: S101 - set by validate()
            exit_code = job.pipeline.run()
            status = "finished"
        except Exception as exc:  # the job records it; the server never dies for a board
            log.exception("board validation %s failed", job.id)
            error = f"{type(exc).__name__}: {exc}"
        finally:
            if job.agent_token_id is not None:  # the job's agent token ends with the job
                self._revoke(job.agent_token_id)
            job.exit_code, job.error = exit_code, error
            job.finished_at = _now()
            self._persist(job, status)
            job.status = status

    def _revoke(self, token_id: str) -> None:
        """Revoke a job's agent token. A failure is logged: the job's end must not fail."""
        try:
            self._rt.tokens.revoke(token_id, by="system")
        except Exception:
            log.warning("could not revoke the board job token %s", token_id, exc_info=True)

    def _persist(self, job: Job, status: str) -> None:
        """Write the job's job.json with its final `status` (the job itself still says
        running)."""
        summary = {**job.summary(), "status": status}
        results = job.out_dir / "results.json"
        if results.is_file():
            try:
                rows = json.loads(results.read_text(encoding="utf-8"))
                counts: dict[str, int] = {}
                for row in rows:
                    v = str(row.get("verdict"))
                    counts[v] = counts.get(v, 0) + 1
                job.verdicts = counts
                summary["verdicts"] = counts
            except (OSError, ValueError):
                pass
        try:
            job.out_dir.mkdir(parents=True, exist_ok=True)
            data = (json.dumps(summary, indent=2) + "\n").encode("utf-8")
            signoff.replace_file(job.out_dir / "job.json", data)  # synced, in one step
        except OSError:
            log.exception("could not write %s", job.out_dir / "job.json")

    def job(self, who: str, board_id: str, job_id: str, since: int = 0) -> dict[str, Any]:
        self._admin.require_admin(who)
        self._board_dir(board_id)
        job = self._find(board_id, job_id)
        if job is None:
            return self._stored_job(board_id, job_id, since)
        lines, total = job.log.since(max(0, since))
        out = job.summary()
        out.update({"log": lines, "log_from": max(0, since), "log_total": total})
        out["state"] = _state_snapshot(job)
        out["reports"] = self._report_files(job.out_dir)
        return out

    def _find(self, board_id: str, job_id: str) -> Job | None:
        if not JOB_ID.match(job_id):
            raise ServiceError(ReasonCode.INVALID_PARAMS, f"{job_id!r} is not a job id.")
        job = self._jobs.get(job_id)
        return job if job is not None and job.board_id == board_id else None

    def _stored_job(self, board_id: str, job_id: str, since: int) -> dict[str, Any]:
        for f in (self.boards_dir / board_id / "runs").glob("*/job.json"):
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if data.get("id") == job_id:
                data["revision"] = job_revision(data, self.boards_dir / board_id)
                data.update({"log": [], "log_from": since, "log_total": 0})
                data["state"] = _stored_state(f.parent)
                data["reports"] = self._report_files(f.parent)
                return dict(data)
        raise ServiceError(ReasonCode.INVALID_PARAMS, f"There is no job {job_id!r}.")

    @staticmethod
    def _report_files(out_dir: Path) -> dict[str, bool]:
        return {
            "html": (out_dir / "report.html").is_file(),
            "md": (out_dir / "report.md").is_file(),
            "plan": (out_dir / "plan.yaml").is_file(),
        }

    def report(self, who: str, board_id: str, job_id: str, fmt: str) -> tuple[bytes, str]:
        """The report file of a job as (bytes, media type)."""
        self._admin.require_admin(who)
        self._board_dir(board_id)
        job = self._find(board_id, job_id)
        out_dir = job.out_dir if job is not None else self._stored_out_dir(board_id, job_id)
        names = {
            "html": ("report.html", "text/html; charset=utf-8"),
            "md": ("report.md", "text/markdown; charset=utf-8"),
            "plan": ("plan.yaml", "application/yaml; charset=utf-8"),
        }
        if fmt not in names:
            raise ServiceError(ReasonCode.INVALID_PARAMS, f"{fmt!r} is not a report format.")
        name, media = names[fmt]
        path = out_dir / name
        if not path.is_file():
            raise ServiceError(ReasonCode.INVALID_PARAMS, f"The job has no {name} yet.")
        return path.read_bytes(), media

    def _stored_out_dir(self, board_id: str, job_id: str) -> Path:
        for f in (self.boards_dir / board_id / "runs").glob("*/job.json"):
            try:
                if json.loads(f.read_text(encoding="utf-8")).get("id") == job_id:
                    return f.parent
            except (OSError, ValueError):
                continue
        raise ServiceError(ReasonCode.INVALID_PARAMS, f"There is no job {job_id!r}.")

    # ------------------------------------------------------------------ revisions, findings
    def revisions(self, who: str, board_id: str) -> dict[str, Any]:
        """The board's revisions in order, each with its latest finished job, and the
        requirements x revisions grid over those jobs (board/findings.py `revision_grid`)."""
        self._admin.require_admin(who)
        board_dir = self._board_dir(board_id)
        by_rev = finished_jobs(board_dir)
        out, columns = [], []
        for rev in list_revisions(board_dir):
            latest = latest_counting(by_rev.get(rev.label, []))
            job, out_dir = (latest[0], latest[1][1]) if latest else (None, None)
            columns.append(job.results if job else None)
            out.append(
                {
                    "label": rev.label,
                    "doc_revision": _doc_revision(rev, out_dir),
                    "job_id": job.job_id if job else None,
                    "verdicts": verdict_counts(job.results) if job else None,
                }
            )
        return {"revisions": out, "rows": revision_grid(columns)}

    def findings(self, who: str, board_id: str, revision: str | None) -> dict[str, Any]:
        """The findings of a revision (None: the latest), derived from its counting jobs and
        those of the earlier revisions, nearest first (board/findings.py `derive`). Each one
        carries the decision that applies to it, or None (board/signoff.py). `job_id` is the
        revision's latest counting job (the draft the findings belong to), None without one:
        then "no findings" means "not validated yet"."""
        self._admin.require_admin(who)
        board_dir = self._board_dir(board_id)
        rev = self._revision(board_dir, revision)
        found = _findings(board_dir, rev)
        latest = latest_counting(finished_jobs(board_dir).get(rev.label, []))
        return {
            "revision": rev.label,
            "job_id": latest[0].job_id if latest else None,
            "findings": [asdict(f) for f in found],
        }

    def revision_spans(self, who: str) -> Sequence[dict[str, Any]]:
        """Per board and revision with a finished job, in board and revision order: `started`
        (the earliest start of any stored job of the revision, finished or failed: every job's
        first step reads the documents, Ruling 33), `last_end` (the latest end of a finished
        job, its start when it has none) and `released_at` (the released signature of the
        revision's current draft, None while it is not released; board/signoff.py
        `draft_state`). Times are UTC datetimes; a job time that does not read as one is
        skipped. A revision without a finished job is left out: it has no end. A revision whose
        signatures can't be read is left out and logged, so a damaged file never reads as
        unreleased. Jobs of a revision folder that no longer exists are left out."""
        self._admin.require_admin(who)
        if not self.boards_dir.is_dir():
            return []
        out: list[dict[str, Any]] = []
        for board_dir in sorted(self.boards_dir.iterdir()):
            if not (board_dir.is_dir() and BOARD_ID.match(board_dir.name)):
                continue
            by_rev = finished_jobs(board_dir)
            stored = _stored_starts(board_dir)
            for rev in list_revisions(board_dir):
                records = by_rev.get(rev.label, [])
                starts = stored.get(rev.label, [])
                ends = [
                    t
                    for d, _ in records
                    if (t := _time(d.get("finished_at")) or _time(d.get("started_at")))
                ]
                if not starts or not ends:
                    continue  # no finished job with a readable time: nothing real to measure
                try:
                    draft = _draft(board_dir, rev)
                except ServiceError as exc:
                    log.warning("board %s %s: %s", board_dir.name, rev.label, exc.message)
                    continue
                released = draft.signed("released")
                out.append(
                    {
                        "board_id": board_dir.name,
                        "revision": rev.label,
                        "started": min(starts),
                        "last_end": max(ends),
                        "released_at": _time(released.at) if released else None,
                    }
                )
        return out

    def decide(
        self,
        actor: Actor,
        board_id: str,
        finding_id: str,
        reason: object,
        *,
        revision: str | None = None,
        decision: object = signoff.ACCEPT_KNOWN,
        expected: object = None,
    ) -> dict[str, Any]:
        """Accept a finding of a revision (None: the latest) as known, with a reason. The
        reason must be text, not blank, at most 500 characters. The finding must exist in the
        current findings. The audit record (`admin` / `finding_decision`, synced) is written
        before decisions.json; if the audit fails nothing is written (AuditUnavailable). By is
        the token's label (None without one), with the token id. Refused while the current
        draft is signed (from its validated signature, Ruling 28), for a board in the installed
        package, and when the folder can't be written. A failed write is recorded
        (`finding_decision_failed`); when that record fails too, AuditUnavailable. Returns the
        revision and the finding with its new decision. Raises ServiceError or
        AuditUnavailable.

        `expected` ({job_id, verdict, measured}, optional) is the finding as the caller saw
        it. When the current finding differs in any of them, the decision is refused before
        any audit record (a stale view, Ruling 39). Without it nothing is compared."""
        who = actor.principal
        self._admin.require_admin(who)
        text = reason.strip() if isinstance(reason, str) else ""
        if not text or len(text) > signoff.MAX_REASON:
            raise ServiceError(
                ReasonCode.INVALID_PARAMS,
                f"A decision needs a reason of 1 to {signoff.MAX_REASON} characters.",
                hint="Say why the finding is accepted as known.",
            )
        if decision not in signoff.DECISION_KINDS:
            raise ServiceError(
                ReasonCode.INVALID_PARAMS,
                f"{decision!r} is not a decision ({', '.join(signoff.DECISION_KINDS)}).",
            )
        seen = _expected(expected)
        board_dir = self._board_dir(board_id)
        rev = self._revision(board_dir, revision)
        with self._board_lock(board_dir):
            _check_folder(rev, "a decision")
            state = _draft(board_dir, rev)
            if state.frozen:
                raise ServiceError(
                    ReasonCode.NOT_ALLOWED,
                    f"Draft {state.number} of revision {rev.label} is signed off "
                    f"({state.status}). Its decisions are read-only.",
                    hint=f"Run a new validation of this revision to start draft "
                    f"{state.number + 1}. The signed copy stays as it was.",
                )
            finding = next((f for f in _findings(board_dir, rev) if f.id == finding_id), None)
            if finding is None:
                raise ServiceError(
                    ReasonCode.INVALID_PARAMS,
                    f"Revision {rev.label} of {board_id} has no finding {finding_id!r} now.",
                    hint="Findings follow the latest job. Load them again and pick one.",
                )
            if seen is not None and seen != {k: getattr(finding, k) for k in EXPECTED_KEYS}:
                raise ServiceError(
                    ReasonCode.NOT_ALLOWED, STALE, hint="Read the findings again, then decide."
                )
            details = {  # "token*" keys are redacted by the audit (AUD-6): the id is by_id
                "board": board_id,
                "revision": rev.label,
                "finding_id": finding_id,
                "decision": signoff.ACCEPT_KNOWN,
                "reason": text,
                "by": actor.label,
                "by_id": actor.token_id,
                "verdict": finding.verdict,
                "measured": finding.measured,
                "reason_bound": signoff.bound_reason(finding),
            }
            self._rt.audit.append(
                AuditKind.ADMIN, event="finding_decision", principal=who, sync=True, details=details
            )
            try:
                made = signoff.add_decision(rev, finding, text, actor, self._rt.clock.now_utc())
            except signoff.DecisionError as exc:
                # the record above says it was asked; this one says it was not kept. When it
                # can't be written either, AuditUnavailable (503): the audit is not complete.
                self._rt.audit.append(
                    AuditKind.ADMIN,
                    event="finding_decision_failed",
                    principal=who,
                    sync=True,
                    details={**details, "error": _failure(exc)},
                )
                raise ServiceError(
                    ReasonCode.NOT_ALLOWED,
                    f"The decision could not be saved: {exc}",
                    hint="Check that the board folder can be written, then decide again.",
                ) from None
        return {"revision": rev.label, "finding": asdict(replace(finding, decision=made))}

    # ------------------------------------------------------------------ revision report, tickets
    def revision_report(
        self, who: str, board_id: str, label: str, fmt: str
    ) -> tuple[bytes, str, str | None]:
        """The report of a revision as (content, media type, download name or None): "html"
        (shown in the browser), "csv" (a download) or "json" (the console's Report screen). It
        is rendered now from the revision's latest counting job, its findings with the
        decisions that apply and the signatures of its current draft, so a signed draft shows
        who signed it. The CSV starts with a UTF-8 BOM, so spreadsheets read it as UTF-8. A
        revision without a counting job, a damaged decisions.json or signature.json is a
        ServiceError."""
        self._admin.require_admin(who)
        if fmt not in REPORT_FORMATS:
            raise ServiceError(
                ReasonCode.INVALID_PARAMS,
                f"{fmt!r} is not a revision report format ({', '.join(REPORT_FORMATS)}).",
            )
        board_dir = self._board_dir(board_id)
        rev = self._revision(board_dir, label)
        data = self._revision_report_data(board_id, board_dir, rev)
        if fmt == "html":
            return render_revision_html(data).encode("utf-8"), "text/html; charset=utf-8", None
        if fmt == "csv":
            name = download_name(board_id, rev.label, "results", ext="csv")
            return results_csv(data).encode("utf-8-sig"), "text/csv; charset=utf-8", name
        doc = json.dumps(revision_report_json(data), ensure_ascii=False)
        return doc.encode("utf-8"), "application/json", None

    def _revision_report_data(
        self,
        board_id: str,
        board_dir: Path,
        rev: Revision,
        *,
        signatures: Sequence[signoff.Signature] | None = None,
        now: datetime | None = None,
        frozen: bool = False,
    ) -> ReportData:
        """The revision report's data. `signatures` None: the signed copies on disk (the report
        keeps those of the current draft, signoff.draft_signatures)."""
        findings = _findings(board_dir, rev)
        decisions = _decisions(rev)
        signed = _signatures(rev) if signatures is None else list(signatures)
        try:
            return revision_report_data(
                board_dir, rev, findings, decisions, signed, now=now, frozen=frozen
            )
        except ReportError as exc:
            raise ServiceError(
                ReasonCode.NOT_ALLOWED,
                f"No report for {board_id} yet. {exc}",
                hint="Validate this revision first. Its report comes from its latest job that "
                "tested something.",
            ) from None

    # ------------------------------------------------------------------ sign-off
    def sign(
        self, actor: Actor, board_id: str, label: str, role: object, *, job_id: object = None
    ) -> dict[str, Any]:
        """Sign the report of revision `label` as `role` ("validated" or "released") with the
        actor's token (spec §7). The rules (board/signoff.py `check_sign`) refuse with
        NOT_ALLOWED and what to do: a token without a label, no counting job, an undecided
        fail or not-tested finding, a second signature of a role in the draft, released before
        validated, released by the person who validated, a changed frozen copy. Then the audit
        record (`admin` / `report_signed`, synced) is written; if it fails nothing is written
        (AuditUnavailable). Then the signed copy. A failed write is recorded
        (`report_sign_failed`) and refused with NOT_ALLOWED; when that record fails too,
        AuditUnavailable. Returns the revision, the draft number, its status and the new
        signature.

        `job_id` (optional) is the job of the report the signer read. When it is not the
        current draft's latest counting job, the sign-off is refused before any audit record
        (a stale view, Ruling 39). Without it nothing is compared."""
        who = actor.principal
        self._admin.require_admin(who)
        if role not in signoff.ROLES:
            raise ServiceError(
                ReasonCode.INVALID_PARAMS,
                f"{role!r} is not a sign-off role ({', '.join(signoff.ROLES)}).",
            )
        if job_id is not None and not (isinstance(job_id, str) and JOB_ID.match(job_id)):
            raise ServiceError(ReasonCode.INVALID_PARAMS, f"{job_id!r} is not a job id.")
        board_dir = self._board_dir(board_id)
        rev = self._revision(board_dir, label)
        with self._board_lock(board_dir):
            _check_folder(rev, "a sign-off")
            state = _draft(board_dir, rev)
            if job_id is not None and job_id != state.job_id:
                raise ServiceError(ReasonCode.NOT_ALLOWED, STALE, hint="Read it again, then sign.")
            findings = _findings(board_dir, rev)
            try:
                signoff.check_sign(rev, state, role, actor, findings)
            except signoff.SignRefused as exc:
                raise ServiceError(ReasonCode.NOT_ALLOWED, exc.message, hint=exc.hint) from None
            now = self._rt.clock.now_utc()
            html: str | None = None
            decisions: bytes | None = None
            if role == "validated":
                try:
                    decisions = signoff.frozen_decisions(rev)
                except signoff.DecisionError as exc:
                    raise ServiceError(
                        ReasonCode.NOT_ALLOWED,
                        str(exc),
                        hint="Repair the file or move it away, then sign again.",
                    ) from None
                pending = signoff.new_signature(
                    state,
                    role,
                    actor,
                    "",
                    now,
                    decisions_sha256=signoff.decisions_sha256(decisions),
                )
                data = self._revision_report_data(
                    board_id, board_dir, rev, signatures=[pending], now=now, frozen=True
                )
                if data.job_id != state.job_id:  # a job finished since the draft was read
                    raise ServiceError(
                        ReasonCode.NOT_ALLOWED,
                        f"A new job of revision {rev.label} finished while signing, so the "
                        "report changed. Nothing was signed.",
                        hint="Check the new report and its findings, then sign again.",
                    )
                html = render_revision_html(data)
                sig = replace(pending, sha256=signoff.report_sha256(html))
            else:
                validated = state.signed("validated")
                assert validated is not None  # noqa: S101 - check_sign refuses without it
                sig = signoff.new_signature(
                    state,
                    role,
                    actor,
                    validated.sha256,
                    now,
                    decisions_sha256=validated.decisions_sha256,
                )
            details = {  # "token*" keys are redacted by the audit (AUD-6): the id is by_id
                "board": board_id,
                "revision": rev.label,
                "role": sig.role,
                "by": sig.by,
                "by_id": sig.token_id,
                "sha256": sig.sha256,
                "decisions_sha256": sig.decisions_sha256,
                "number": sig.number,
                "job_id": sig.job_id,
            }
            self._rt.audit.append(
                AuditKind.ADMIN, event="report_signed", principal=who, sync=True, details=details
            )
            try:
                signoff.write_signature(rev, sig, report_html=html, decisions=decisions)
            except signoff.SignatureError as exc:
                # the record above says it was signed; this one says the copy was not kept.
                # When it can't be written either, AuditUnavailable (503).
                self._rt.audit.append(
                    AuditKind.ADMIN,
                    event="report_sign_failed",
                    principal=who,
                    sync=True,
                    details={**details, "error": _failure(exc)},
                )
                raise ServiceError(
                    ReasonCode.NOT_ALLOWED,
                    f"The sign-off could not be saved: {exc}",
                    hint="Check that the board folder can be written, then sign again.",
                ) from None
        signed = (*state.signatures, sig)
        return {
            "revision": rev.label,
            "draft": sig.number,
            "status": replace(state, signatures=signed).status,
            "signature": asdict(sig),
        }

    def ticket(
        self, who: str, board_id: str, job_id: str, requirement_id: str
    ) -> tuple[bytes, str, str]:
        """The draft ticket of one requirement of a finished job, as (Markdown, media type,
        download name). Any requirement in the job's results may be drafted."""
        self._admin.require_admin(who)
        self._board_dir(board_id)
        job = self._find(board_id, job_id)
        out_dir = job.out_dir if job is not None else self._stored_out_dir(board_id, job_id)
        results = load_results(out_dir)
        if results is None:
            raise ServiceError(
                ReasonCode.INVALID_PARAMS,
                f"The job {job_id} has no results yet.",
                hint="Tickets are drafted from a finished job's results.",
            )
        meta = job.summary() if job is not None else _job_json(out_dir, job_id)
        try:
            data = job_report_data((meta, out_dir), results)
            text = ticket_markdown(data, requirement_id)
        except ReportError as exc:
            raise ServiceError(
                ReasonCode.INVALID_PARAMS,
                f"{exc}",
                hint="Draft a ticket for a requirement in the job's results.",
            ) from None
        name = download_name(board_id, job_id, requirement_id, "ticket", ext="md")
        return text.encode("utf-8"), "text/markdown; charset=utf-8", name

    def _board_lock(self, board_dir: Path) -> threading.Lock:
        """The lock that serialises the decisions, the sign-offs and a re-import of one
        board."""
        key = board_dir.resolve()
        with self._lock:
            return self._board_locks.setdefault(key, threading.Lock())

    # ------------------------------------------------------------------ helpers
    def _running(self, board_id: str) -> Job | None:
        """The board's running job (the caller holds the lock), else None."""
        return next(
            (j for j in self._jobs.values() if j.board_id == board_id and j.status == "running"),
            None,
        )

    def model_available(self) -> bool:
        """True when this server can build the real model now: the same check a validation
        without the canned model makes (`_model`), so Anthropic credentials are found. Nothing
        of the key is returned or kept. It always answers: any failure means False, and nothing
        of the failure is logged or returned (it could echo a byte of the .env file)."""
        try:
            self._model(False)
        except Exception:  # a yes/no probe: the reason is never shown
            return False
        return True

    def _busy(self) -> str | None:
        """A running job on any board (the caller holds the lock), as a reason, else None."""
        running = [j for j in self._jobs.values() if j.status == "running"]
        if not running:
            return None
        return f"the validation {running[0].id} of {running[0].board_id} is running"

    @staticmethod
    def _revision(board_dir: Path, label: str | None) -> Revision:
        try:
            return find_revision(board_dir, label)
        except RevisionError as exc:
            raise ServiceError(
                ReasonCode.INVALID_PARAMS,
                str(exc),
                hint="Revisions are the folders under revisions/ in the board folder.",
            ) from None

    def _model(self, fake: bool) -> Model:
        if fake:
            from benchwarden.board.fake import FakeModel

            return FakeModel()
        try:
            return ClaudeModel(docs=[])
        except (NoApiKey, ModelError) as exc:
            raise ServiceError(
                ReasonCode.INVALID_PARAMS,
                str(exc),
                hint="Start the server with ANTHROPIC_API_KEY set, or validate with the canned "
                "model (fake) to try the flow.",
            ) from None

    def _server_info(self) -> dict[str, Any]:
        path = self._rt.data_dir / "run" / "server.json"
        try:
            info = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            info = {}
        if not isinstance(info, dict) or not info.get("mcp_url"):
            raise ServiceError(
                ReasonCode.NOT_ALLOWED,
                "This server has no MCP URL (stdio transport?): a board validation needs "
                "`benchwarden serve --transport http`.",
            )
        return info


def _expected(raw: object) -> dict[str, str] | None:
    """A decision's `expected`: None, or an object with the text keys of EXPECTED_KEYS (and
    no other). Raises ServiceError (INVALID_PARAMS) otherwise."""
    if raw is None:
        return None
    if (
        not isinstance(raw, dict)
        or set(raw) != set(EXPECTED_KEYS)
        or not all(isinstance(raw[k], str) for k in EXPECTED_KEYS)
    ):
        raise ServiceError(
            ReasonCode.INVALID_PARAMS,
            "expected must be an object with the text keys job_id, verdict and measured.",
            hint="Send the finding's job_id, verdict and measured as the findings gave them.",
        )
    return {k: str(raw[k]) for k in EXPECTED_KEYS}


def _remove(path: Path) -> None:
    """Delete a folder, a file or a link. A failure is ignored: the next import sweeps it."""
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path, ignore_errors=True)
    else:
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)


def _sweep_staged(target: Path) -> None:
    """Clean up after an import that a crash stopped (the caller holds the board's lock).
    Every staged copy `.<name>.tmp-*` is deleted. When the board itself is missing, the newest
    old copy `.<name>.old-*` (by modification time) is put back in its place; every other old
    copy is deleted."""
    parent = target.parent
    for staged in parent.glob(f".{target.name}.tmp-*"):
        _remove(staged)
    old = parent.glob(f".{target.name}.old-*")
    aside = sorted(old, key=lambda p: p.lstat().st_mtime, reverse=True)
    if aside and not os.path.lexists(target):
        with contextlib.suppress(OSError):
            aside.pop(0).rename(target)
    for path in aside:
        _remove(path)


def _failure(exc: Exception) -> str:
    """An error for a `*_failed` audit record: its class name and what went wrong, never a
    file path (an OSError's text, a DecisionError's cause)."""
    name = type(exc).__name__
    if isinstance(exc, OSError):
        detail = exc.strerror
    elif isinstance(exc, signoff.DecisionError):
        detail = exc.cause
    else:
        detail = None
    return f"{name}: {detail}" if detail else name


def _doc_revision(rev: Revision, out_dir: Path | None) -> str | None:
    """The revision the documents state (`TestBasis.revision`): from the test basis the job
    used, else the revision's stored basis, else None."""
    if out_dir is not None:
        try:
            text = (out_dir / "test-basis.json").read_text(encoding="utf-8")
            return TestBasis.model_validate_json(text).revision
        except (OSError, ValueError):
            pass
    basis = load_basis(rev)
    return basis.revision if basis else None


STORED_STATUSES = ("finished", "failed")  # a stored job.json is written when a job ends


def _stored_starts(board_dir: Path) -> dict[str, list[datetime]]:
    """The start times of the board's stored jobs, finished or failed, per revision label.
    An unreadable job.json or start time is skipped."""
    out: dict[str, list[datetime]] = {}
    runs = board_dir / "runs"
    if not runs.is_dir():
        return out
    for f in runs.glob("*/job.json"):
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or data.get("status") not in STORED_STATUSES:
            continue
        started = _time(data.get("started_at"))
        if started is not None:
            out.setdefault(job_revision(data, board_dir), []).append(started)
    return out


def _time(text: object) -> datetime | None:
    """An ISO 8601 time as a UTC datetime (a time without a zone is UTC); None otherwise."""
    if not isinstance(text, str) or not text:
        return None
    try:
        value = datetime.fromisoformat(text)
    except ValueError:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _latest(path: Path) -> Revision | None:
    """The board's latest revision (the root docs/ for a board without revisions/)."""
    try:
        return find_revision(path, None)
    except (RevisionError, OSError):
        return None


def download_name(*parts: str, ext: str) -> str:
    """A file name for Content-Disposition: each part reduced to ASCII letters, digits, "_",
    "." and "-" (no quotes, slashes, spaces or line breaks), at most 64 characters, joined
    with "-"."""
    safe = []
    for part in parts:
        cleaned = _UNSAFE_NAME.sub("-", part).strip("-.")[:64].strip("-.")
        safe.append(cleaned or "x")
    return "-".join(safe) + "." + ext


def _job_json(out_dir: Path, job_id: str) -> dict[str, Any]:
    try:
        data = json.loads((out_dir / "job.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = None
    return data if isinstance(data, dict) else {"id": job_id}


def _check_folder(rev: Revision, what: str) -> None:
    """Refuse `what` ("a decision", "a sign-off") before it is audited: the revision's folder
    is part of the installed package, or it can't be written."""
    folder = revision_dir(rev)
    if folder.resolve().is_relative_to(PACKAGE_DIR):
        raise ServiceError(
            ReasonCode.NOT_ALLOWED,
            f"{folder} is part of the installed BenchWarden package. Decisions and sign-offs "
            "are not written there.",
            hint="Import the example in the console (a copy under the data folder) and work "
            "on that copy.",
        )
    if not os.access(folder, os.W_OK):
        raise ServiceError(
            ReasonCode.NOT_ALLOWED,
            f"The board folder {folder} can't be written, so {what} can't be saved.",
            hint="Make the folder writable for the user that runs the server.",
        )


def _signatures(rev: Revision) -> list[signoff.Signature]:
    """The revision's signatures. A damaged signature.json is a ServiceError."""
    try:
        return signoff.load_signatures(rev)
    except signoff.SignatureError as exc:
        raise ServiceError(
            ReasonCode.NOT_ALLOWED,
            str(exc),
            hint=REPAIR_HINT,
        ) from None


def _draft(board_dir: Path, rev: Revision) -> signoff.DraftState:
    """The revision's current draft: its latest counting job and that job's signatures
    (signoff.draft_state). A damaged signature.json is a ServiceError."""
    latest = latest_counting(finished_jobs(board_dir).get(rev.label, []))
    try:
        return signoff.draft_state(rev, latest[0].job_id if latest else None)
    except signoff.SignatureError as exc:
        raise ServiceError(
            ReasonCode.NOT_ALLOWED,
            str(exc),
            hint=REPAIR_HINT,
        ) from None


def _decisions(rev: Revision) -> list[signoff.Decision]:
    """The revision's decisions. A damaged decisions.json is a ServiceError."""
    try:
        return signoff.load_decisions(rev)
    except signoff.DecisionError as exc:
        raise ServiceError(
            ReasonCode.NOT_ALLOWED,
            str(exc),
            hint="Repair the file or move it away. Its decisions are not used until then.",
        ) from None


def _findings(board_dir: Path, rev: Revision) -> list[Finding]:
    """The revision's findings (`BoardsService.findings`), each with the decision that
    applies to it. A damaged decisions.json is a ServiceError. So is a counting job of the
    revision whose results repeat a criterion id (Ruling 37): a finding's id is
    `<criterion id>:<kind>`, so its findings and decisions would mix. The findings, the
    decisions and the revision report of that revision are refused; the job's own report is
    not."""
    labels = [r.label for r in list_revisions(board_dir)]
    by_rev = finished_jobs(board_dir)

    def counting(label: str) -> list[JobResults]:
        return counting_jobs(by_rev.get(label, []))

    for job in counting(rev.label):
        twice = repeated_ids(c.criterion.id for r in job.results for c in r.criteria)
        if twice:
            raise ServiceError(
                ReasonCode.NOT_ALLOWED,
                f"Job {job.job_id} of revision {rev.label} has criterion id "
                f"{', '.join(twice)} more than once, so its findings would mix.",
                hint=f"Criterion ids {', '.join(twice)} repeat. Validate revision {rev.label} "
                "again: a new test basis must give each criterion its own id. The job's own "
                "report still opens.",
            )

    index = labels.index(rev.label)
    earlier = [job for label in reversed(labels[:index]) for job in reversed(counting(label))]
    return signoff.with_decisions(derive(counting(rev.label), earlier), _decisions(rev))


def _decided(board_dir: Path) -> list[str]:
    """What in the board folder a re-import would delete for good: any decisions.json or
    numbered signed copy (signed/<n>/), in the board root (an implicit revision) or a revision
    folder. An empty signed/ holds nothing and never blocks."""
    folders = [board_dir]
    revisions = board_dir / REVISIONS
    if revisions.is_dir():
        folders += sorted(p for p in revisions.iterdir() if p.is_dir())
    found: list[str] = []
    for folder in folders:
        if (folder / signoff.DECISIONS_FILE).exists():
            found.append((folder / signoff.DECISIONS_FILE).relative_to(board_dir).as_posix())
        signed = folder / signoff.SIGNED_DIR
        if signed.is_dir():
            found += [
                p.relative_to(board_dir).as_posix()
                for p in sorted(signed.iterdir())
                if p.is_dir() and _COPY.match(p.name)
            ]
    return found


def _board_name(path: Path) -> str:
    """The first Markdown heading of the latest revision's docs/requirements.md, else the
    directory name."""
    latest = _latest(path)
    if latest is None:
        return path.name
    req = latest.docs_dir / "requirements.md"
    try:
        for line in req.read_text(encoding="utf-8").splitlines()[:20]:
            if line.startswith("# "):
                return line[2:].strip()[:120]
    except OSError:
        pass
    return path.name


__all__ = [
    "REPORT_FORMATS",
    "STEP_NAMES",
    "BoardsService",
    "InProcessBench",
    "Job",
    "JobConsole",
    "JobLog",
    "download_name",
]

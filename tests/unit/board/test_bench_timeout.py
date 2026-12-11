"""Rulings 42 and 43: every bench call of the board pipeline, and the connection handshake, get
a read timeout. A call that gets no answer fails the job with a plain error and EXIT_BENCH; it
never hangs, and it leaves no run going unwatched. Normal calls are unaffected. The tests use a
1 s timeout and generous wall-clock bounds (they hold on a loaded machine); the default is 60 s."""

from __future__ import annotations

import copy
import io
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import pytest
from mcp import MCPError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from benchwarden.board import pipeline as pipeline_mod
from benchwarden.board import server as board_server
from benchwarden.board.bench import (
    DEFAULT_CALL_TIMEOUT_S,
    BenchClient,
    BenchError,
    BenchInfo,
    BenchTimeout,
    connect,
)
from benchwarden.board.console import Console
from benchwarden.board.fake import FakeModel
from benchwarden.board.models import PlanSpec, TestBasis
from benchwarden.board.pipeline import EXIT_BENCH, EXIT_OK, Options, Pipeline
from benchwarden.serve import build_http_app
from benchwarden.services.agent import AgentService
from tests.integration.conftest import make_project, start
from tests.mcp_server.helpers import serve_http
from tests.unit.board.conftest import snb_describe

TIMEOUT = 1.0  # seconds: the call timeout of these tests
BOUND = 15.0  # seconds: "it did not hang", with room for a loaded machine
AGENT = "claude-agent"
PLAN_HASH = "sha256:plan-of-this-job"

Answer = dict[str, Any] | Callable[[dict[str, Any]], dict[str, Any]]


def _result(data: dict[str, Any], *, ok: bool = True) -> SimpleNamespace:
    """A CallToolResult as BenchClient reads it."""
    return SimpleNamespace(
        structured_content={"ok": ok, "data": data},
        content=[SimpleNamespace(text="stub answer")],
        is_error=not ok,
    )


class StubSession:
    """An MCP session whose tools answer in turn from `answers` (the last answer repeats; a
    callable answer gets the call's arguments). A tool in `silent` never answers."""

    def __init__(self, answers: dict[str, list[Answer]], silent: set[str]) -> None:
        self.answers = copy.deepcopy(answers)  # each test pops from its own lists
        self.silent = silent
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_tool(self, tool: str, args: dict[str, Any]) -> SimpleNamespace:
        self.calls.append((tool, args))
        if tool in self.silent:
            await anyio.sleep_forever()
        queue = self.answers[tool]
        answer = queue.pop(0) if len(queue) > 1 else queue[0]
        return _result(answer(args) if callable(answer) else answer)

    def tools(self) -> list[str]:
        return [tool for tool, _ in self.calls]


# ------------------------------------------------------------------ BenchClient
def test_a_call_that_never_answers_fails_within_the_timeout() -> None:
    bench = BenchClient(StubSession({}, {"run_status"}), timeout_s=TIMEOUT)
    t0 = time.monotonic()
    with pytest.raises(BenchTimeout) as caught:
        anyio.run(bench.expect, "run_status", {"run_id": "run_x"})
    assert TIMEOUT <= time.monotonic() - t0 < BOUND
    assert str(caught.value) == "The bench did not answer run_status within 1 s."
    assert isinstance(caught.value, BenchError)  # every caller that handles BenchError is safe


def test_a_normal_call_is_unaffected() -> None:
    session = StubSession({"bench_describe": [snb_describe()]}, set())
    bench = BenchClient(session, timeout_s=TIMEOUT)
    assert anyio.run(bench.expect, "bench_describe") == snb_describe()
    assert session.tools() == ["bench_describe"]


def test_an_mcp_error_is_a_bench_error() -> None:
    class Closed:
        async def call_tool(self, tool: str, args: dict[str, Any]) -> Any:
            raise MCPError(code=-32000, message="Connection closed")

    with pytest.raises(BenchError) as caught:
        anyio.run(BenchClient(Closed()).call, "run_status")
    assert str(caught.value) == "run_status failed: Connection closed"


def test_the_default_timeout_is_60_s_from_one_place(tmp_path: Path) -> None:
    opts = Options(tmp_path, tmp_path / "b.yaml", tmp_path / "p.yaml", tmp_path, tmp_path)
    assert DEFAULT_CALL_TIMEOUT_S == 60.0
    assert opts.call_timeout_s == DEFAULT_CALL_TIMEOUT_S
    assert BenchClient(object()).timeout_s == DEFAULT_CALL_TIMEOUT_S


# ------------------------------------------------------------------ the pipeline
class StubServer:
    """The BenchServer the pipeline is given (like the console's in-process bench)."""

    agent = AGENT
    agent_token = "bw_stub"  # noqa: S105 - a stub, never a real token

    def __init__(self, data_dir: Path, mcp_url: str = "http://127.0.0.1:9/mcp") -> None:
        self.data_dir = data_dir
        self.mcp_url = mcp_url

    def approve_command(self, approval_id: str) -> str:
        return f"benchwarden approvals approve {approval_id}"

    def admin_approve(self, approval_id: str, note: str) -> None:
        raise AssertionError("no approval in this test")

    def stop(self) -> None:
        raise AssertionError("the pipeline does not own this server")


def _job(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bench: BenchInfo,
    basis: TestBasis,
    spec: PlanSpec,
    session: StubSession | None = None,
    mcp_url: str = "http://127.0.0.1:9/mcp",
) -> tuple[Pipeline, io.StringIO, list[float]]:
    """A pipeline that goes straight to step 4 (steps 1 and 2 done). With `session`, its MCP
    session is that stub; without, it connects to `mcp_url` for real."""
    timeouts: list[float] = []

    @asynccontextmanager
    async def stub_connect(url: str, token: str, *, timeout_s: float) -> AsyncIterator[Any]:
        timeouts.append(timeout_s)
        yield BenchClient(session, timeout_s)

    async def steps_1_and_2(self: Pipeline, bench_client: BenchClient) -> None:
        self.s.bench, self.s.basis, self.s.spec, self.s.plan_yaml = bench, basis, spec, "plan"
        self.s.plan_hash = PLAN_HASH

    async def no_analysis(self: Pipeline, bench_client: BenchClient) -> None:
        return None

    if session is not None:
        monkeypatch.setattr(pipeline_mod, "connect", stub_connect)
    monkeypatch.setattr(Pipeline, "_load", lambda self: None)
    monkeypatch.setattr(Pipeline, "_read", steps_1_and_2)
    monkeypatch.setattr(Pipeline, "_plan", steps_1_and_2)
    monkeypatch.setattr(Pipeline, "_analyse", no_analysis)
    monkeypatch.setattr(Pipeline, "_report", lambda self: None)
    opts = Options(
        tmp_path,
        tmp_path / "bench.yaml",
        tmp_path / "policy.yaml",
        tmp_path / "out",
        tmp_path,
        poll_s=0.01,
        call_timeout_s=TIMEOUT,
    )
    out = io.StringIO()
    server = StubServer(tmp_path, mcp_url)
    p = Pipeline(opts, FakeModel(), Console(out, color=False), bench_server=server)
    return p, out, timeouts


def _status(run_id: str, status: str, started_by: str = AGENT) -> dict[str, Any]:
    return {
        "run_id": run_id,
        "status": status,
        "counts": {"passed": 1} if status == "completed" else {},
        "started_by": started_by,
        "plan_hash": PLAN_HASH,
    }


ANSWERS: dict[str, list[Answer]] = {
    "run_list": [{"runs": [{"run_id": "run_old", "status": "completed"}]}],
    "run_start": [{"run_id": "run_x", "status": "queued"}],
    "run_status": [_status("run_x", "running"), _status("run_x", "completed")],
    "run_abort": [lambda args: {"run_id": args["run_id"], "status": "aborted"}],
}


def _timed_run(p: Pipeline) -> tuple[int, float]:
    t0 = time.monotonic()
    code = p.run()
    return code, time.monotonic() - t0


def test_a_run_status_that_never_answers_fails_the_job(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bench: BenchInfo,
    basis: TestBasis,
    spec: PlanSpec,
) -> None:
    session = StubSession(ANSWERS, {"run_status"})
    p, out, timeouts = _job(tmp_path, monkeypatch, bench, basis, spec, session)
    code, took = _timed_run(p)
    log = out.getvalue()
    assert code == EXIT_BENCH
    assert took < BOUND, log  # the call timeout and one abort, never a hang
    assert timeouts == [TIMEOUT]  # Options.call_timeout_s reaches the session
    assert "stopped: The bench did not answer run_status within 1 s." in log
    assert session.tools() == ["run_list", "run_start", "run_status", "run_abort"]
    assert "run_abort run_x: sent" in log


def test_the_job_ends_when_the_abort_gets_no_answer_either(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bench: BenchInfo,
    basis: TestBasis,
    spec: PlanSpec,
) -> None:
    session = StubSession(ANSWERS, {"run_status", "run_abort"})
    p, out, _ = _job(tmp_path, monkeypatch, bench, basis, spec, session)
    code, took = _timed_run(p)
    log = out.getvalue()
    assert code == EXIT_BENCH
    assert took < BOUND, log
    assert "run_abort run_x: The bench did not answer run_abort within 1 s." in log
    assert "stopped: The bench did not answer run_status within 1 s." in log  # the cause


def test_a_run_that_answers_is_unaffected_by_the_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bench: BenchInfo,
    basis: TestBasis,
    spec: PlanSpec,
) -> None:
    session = StubSession(ANSWERS, set())
    p, out, _ = _job(tmp_path, monkeypatch, bench, basis, spec, session)
    code = p.run()
    log = out.getvalue()
    assert code == EXIT_OK, log
    assert session.tools() == ["run_list", "run_start", "run_status", "run_status"]
    assert "run completed: 1 passed" in log
    assert "did not answer" not in log


def test_a_run_start_that_never_answers_aborts_the_run_it_may_have_started(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bench: BenchInfo,
    basis: TestBasis,
    spec: PlanSpec,
) -> None:
    """The server may finish an abandoned run_start on its own thread. The job lists the runs
    and aborts the one that is new, not final, of its agent and of its plan; nothing else."""
    statuses = {
        "run_new": _status("run_new", "queued"),
        "run_mine_done": _status("run_mine_done", "completed"),
        "run_others": _status("run_others", "queued", started_by="stdio-agent"),
        "run_old": _status("run_old", "running"),
    }
    answers = {
        **ANSWERS,
        "run_list": [
            {"runs": [{"run_id": "run_old", "status": "running"}]},  # before run_start
            {
                "runs": [
                    {"run_id": "run_new", "status": "queued"},
                    {"run_id": "run_mine_done", "status": "completed"},
                    {"run_id": "run_others", "status": "queued"},
                    {"run_id": "run_old", "status": "running"},
                ]
            },
        ],
        "run_status": [lambda args: statuses[args["run_id"]]],
    }
    session = StubSession(answers, {"run_start"})
    p, out, _ = _job(tmp_path, monkeypatch, bench, basis, spec, session)
    code, took = _timed_run(p)
    log = out.getvalue()
    assert code == EXIT_BENCH
    assert took < BOUND, log
    assert "stopped: The bench did not answer run_start within 1 s." in log
    aborted = [args["run_id"] for tool, args in session.calls if tool == "run_abort"]
    assert aborted == ["run_new"]
    checked = [args["run_id"] for tool, args in session.calls if tool == "run_status"]
    assert checked == ["run_new", "run_others"]  # final and older runs are not even checked
    assert "run_abort run_new: sent" in log


def test_a_run_list_that_never_answers_after_run_start_keeps_the_jobs_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bench: BenchInfo,
    basis: TestBasis,
    spec: PlanSpec,
) -> None:
    session = StubSession(ANSWERS, {"run_start"})
    p, out, _ = _job(tmp_path, monkeypatch, bench, basis, spec, session)

    async def silent_after_start(tool: str, args: dict[str, Any]) -> SimpleNamespace:
        if tool == "run_list" and "run_start" in session.tools():
            await anyio.sleep_forever()
        return await StubSession.call_tool(session, tool, args)

    monkeypatch.setattr(session, "call_tool", silent_after_start)
    code, took = _timed_run(p)
    log = out.getvalue()
    assert code == EXIT_BENCH
    assert took < BOUND, log
    assert "run_list: The bench did not answer run_list within 1 s." in log
    assert "stopped: The bench did not answer run_start within 1 s." in log


# ------------------------------------------------------------------ real servers
def test_a_stalled_handshake_ends_the_job_with_a_plain_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bench: BenchInfo,
    basis: TestBasis,
    spec: PlanSpec,
) -> None:
    """A server that takes every request and never answers: the MCP handshake stalls."""
    release = threading.Event()

    async def stall(request: Request) -> Response:
        while not release.is_set():
            await anyio.sleep(0.05)
        return Response(status_code=503)

    def app(port: int) -> Starlette:
        return Starlette(routes=[Route("/mcp", stall, methods=["GET", "POST", "DELETE"])])

    with serve_http(app) as base:
        try:
            p, out, _ = _job(tmp_path, monkeypatch, bench, basis, spec, mcp_url=f"{base}/mcp")
            code, took = _timed_run(p)
        finally:
            release.set()
    log = out.getvalue()
    assert code == EXIT_BENCH, log
    assert TIMEOUT <= took < BOUND, log
    assert "stopped: The bench did not answer the connection handshake within 1 s." in log


@pytest.fixture
def live_bench(tmp_path: Path) -> Iterator[tuple[str, str, threading.Event]]:
    """A real BenchWarden server (MCP over Streamable HTTP, uvicorn in a thread) and an agent
    token. Its run_status blocks until the returned event is set (a stuck lock, say)."""
    project = make_project(tmp_path)
    rt = start(project, tmp_path / "data")
    agent = board_server.agent_principal(project / "policy.yaml")
    token = rt.tokens.create(agent, label="timeout test", by="system").value
    release = threading.Event()
    try:
        with serve_http(lambda port: build_http_app(rt, "127.0.0.1", port)) as base:
            try:
                yield f"{base}/mcp", token, release
            finally:
                release.set()
    finally:
        rt.shutdown()


def test_a_stuck_run_status_on_a_real_server_fails_the_call_and_the_session_lives_on(
    live_bench: tuple[str, str, threading.Event], monkeypatch: pytest.MonkeyPatch
) -> None:
    url, token, release = live_bench

    def stuck(self: AgentService, who: str, run_id: str) -> dict[str, Any]:
        release.wait(30)
        raise AssertionError("released at teardown only")

    monkeypatch.setattr(AgentService, "run_status", stuck)

    async def scenario() -> tuple[float, str, dict[str, Any]]:
        async with connect(url, token, timeout_s=TIMEOUT) as bench:
            t0 = time.monotonic()
            with pytest.raises(BenchTimeout) as caught:
                await bench.expect("run_status", {"run_id": "run_0123456789ab"})
            took = time.monotonic() - t0
            after = await bench.expect("bench_describe")  # the same session still answers
        return took, str(caught.value), after

    t0 = time.monotonic()
    took, message, after = anyio.run(scenario)
    assert message == "The bench did not answer run_status within 1 s."
    assert TIMEOUT * 0.9 < took < BOUND
    assert after.get("devices")
    assert time.monotonic() - t0 < BOUND  # the session closed without waiting for the call


def test_a_run_rejected_before_it_starts_is_not_announced_as_running(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bench: BenchInfo,
    basis: TestBasis,
    spec: PlanSpec,
) -> None:
    """First real-model run (11 Dec 2026): the plan approval expired while the Mac slept. The
    log said RUNNING and then "run rejected:" with no reason."""
    rejected = {**_status("run_x", "rejected"), "error_code": "APPROVAL_EXPIRED"}
    answers = {**ANSWERS, "run_status": [rejected]}
    p, out, _ = _job(tmp_path, monkeypatch, bench, basis, spec, StubSession(answers, set()))
    p.run()
    log = out.getvalue()
    assert "RUNNING" not in log, log
    assert "run rejected (APPROVAL_EXPIRED): no case ran" in log, log
    assert "the plan approval expired before a human approved it" in log, log

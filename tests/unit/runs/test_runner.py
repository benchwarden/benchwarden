"""The runner's control flow against a scripted executor (RUN-4..RUN-9, RUN-14).

The integration tests (tests/integration/test_runs.py) run plans on the simulator; these drive
the branches that are hard to reach there: recovery failures, step timeouts, capture failures,
teardown budgets, store failures. The fake executor answers each command from a script.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from benchwarden.clock import FakeClock
from benchwarden.core.artifacts import ArtifactStore
from benchwarden.core.commands import Command
from benchwarden.core.executor import ExecutionResult, SubmitContext
from benchwarden.core.policy import Outcome
from benchwarden.core.policy.decision import Reason
from benchwarden.core.runs.expand import expand
from benchwarden.core.runs.model import RunStatus
from benchwarden.core.runs.runner import Runner, slug
from benchwarden.core.store import PlanRow, RunRow, Store, state_db_path
from benchwarden.errors import ExecCode, ExecutionError, ReasonCode, StoreError
from tests.rig import T0
from tests.unit.runs.helpers import OPERATOR, plan

RUN = "run_0000abcd"
Answer = Callable[[Command], ExecutionResult]


def ok(data: dict[str, Any] | None = None) -> ExecutionResult:
    return ExecutionResult(True, Outcome.ALLOW, audit_seq=1, data=data or {})


def fails(code: str = "DEVICE_FAULT") -> ExecutionResult:
    return ExecutionResult(False, Outcome.ALLOW, error_code=code, error_message="it broke")


def denied() -> ExecutionResult:
    reason = Reason(ReasonCode.LIMIT_EXCEEDED, "too high", "devices.psu1.psu.set.limits")
    return ExecutionResult(
        False, Outcome.DENY, (reason,), error_code="LIMIT_EXCEEDED", error_message="too high"
    )


class FakeExecutor:
    """Scripted answers per op (a function of the command) and capture hooks."""

    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.answers: dict[str, Answer] = {}
        self.seen: list[Command] = []
        self.capture_ok = True
        self.trace_error: str | None = None  # "start" or "stop"
        self.sample_error = False
        self.traces: list[tuple[str, str]] = []

    def submit(self, command: Command, ctx: SubmitContext) -> ExecutionResult:
        assert ctx.run is not None and ctx.run.run_id == RUN  # every step runs as the run
        self.seen.append(command)
        answer = self.answers.get(command.op, lambda c: ok())
        return answer(command)

    def capture_allowed(self, ctx: SubmitContext, command: Command) -> ExecutionResult:
        return ok() if self.capture_ok else denied()

    def start_trace(self, ctx: SubmitContext, bus: str, path: str, fmt: str) -> str:
        if self.trace_error == "start":
            raise ExecutionError(ExecCode.DEVICE_FAULT, "no trace")
        Path(path).write_text(f"{fmt} trace\n")
        self.traces.append((bus, fmt))
        return f"tr_{len(self.traces)}"

    def stop_trace(self, ctx: SubmitContext, bus: str, trace_id: str) -> int:
        if self.trace_error == "stop":
            raise ExecutionError(ExecCode.DEVICE_FAULT, "stuck")
        return 1

    def sample(self, device: str, channel: str) -> tuple[float, float]:
        if self.sample_error:
            raise ExecutionError(ExecCode.DRIVER_TIMEOUT, "slow")
        return 12.0, 0.25


class Env:
    def __init__(self, tmp: Path) -> None:
        self.clock = FakeClock(T0, mono=100.0)
        self.store = Store.open(state_db_path(tmp))
        self.artifacts = ArtifactStore(tmp, self.store, self.clock)
        self.executor = FakeExecutor(self.clock)
        self.store.add_plan(PlanRow("sha256:x", "unit", "", {}, T0))
        self.store.add_run(RunRow(RUN, "sha256:x", "running", True, "claude-agent", T0))

    def runner(self, text: str, **kw: Any) -> Runner:
        return Runner(
            run_id=RUN,
            expanded=expand(plan(text)),
            principal=OPERATOR,
            unattended=True,
            plan_approved=True,
            on_infrastructure_error=kw.pop("on_infrastructure_error", "abort"),
            executor=self.executor,  # type: ignore[arg-type]
            artifacts=self.artifacts,
            store=self.store,
            clock=self.clock,
            **kw,
        )

    def cases(self) -> dict[str, Any]:
        return {c.name: c for c in self.store.list_cases(RUN)}


@pytest.fixture
def new_env(tmp_path: Path) -> Iterator[Callable[[], Env]]:
    made: list[Env] = []

    def make() -> Env:
        made.append(Env(tmp_path / f"env{len(made)}"))
        return made[-1]

    yield make
    for e in made:
        e.store.close()


@pytest.fixture
def env(new_env: Callable[[], Env]) -> Env:
    return new_env()


def p(steps: str, *, setup: str = "", teardown: str = "", extra: str = "", case: str = "") -> str:
    return f"""
kind: Plan
version: 1
name: unit
{extra}
setup:
{setup or "  - relay.set: {device: relays, relay: K1, state: closed}"}
cases:
  - id: c
{case}
    steps:
{steps}
teardown:
{teardown or "  - relay.set: {device: relays, relay: K1, state: open}"}
"""


MEASURE = "      - psu.measure: {device: psu1, channel: ch1, save_as: m}\n"


# ------------------------------------------------------------------ outcomes
def test_a_passing_plan(env: Env) -> None:
    env.executor.answers["psu.measure"] = lambda c: ok({"voltage": 12.0, "current": 0.2})
    out = env.runner(p(MEASURE + "      - assert: {var: m.current, lt: 0.5}")).run()
    assert out.status is RunStatus.COMPLETED and out.counters["passed"] == 1
    assert [c.op for c in env.executor.seen] == ["relay.set", "psu.measure", "relay.set"]
    steps = env.store.list_steps(RUN, 1)
    assert steps[0].data["voltage"] == 12.0 and steps[1].data["value"] == 0.2


def test_a_denied_step_is_policy_denied_and_stops_the_run(env: Env) -> None:
    """INV-12 / RUN-14: a runtime denial is an error, never an approval wait."""
    env.executor.answers["psu.set"] = lambda c: denied()
    text = p("      - psu.set: {device: psu1, channel: ch1, voltage: 12.0, current_limit: 1.0}")
    text = text.replace("teardown:", "  - id: d\n    steps:\n" + MEASURE + "teardown:")
    out = env.runner(text).run()
    assert out.status is RunStatus.ERROR and out.error_code == "case_error"
    c = env.cases()["c#1"]
    assert c.status == "error" and c.classification == "policy_denied"
    assert out.counters["denied"] == 1
    assert env.cases()["d#1"].status == "skipped"  # on_infrastructure_error: abort
    assert env.store.list_steps(RUN, 1)[0].data["reasons"][0]["code"] == "LIMIT_EXCEEDED"


def test_infrastructure_errors_continue_when_configured(env: Env) -> None:
    env.executor.answers["psu.measure"] = lambda c: fails()
    text = p(MEASURE).replace(
        "teardown:", "  - id: d\n    steps:\n      - wait: {duration: 1ms}\nteardown:"
    )
    out = env.runner(text, on_infrastructure_error="continue").run()
    assert out.status is RunStatus.COMPLETED
    c = env.cases()
    assert c["c#1"].status == "error" and c["c#1"].classification == "infrastructure"
    assert c["d#1"].status == "passed"


def test_retry_without_recover_steps(env: Env) -> None:
    calls = iter([fails(), ok({"voltage": 1.0, "current": 0.1})])
    env.executor.answers["psu.measure"] = lambda c: next(calls)
    out = env.runner(p(MEASURE, case="    on_failure: {retry: 1}")).run()
    c = env.cases()["c#1"]
    assert out.status is RunStatus.COMPLETED and c.status == "flaky" and c.attempts == 2
    assert c.data["attempt_failures"] == [
        {"attempt": 1, "step_id": "psu.measure-1", "code": "DEVICE_FAULT", "message": "it broke"}
    ]


def test_a_failed_recovery_is_an_error(env: Env) -> None:
    env.executor.answers["psu.measure"] = lambda c: fails()
    env.executor.answers["psu.output"] = lambda c: fails("DRIVER_TIMEOUT")
    case = (
        "    on_failure:\n      retry: 2\n      recover:\n"
        "        - psu.output: {device: psu1, channel: ch1, enabled: false}"
    )
    out = env.runner(p(MEASURE, case=case)).run()
    c = env.cases()["c#1"]
    assert c.status == "error" and c.data["recovery_failed"] is True
    assert c.attempts == 2  # the failed attempt and the failed recovery; no third try
    assert c.data["failure"]["message"].startswith("recovery failed")
    assert c.classification == "timeout"
    assert out.status is RunStatus.ERROR
    assert [s.idx for s in env.store.list_steps(RUN, 1)] == [0, 1000]  # recover steps at 1000+


def test_setup_failure_and_setup_assertion(env: Env) -> None:
    env.executor.answers["relay.set"] = lambda c: fails() if c.params["state"] == "closed" else ok()
    out = env.runner(p(MEASURE)).run()
    assert out.status is RunStatus.ERROR and out.error_code == "setup_failed"
    c = env.cases()
    assert c["setup"].status == "error" and c["c#1"].status == "skipped"
    assert c["teardown"].status == "passed"


def test_a_setup_assertion_fails_the_setup(env: Env) -> None:
    env.executor.answers["psu.measure"] = lambda c: ok({"voltage": 1.0, "current": 0.1})
    setup = "  - psu.measure: {device: psu1, channel: ch1, save_as: m}\n"
    setup += "  - assert: {var: m.voltage, gt: 100}"
    out = env.runner(p(MEASURE, setup=setup)).run()
    assert out.status is RunStatus.ERROR and env.cases()["setup"].status == "failed"


def test_teardown_failures_are_warnings(env: Env) -> None:
    env.executor.answers["relay.set"] = lambda c: fails() if c.params["state"] == "open" else ok()
    out = env.runner(p(MEASURE)).run()
    assert out.status is RunStatus.COMPLETED
    assert env.cases()["teardown"].status == "error"
    assert any(w.startswith("teardown:") for w in out.warnings)


# ------------------------------------------------------------------ timeouts
def test_step_timeouts(env: Env, new_env: Callable[[], Env]) -> None:
    def slow(c: Command) -> ExecutionResult:
        env.clock.advance(10.0)  # longer than the 5 s step timeout
        return ok({"voltage": 1.0, "current": 0.1})

    env.executor.answers["psu.measure"] = slow
    env.runner(p(MEASURE)).run()
    c = env.cases()["c#1"]
    assert c.classification == "timeout" and c.data["failure"]["code"] == "STEP_TIMEOUT"
    env = new_env()
    env.executor.answers["action.run"] = lambda c: ok({"status": "running"})
    action = "      - action.run: {name: flash_ecu, params: {image: firmware/fw-4.2.1.hex}}\n"
    env.runner(p(action)).run()
    assert "still running" in env.cases()["c#1"].data["failure"]["message"]


def test_an_execution_error_from_a_helper_is_a_step_error(env: Env) -> None:
    def boom(c: Command) -> ExecutionResult:
        raise ExecutionError(ExecCode.DEVICE_FAULT, "worker stuck")

    env.executor.answers["can.read"] = boom
    env.runner(p("      - can.expect: {bus: can0, id: 0x100, within: 100ms}")).run()
    c = env.cases()["c#1"]
    assert c.status == "error" and c.data["failure"]["code"] == "DEVICE_FAULT"


# ------------------------------------------------------------------ observation steps
def frames(*data: str) -> Answer:
    return lambda c: ok(
        {
            "frames": [{"id": 0x100, "data_hex": d, "ts": T0.timestamp() + 0.05} for d in data],
            "count_total": len(data),
        }
    )


def test_can_expect_with_a_data_pattern(env: Env) -> None:
    env.executor.answers["can.read"] = frames("01 02", "01 FF", "02 02")
    steps = (
        '      - can.expect: {bus: can0, id: 0x100, within: 200ms, data: "01 ??", min_count: 2}\n'
        '      - can.expect: {bus: can0, id: 0x100, within: 200ms, data: "03 ??"}\n'
    )
    env.runner(p(steps)).run()
    s = env.store.list_steps(RUN, 1)
    assert s[0].status == "ok" and s[0].data["count"] == 2 and s[0].data["latency_ms"] == 50.0
    assert s[1].status == "failed" and "got 0" in s[1].data["message"]
    assert env.executor.seen[1].params["ids"] == [0x100]


def test_can_expect_absent_and_read_failures(env: Env, new_env: Callable[[], Env]) -> None:
    env.executor.answers["can.read"] = frames()
    env.runner(p("      - can.expect_absent: {bus: can0, id: 0x7FF, during: 100ms}")).run()
    assert env.cases()["c#1"].status == "passed"
    env = new_env()
    env.executor.answers["can.read"] = lambda c: denied()
    env.runner(p("      - can.expect: {bus: can0, id: 0x100, within: 100ms}")).run()
    assert env.cases()["c#1"].classification == "policy_denied"


def test_serial_expect(env: Env, new_env: Callable[[], Env]) -> None:
    env.executor.answers["serial.read"] = lambda c: ok({"device_text": "boot\nBOOT fw=4.2.1\n"})
    steps = (
        "      - serial.expect:\n"
        '          {port: dut_console, pattern: "fw=4\\\\.2", within: 1s, save_as: s}\n'
        '      - assert: {var: s.match, eq: "fw=4.2"}\n'
        '      - serial.expect: {port: dut_console, pattern: "fw=4\\\\.2", within: 1s}\n'
        '      - serial.expect: {port: dut_console, pattern: "PANIC", within: 1s}\n'
    )
    env.runner(p(steps)).run()
    s = env.store.list_steps(RUN, 1)
    assert [x.status for x in s] == ["ok", "ok", "ok", "failed"]
    assert "no output matched 'PANIC'" in s[3].data["message"]
    env = new_env()
    env.executor.answers["serial.read"] = lambda c: fails()
    env.runner(p('      - serial.expect: {port: dut_console, pattern: "x", within: 1s}')).run()
    assert env.cases()["c#1"].status == "error"


def test_assert_edge_cases(env: Env, new_env: Callable[[], Env]) -> None:
    env.executor.answers["psu.measure"] = lambda c: ok({"voltage": None, "current": 0.2})
    steps = MEASURE + "      - assert: {var: m.voltage, gt: 1}\n"
    env.runner(p(steps)).run()
    assert env.cases()["c#1"].data["failure"]["code"] == "assert:missing"
    env = new_env()
    env.executor.answers["can.read"] = frames("01 02")
    steps = "      - can.expect: {bus: can0, id: 0x100, within: 100ms, save_as: hb}\n"
    steps += "      - assert: {var: hb.data, lt: 5}\n"  # a hex string is not < 5
    env.runner(p(steps)).run()
    failure = env.cases()["c#1"].data["failure"]
    assert failure["code"] == "assert:lt" and failure["observed"] == "01 02"


# ------------------------------------------------------------------ stop requests
def test_abort_skips_the_rest_and_bounds_the_teardown(env: Env) -> None:
    text = p(
        "      - wait: {duration: 30s}\n",
        teardown=(
            "  - relay.set: {device: relays, relay: K1, state: open}\n"
            "  - relay.set: {device: relays, relay: K2, state: open}"
        ),
    )
    text = text.replace(
        "teardown:", "  - id: d\n    steps:\n      - wait: {duration: 1ms}\nteardown:"
    )
    r = env.runner(text, teardown_timeout_s=1.0)

    def slow_teardown(c: Command) -> ExecutionResult:
        if c.params["state"] == "open":
            env.clock.advance(2.0)  # the first teardown step uses up the budget
        return ok()

    env.executor.answers["relay.set"] = slow_teardown
    threading.Timer(0.2, r.request_stop, args=("abort",)).start()
    out = r.run()
    r.request_stop("deadline")  # a second request keeps the first reason
    assert out.status is RunStatus.ABORTED and r.stop_reason == "abort"
    c = env.cases()
    assert c["c#1"].status == "aborted" and c["d#1"].status == "skipped"
    td = [s for s in env.store.list_steps(RUN) if s.case_idx == 3]
    assert [s.status for s in td] == ["ok", "skipped"]
    assert td[1].data["message"] == "skipped (teardown_timeout)"


def test_a_stop_during_setup(env: Env) -> None:
    r = env.runner(p(MEASURE, setup="  - wait: {duration: 30s}"))
    threading.Timer(0.1, r.request_stop, args=("deadline",)).start()
    out = r.run()
    assert out.status is RunStatus.DEADLINE_EXCEEDED
    assert env.cases()["setup"].status == "aborted"


def test_a_safe_state_skips_the_teardown(env: Env) -> None:
    r = env.runner(p("      - wait: {duration: 30s}\n"))
    threading.Timer(0.1, r.request_stop, args=("safe_state",)).start()
    out = r.run()
    assert out.status is RunStatus.ERROR and out.error_code == "safe_state"
    assert env.cases()["teardown"].status == "skipped"


# ------------------------------------------------------------------ captures (RUN-8)
CAPTURE = "capture:\n  can: [can0]\n  psu: [{device: psu1, channel: ch1, interval: 10ms}]"


def test_captures_per_attempt(env: Env) -> None:
    calls = iter([fails(), ok({"voltage": 1.0, "current": 0.1})])
    env.executor.answers["psu.measure"] = lambda c: next(calls)
    env.runner(p(MEASURE, extra=CAPTURE, case="    on_failure: {retry: 1}")).run()
    c = env.cases()["c#1"]
    base = f"runs/{RUN}/artifacts/c_1"
    assert c.data["artifacts"] == [
        f"{base}/attempt-{n}/{f}" for n in (1, 2) for f in ("can0.asc", "can0.blf", "psu1.ch1.csv")
    ]
    indexed = {a.path: a for a in env.store.list_artifacts(run_id=RUN)}
    for path in c.data["artifacts"]:
        assert indexed[path].sha256 == env.artifacts.sha256(path)
    csv = env.artifacts.read(f"{base}/attempt-1/psu1.ch1.csv").data.decode()
    assert csv.splitlines()[0] == "t_s,voltage_v,current_a,error"
    assert csv.splitlines()[1].endswith(",12.0000,0.2500,")


def test_capture_not_allowed_is_skipped_with_a_warning(env: Env) -> None:
    env.executor.capture_ok = False
    out = env.runner(p(MEASURE, extra=CAPTURE)).run()
    assert env.cases()["c#1"].data["artifacts"] == []
    assert len([w for w in out.warnings if "skipped" in w]) == 2  # can0 and psu1.ch1, once each


@pytest.mark.parametrize("where", ["start", "stop"])
def test_trace_failures_are_warnings(env: Env, where: str) -> None:
    env.executor.trace_error = where
    out = env.runner(p(MEASURE, extra="capture:\n  can: [can0]")).run()
    assert out.status is RunStatus.COMPLETED
    assert env.cases()["c#1"].data["artifacts"] == []
    assert any("trace not" in w for w in out.warnings)


def test_sample_errors_are_rows_and_unwritable_csvs_warnings(
    env: Env, new_env: Callable[[], Env], monkeypatch: pytest.MonkeyPatch
) -> None:
    env.executor.sample_error = True
    psu = "capture:\n  psu: [{device: psu1, channel: ch1, interval: 10ms}]"
    env.runner(p(MEASURE, extra=psu)).run()
    path = env.cases()["c#1"].data["artifacts"][0]
    assert env.artifacts.read(path).data.decode().splitlines()[1].endswith(",,,DRIVER_TIMEOUT")

    def broken(*a: Any, **k: Any) -> Any:
        raise OSError("disk full")

    env = new_env()
    monkeypatch.setattr(env.artifacts, "open_write", broken)
    out = env.runner(p(MEASURE, extra=psu)).run()
    assert env.cases()["c#1"].data["artifacts"] == []
    assert any("PSU samples not saved" in w for w in out.warnings)


# ------------------------------------------------------------------ persistence
def test_a_lost_step_row_is_a_warning(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(row: Any) -> None:
        raise StoreError("database is locked")

    monkeypatch.setattr(env.store, "add_step", broken)
    out = env.runner(p(MEASURE)).run()
    assert out.status is RunStatus.COMPLETED
    assert any("not stored (database is locked)" in w for w in out.warnings)


def test_slug() -> None:
    assert slug("startup[voltage=9.0]#2") == "startup_voltage_9.0_2"
    assert slug("c[mode=a/b]#1") == "c_mode_a_b_1"  # never a path separator


def test_a_runaway_expect_pattern_is_an_error_not_a_freeze(env: Env) -> None:
    """ADR-0022 (second audit): the plan's pattern is matched with a time budget."""
    env.executor.answers["serial.read"] = lambda c: ok({"device_text": "a" * 60 + "b"})
    steps = '      - serial.expect: {port: dut_console, pattern: "(a|aa)+$", within: 1s}\n'
    env.runner(p(steps)).run()
    step = env.store.list_steps(RUN, 1)[0]
    assert step.status == "error" and step.error_code == "DRIVER_PROTOCOL_ERROR"
    assert "simpler pattern" in step.data["message"]

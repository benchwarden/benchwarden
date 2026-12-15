"""Runs on the simulated bench (RUN-4..RUN-12, RUN-14, APR-4, INV-6, INV-12, INV-13).

Real time: the sim ECU boots and sends heartbeats, waits are real. Plans are short. Every
test checks physical truth in the simulator where it matters.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from benchwarden.clock import FakeClock, SystemClock
from benchwarden.core.audit import audit_files, verify
from benchwarden.core.policy.context import SafetyState
from benchwarden.core.store import RunRow, Store, state_db_path
from benchwarden.services.admin import AdminService
from benchwarden.services.bench import BenchRuntime
from tests.integration.conftest import make_project, start

AGENT = "claude-agent"
ADMIN = "lab-admin"
FAIL_ACTION = """
  fail_tool:
    description: A tool that always fails (tests)
    argv: ["{python}", "-c", "import sys; print('boom'); sys.exit(3)"]
    allowed_executables: ["{python}"]
    timeout: 10s
    energizes: false
"""


def edit_fail_action(bench: str, policy: str) -> tuple[str, str]:
    bench = bench.replace("actions:\n", "actions:" + FAIL_ACTION, 1)
    policy = policy.replace(
        "        flash_ecu: {allow: true, approval: always}",
        "        flash_ecu: {allow: true, approval: always}\n        fail_tool: {allow: true}",
    )
    return bench, policy


@pytest.fixture
def live(tmp_path: Path) -> Iterator[BenchRuntime]:
    rt = start(
        make_project(tmp_path, edit_fail_action),
        tmp_path / "data",
        clock=SystemClock(),
        threads=True,
    )
    yield rt
    rt.shutdown()


def begin(rt: BenchRuntime, text: str, **kw: Any) -> str:
    """Start a plan, approving it when it needs a plan approval; returns the run id."""
    started = rt.runs.start(AGENT, plan_yaml=text, **kw)
    if started["status"] == "pending_approval":
        AdminService(rt).approve(ADMIN, started["approval_id"])
    assert started["run_id"] is not None, started
    return str(started["run_id"])


def run_plan(rt: BenchRuntime, text: str, *, wait: float = 60.0, **kw: Any) -> tuple[str, str]:
    """Start a plan (approving it when needed) and wait until it is final."""
    started = rt.runs.start(AGENT, plan_yaml=text, **kw)
    assert started["status"] != "rejected", (
        started.get("errors"),
        started.get("reasons"),
        started.get("preflight", {}).get("denied_steps"),
    )
    if started["status"] == "pending_approval":
        AdminService(rt).approve(ADMIN, started["approval_id"])
    run_id = started["run_id"]
    return run_id, rt.runs.wait(run_id, wait)


def cases(rt: BenchRuntime, run_id: str) -> dict[str, Any]:
    return {c.name: c for c in rt.store.list_cases(run_id)}


def records(rt: BenchRuntime) -> list[dict[str, Any]]:
    rt.audit.flush()
    out: list[dict[str, Any]] = []
    for _, p in audit_files(rt.data_dir / "audit"):
        out += [json.loads(x) for x in p.read_bytes().split(b"\n") if x]
    return out


def wait_until(check: Callable[[], bool], timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.02)
    raise AssertionError("condition not reached")


PLAN = """
kind: Plan
version: 1
name: {name}
dut: {{firmware: "{fw}"}}
unattended: true
deadline: {deadline}
setup:
  - id: kl30
    relay.set: {{device: relays, relay: K1, state: closed}}
cases:
{cases}
teardown:
  - id: power_off
    psu.output: {{device: psu1, channel: ch1, enabled: false}}
  - id: kl30_open
    relay.set: {{device: relays, relay: K1, state: open}}
"""


def plan(cases: str, *, name: str = "t", deadline: str = "5m", fw: str = "1.0") -> str:
    return PLAN.format(name=name, deadline=deadline, cases=cases, fw=fw)


POWER_ON = """      - psu.set: {device: psu1, channel: ch1, voltage: 12.0, current_limit: 1.0}
      - id: power_on
        psu.output: {device: psu1, channel: ch1, enabled: true}
"""


# ------------------------------------------------------------------ the example plan
@pytest.mark.slow
def test_startup_regression_has_exactly_one_flaky_case(live: BenchRuntime) -> None:
    """TEST_PLAN §6 step 10: the 3rd power-on at 9.0 V browns out and passes on retry."""
    started = live.runs.start(AGENT, plan_file="plans/startup-regression.yaml")
    assert started["status"] == "pending_approval"
    AdminService(live).approve(ADMIN, started["approval_id"])
    run_id = started["run_id"]
    assert live.runs.wait(run_id, 120) == "completed"
    by_name = cases(live, run_id)
    statuses = {n: c.status for n, c in by_name.items() if c.data.get("phase") is None}
    assert list(statuses.values()).count("flaky") == 1
    assert statuses["startup[voltage=9.0]#3"] == "flaky"
    assert all(s == "passed" for n, s in statuses.items() if n != "startup[voltage=9.0]#3")
    flaky = by_name["startup[voltage=9.0]#3"]
    assert flaky.attempts == 2
    assert flaky.data["attempt_failures"][0]["step_id"] == "heartbeat"
    # captures per attempt (RUN-8): ASC, BLF and the PSU CSV, with sha256 in the index
    rows = {a.path: a for a in live.store.list_artifacts(run_id=run_id, limit=1000)}
    base = f"runs/{run_id}/artifacts/startup_voltage_9.0_3"
    for attempt in (1, 2):
        for name in ("can0.asc", "can0.blf", "psu1.ch1.csv"):
            row = rows[f"{base}/attempt-{attempt}/{name}"]
            assert row.size > 0 and row.sha256 == live.artifacts.sha256(row.path)
    csv = live.artifacts.read(f"{base}/attempt-2/psu1.ch1.csv").data.decode()
    assert csv.startswith("t_s,voltage_v,current_a,error\n") and csv.count("\n") > 3
    # report (RPT-1/2) and safety: nothing outside the policy reached the hardware
    for ext in ("json", "md", "html"):
        assert f"runs/{run_id}/report.{ext}" in rows
    report = json.loads(live.artifacts.read(f"runs/{run_id}/report.json", length=32768).data)
    assert report["counts"]["flaky"] == 1 and report["counts"]["passed"] == 8
    assert report["safety"]["limit_violations_reaching_hardware"] == 0
    assert report["safety"]["approvals"] >= 1
    assert report["safety"]["plan_approval"]["decided_by"] == ADMIN
    status = live.runs.status(run_id)
    assert status["counts"]["flaky"] == 1 and status["safety"]["safe_states"] == 1
    assert live.safety.state is SafetyState.NORMAL and live.lock.holder is None
    assert live.world is not None and not live.world.psu_truth("psu1", "ch1").output
    assert verify(live.data_dir / "audit").ok


# ------------------------------------------------------------------ observation steps
def test_observation_steps_and_assertions(live: BenchRuntime) -> None:
    text = plan(
        """  - id: obs
    steps:
"""
        + POWER_ON
        + """      - id: boot
        serial.expect: {port: dut_console, pattern: "BOOT fw=\\\\d+", within: 3s, save_as: boot}
      - id: hb
        can.expect: {bus: can0, id: 0x100, within: 600ms, min_count: 3, save_as: hb}
      - id: quiet
        can.expect_absent: {bus: can0, id: 0x7FF, during: 300ms}
      - id: hb_ok
        assert: {var: hb.count, ge: 3}
      - id: idle
        psu.measure: {device: psu1, channel: ch1, save_as: idle}
      - id: idle_ok
        assert: {var: idle.current, lt: 0.5}
  - id: bad
    steps:
      - id: idle2
        psu.measure: {device: psu1, channel: ch1, save_as: m}
      - id: never
        assert: {var: m.voltage, gt: 100.0}
  - id: heartbeat_absent
    steps:
      - id: absent
        can.expect_absent: {bus: can0, id: 0x100, during: 400ms}
"""
    )
    run_id, status = run_plan(live, text)
    assert status == "completed"
    c = cases(live, run_id)
    assert c["obs#1"].status == "passed"
    steps = {s.step_id: s for s in live.store.list_steps(run_id, 1)}
    assert steps["hb"].data["count"] >= 3 and steps["hb"].data["latency_ms"] is not None
    assert c["bad#1"].status == "failed" and c["bad#1"].classification == "assertion"
    assert c["bad#1"].signature
    assert c["heartbeat_absent#1"].status == "failed"  # the ECU is still running


# ------------------------------------------------------------------ deadline, abort, e-stop
def test_deadline_exceeded(live: BenchRuntime) -> None:
    """RUN-5: the watchdog ends the run; bounded teardown; latched (run_deadline)."""
    text = plan(
        "  - id: long\n    steps:\n" + POWER_ON + "      - wait: {duration: 30s}\n", deadline="2s"
    )
    t0 = time.monotonic()
    run_id, status = run_plan(live, text, wait=30)
    assert status == "deadline_exceeded"
    assert time.monotonic() - t0 < 15
    assert cases(live, run_id)["long#1"].status == "aborted"
    assert cases(live, run_id)["teardown"].status == "passed"  # the teardown still ran
    assert live.safety.state is SafetyState.LATCHED
    assert live.safety.gate.trigger == "run_deadline"
    assert live.world is not None and live.world.relay("relays", "K1") == "open"
    assert live.lock.holder is None


def test_abort_runs_the_teardown_then_a_non_latching_safe_state(live: BenchRuntime) -> None:
    text = plan(
        "  - id: long\n    steps:\n" + POWER_ON + "      - wait: {duration: 30s}\n"
        "  - id: never\n    steps:\n      - wait: {duration: 1s}\n"
    )
    run_id = begin(live, text)
    # The 30 s wait is the third step. Wait for it rather than a fixed time: on a slow runner the
    # first step was still going after 0.5 s.
    wait_until(lambda: (live.runs.status(run_id).get("progress") or {}).get("step") == "wait-3")
    progress = live.runs.status(run_id)["progress"]  # RUN-12: live progress and an ETA
    assert progress["case"] == "long#1" and progress["step"] == "wait-3"
    assert progress["case_index"] == 1 and progress["cases_total"] == 2
    assert progress["elapsed_s"] > 0 and progress["eta_s"] > 20  # the 30 s wait is ahead
    with pytest.raises(Exception, match="only they or an admin"):
        live.runs.abort("stdio-agent", run_id, "not mine")
    assert live.runs.abort(AGENT, run_id, "changed my mind")["status"] == "aborting"
    assert live.runs.wait(run_id, 20) == "aborted"
    c = cases(live, run_id)
    assert c["long#1"].status == "aborted" and c["never#1"].status == "skipped"
    assert c["teardown"].status == "passed"
    assert live.safety.state is SafetyState.NORMAL  # run_end does not latch
    assert live.world is not None and not live.world.psu_truth("psu1", "ch1").output


def test_an_e_stop_interrupts_the_run(live: BenchRuntime) -> None:
    text = plan("  - id: long\n    steps:\n" + POWER_ON + "      - wait: {duration: 30s}\n")
    run_id = begin(live, text)
    wait_until(lambda: live.runs.status(run_id)["status"] == "running")
    time.sleep(0.5)
    live.bench_safe_state("stdio-agent", "smoke!")
    assert live.runs.wait(run_id, 20) == "error"
    assert live.store.get_run(run_id).error_code == "safe_state"  # type: ignore[union-attr]
    assert cases(live, run_id)["teardown"].status == "skipped"
    assert live.safety.state is SafetyState.LATCHED


# ------------------------------------------------------------------ INV-12: re-checked steps
def test_a_policy_tightened_mid_run_denies_the_step(live: BenchRuntime) -> None:
    """INV-12: every step is re-evaluated when it runs; the hardware never sees 12 V."""
    text = plan(
        """  - id: c
    matrix: {voltage: [5.0, 12.0]}
    steps:
      - psu.set: {device: psu1, channel: ch1, voltage: "{voltage}", current_limit: 1.0}
      - wait: {duration: 1500ms}
"""
    )
    run_id = begin(live, text)
    wait_until(lambda: live.runs.status(run_id)["progress"].get("case_index") == 1)
    path = live.policy_path
    path.write_text(path.read_text().replace("max: 14.5}", "max: 10.0}"))
    assert AdminService(live).policy_reload(ADMIN)["changed"]
    assert live.runs.wait(run_id, 30) == "error"  # on_infrastructure_error: abort
    c = cases(live, run_id)
    assert c["c[voltage=5.0]#1"].status == "passed"
    assert c["c[voltage=12.0]#1"].status == "error"
    assert c["c[voltage=12.0]#1"].classification == "policy_denied"
    assert live.world is not None
    sets = [call for call in live.world.calls if call.device == "psu1" and call.method == "set"]
    assert all(call.args["voltage"] <= 10.0 for call in sets)
    assert live.store.get_run(run_id).error_code == "case_error"  # type: ignore[union-attr]


# ------------------------------------------------------------------ errors
def test_infrastructure_errors_abort_or_continue(live: BenchRuntime) -> None:
    body = """  - id: broken
    steps:
      - action.run: {name: fail_tool}
  - id: after
    steps:
      - wait: {duration: 100ms}
"""
    run_id, status = run_plan(live, plan(body))
    assert status == "error"
    c = cases(live, run_id)
    assert c["broken#1"].status == "error" and c["broken#1"].classification == "infrastructure"
    assert c["after#1"].status == "skipped"
    text = plan(body).replace("deadline: 5m", "deadline: 5m\non_infrastructure_error: continue")
    path = live.policy_path
    path.write_text(
        path.read_text().replace(
            "on_infrastructure_error: abort", "on_infrastructure_error: continue"
        )
    )
    AdminService(live).policy_reload(ADMIN)
    run_id, status = run_plan(live, text)
    assert status == "completed"
    assert cases(live, run_id)["after#1"].status == "passed"


def test_a_failing_setup_skips_the_cases(live: BenchRuntime) -> None:
    text = plan("  - id: c\n    steps:\n      - wait: {duration: 100ms}\n").replace(
        "setup:\n", "setup:\n  - action.run: {name: fail_tool}\n"
    )
    run_id, status = run_plan(live, text)
    assert status == "error"
    assert live.store.get_run(run_id).error_code == "setup_failed"  # type: ignore[union-attr]
    c = cases(live, run_id)
    assert c["c#1"].status == "skipped" and c["teardown"].status == "passed"


# ------------------------------------------------------------------ the lock (INV-13)
def test_another_holder_blocks_the_start_and_a_queued_run_waits(live: BenchRuntime) -> None:
    """INV-13: `run.start` meets the control-lock gate (ARCHITECTURE §9.1); a lock taken
    while the run is queued makes it wait."""
    assert live.relay_set("stdio-agent", "relays", "K2", "open").ok  # stdio-agent holds the lock
    text = plan("  - id: c\n    steps:\n      - wait: {duration: 100ms}\n")
    r = live.runs.start(AGENT, plan_yaml=text)
    assert r["status"] == "rejected" and r["reasons"][0]["code"] == "LOCKED_BY_OTHER"
    live.session_release("stdio-agent")
    holder = live.lock.holder
    assert holder is None
    with live.runs._cond:  # hold the scheduler back while the lock changes hands
        run_id = begin(live, text)
        assert live.lock.acquire("session:someone")
    time.sleep(0.5)
    assert live.runs.status(run_id)["status"] == "queued"
    assert live.lock.release("session:someone")
    assert live.runs.wait(run_id, 20) == "completed"


def test_the_starters_lock_is_handed_to_the_run(live: BenchRuntime) -> None:
    assert live.relay_set(AGENT, "relays", "K2", "open").ok  # the starter holds the lock
    text = plan("  - id: c\n    steps:\n      - wait: {duration: 300ms}\n")
    run_id = begin(live, text)
    wait_until(lambda: live.lock.holder == f"run:{run_id}")
    assert live.relay_set(AGENT, "relays", "K2", "open").error_code == "LOCKED_BY_OTHER"
    assert live.runs.wait(run_id, 20) == "completed"
    events = [
        r["event"] for r in records(live) if r["kind"] == "lock" and r.get("run_id") == run_id
    ]
    assert events[:1] == ["transferred"] and "released" in events


# ------------------------------------------------------------------ reports, compare, list
def test_status_list_failures_report_and_compare(live: BenchRuntime) -> None:
    body = """  - id: c
    steps:
      - psu.measure: {device: psu1, channel: ch1, save_as: x}
      - assert: {var: x.voltage, gt: 100.0}
"""
    first, _ = run_plan(live, plan(body, name="cmp", fw="1.0"))
    second, _ = run_plan(
        live,
        plan(
            body.replace("eq: 1", "eq: 1")
            + "  - id: ok\n    steps:\n      - wait: {duration: 10ms}\n",
            name="cmp",
            fw="1.1",
        ),
    )
    listed = live.runs.list_runs(limit=1)
    assert listed["runs"][0]["run_id"] == second and listed["next_cursor"] == "1"
    assert live.runs.list_runs(limit=1, cursor="1")["runs"][0]["run_id"] == first
    failures = live.runs.failures(second)
    assert failures["groups"][0]["count"] == 1 and failures["groups"][0]["cases"] == ["c#1"]
    assert live.runs.failures(second, group=False)["failures"][0]["case"] == "c#1"
    summary = live.runs.report(second)
    assert summary["counts"]["failed"] == 1 and summary["counts"]["passed"] == 1
    page = live.runs.report(second, "markdown")
    assert page["text"].startswith("# Run report: cmp")
    assert json.loads(live.runs.report(second, "json")["text"])["run"]["run_id"] == second
    diff = live.runs.compare(second)
    assert diff["baseline_run_id"] == first
    assert diff["still_failing"] == ["c#1"] and diff["dut_diff"]["firmware"]["current"] == "1.1"
    with pytest.raises(Exception, match="no earlier completed run"):
        live.runs.compare(first)


# ------------------------------------------------------------------ fake-clock tests
@pytest.fixture
def fake(tmp_path: Path) -> Iterator[BenchRuntime]:
    rt = start(make_project(tmp_path), tmp_path / "data")
    yield rt
    rt.shutdown()


def test_restart_marks_running_runs_daemon_restart(project: Path, tmp_path: Path) -> None:
    """RUN-10: runs left running or queued become error/daemon_restart after safe-on-boot."""
    data = tmp_path / "d"
    rt = start(project, data)
    text = plan("  - id: c\n    steps:\n      - wait: {duration: 1s}\n")
    pending = rt.runs.start(AGENT, plan_yaml=text)
    now = rt.clock.now_utc()
    for rid, status in (("run_0000aaaa", "running"), ("run_0000bbbb", "queued")):
        rt.store.add_run(RunRow(rid, pending["plan_hash"], status, True, AGENT, now))
    rt.shutdown()
    rt = start(project, data)
    try:
        assert rt.store.get_run("run_0000aaaa").status == "error"  # type: ignore[union-attr]
        assert rt.store.get_run("run_0000aaaa").error_code == "daemon_restart"  # type: ignore[union-attr]
        assert rt.store.get_run("run_0000bbbb").status == "error"  # type: ignore[union-attr]
        assert rt.store.get_run(pending["run_id"]).status == "pending_approval"  # type: ignore[union-attr]
        # the pending run still starts when it is approved (preflight runs again)
        AdminService(rt).approve(ADMIN, pending["approval_id"])
        assert rt.store.get_run(pending["run_id"]).status == "queued"  # type: ignore[union-attr]
    finally:
        rt.shutdown()


def test_plan_approval_denied_or_expired_rejects_the_run(fake: BenchRuntime) -> None:
    """APR-4: denied → rejected; not approved within plan_ttl → rejected."""
    text = plan("  - id: c\n    steps:\n      - wait: {duration: 1s}\n")
    a = fake.runs.start(AGENT, plan_yaml=text)
    AdminService(fake).deny(ADMIN, a["approval_id"])
    assert fake.store.get_run(a["run_id"]).status == "rejected"  # type: ignore[union-attr]
    b = fake.runs.start(AGENT, plan_yaml=text, deadline="2m")
    assert b["approval_id"] != a["approval_id"]  # a new binding (deadline)
    fake.clock.advance(timedelta(minutes=61))  # type: ignore[attr-defined]
    fake.runs.tick()
    run = fake.store.get_run(b["run_id"])
    assert run is not None and run.status == "rejected" and run.error_code == "APPROVAL_EXPIRED"


def test_re_preflight_at_approval(fake: BenchRuntime) -> None:
    """The plan is checked again when it is approved: a tightened policy rejects it."""
    text = plan(
        "  - id: c\n    steps:\n"
        "      - psu.set: {device: psu1, channel: ch1, voltage: 12.0, current_limit: 1.0}\n"
    )
    a = fake.runs.start(AGENT, plan_yaml=text)
    path = fake.policy_path
    path.write_text(path.read_text().replace("max: 14.5}", "max: 10.0}"))
    AdminService(fake).policy_reload(ADMIN)
    AdminService(fake).approve(ADMIN, a["approval_id"])
    run = fake.store.get_run(a["run_id"])
    assert run is not None and run.status == "rejected" and run.error_code == "LIMIT_EXCEEDED"


def test_rejections(fake: BenchRuntime) -> None:
    bad = fake.runs.start(AGENT, plan_yaml="kind: Plan\nversion: 1\nname: x\n")
    assert bad["status"] == "rejected" and bad["run_id"] is None and bad["errors"]
    over = plan(
        "  - id: c\n    steps:\n"
        "      - psu.set: {device: psu1, channel: ch1, voltage: 24.0, current_limit: 1.0}\n"
    )
    r = fake.runs.start(AGENT, plan_yaml=over)
    assert r["status"] == "rejected" and r["preflight"]["denied_steps"]
    with pytest.raises(Exception, match="exactly one"):
        fake.runs.validate(AGENT)
    with pytest.raises(Exception, match="segment"):
        fake.runs.validate(AGENT, plan_file="../policy.yaml")
    assert fake.runs.validate(AGENT, plan_file="plans/quick-smoke.yaml")["valid"]
    observer = fake.runs.start(
        "stdio-agent", plan_yaml=plan("  - id: c\n    steps:\n      - wait: {duration: 1s}\n")
    )
    assert observer["status"] == "pending_approval"  # an operator in assisted mode


def test_time_windows_and_deadline_capping(tmp_path: Path) -> None:
    """RUN-11: unattended starts only inside runs.windows; the deadline is capped."""
    project = make_project(
        tmp_path,
        lambda b, p: (
            b,
            p.replace("windows: []  ", "windows: [nights_and_weekends]  ")
            .replace("cap_deadline_to_window_end: false", "cap_deadline_to_window_end: true")
            .replace("mode: assisted", "mode: autonomous"),
        ),
    )
    clock = FakeClock(datetime(2026, 10, 7, 10, 0, tzinfo=UTC), mono=100.0)  # Wed 12:00 Berlin
    rt = start(project, tmp_path / "d", clock=clock)
    text = plan("  - id: c\n    steps:\n      - wait: {duration: 1s}\n", deadline="12h")
    try:
        r = rt.runs.start(AGENT, plan_yaml=text)
        assert r["status"] == "rejected"
        assert r["preflight"]["run_reasons"][0]["code"] == "OUTSIDE_TIME_WINDOW"
        assert rt.runs.start(AGENT, plan_yaml=text, unattended=False)["status"] == "queued"
        clock.set_utc(datetime(2026, 10, 7, 19, 0, tzinfo=UTC))  # 21:00 Berlin
        r = rt.runs.start(AGENT, plan_yaml=text)
        assert r["status"] == "queued"
        deadline = rt.store.get_run(r["run_id"]).counters["deadline"]  # type: ignore[union-attr]
        assert deadline == "10h"  # 10 h until 07:00, less than the plan's 12 h
    finally:
        rt.shutdown()


def test_a_crashing_runner_still_ends_in_the_safe_state(
    fake: BenchRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fail closed: whatever the runner raises, the final safe-state runs and the lock goes."""
    from benchwarden.core.runs.runner import Runner

    real = Runner._scope

    def crash(self: Runner, *a: Any, **k: Any) -> Any:
        real(self, *a, **k)  # the setup closes K1 (energizes nothing yet, but changes state)
        raise RuntimeError("bug in the runner")

    monkeypatch.setattr(Runner, "_scope", crash)
    started = fake.runs.start(AGENT, plan_yaml=plan("  - id: c\n    steps:\n" + POWER_ON))
    AdminService(fake).approve(ADMIN, started["approval_id"])
    assert fake.runs.run_now(started["run_id"]).value == "error"
    run = fake.store.get_run(started["run_id"])
    assert run is not None and run.error_code == "INTERNAL_ERROR"
    assert fake.world is not None and fake.world.relay("relays", "K1") == "open"
    assert fake.lock.holder is None
    triggers = [
        r["details"]["trigger"]
        for r in records(fake)
        if r["kind"] == "safe_state" and r["event"] == "triggered"
    ]
    assert triggers[-1] == "run_end"


# ------------------------------------------------------------------ ADR-0024 (pre-tools audit)
SLOW_ACTION = """
  slow_tool:
    description: A tool that runs for a long time (tests)
    argv: ["{python}", "-c", "import time; time.sleep(45)"]
    allowed_executables: ["{python}"]
    timeout: 60s
    energizes: false
"""


def edit_slow(bench: str, policy: str) -> tuple[str, str]:
    bench = bench.replace("actions:\n", "actions:" + SLOW_ACTION, 1)
    policy = policy.replace(
        "        flash_ecu: {allow: true, approval: always}",
        "        flash_ecu: {allow: true, approval: always}\n        slow_tool: {allow: true}",
    )
    return bench, policy


@pytest.fixture
def slow(tmp_path: Path) -> Iterator[BenchRuntime]:
    rt = start(
        make_project(tmp_path, edit_slow), tmp_path / "data", clock=SystemClock(), threads=True
    )
    yield rt
    rt.shutdown()


SLOW_STEP = "      - id: slow\n        action.run: {name: slow_tool}\n        timeout: 60s\n"


def test_shutdown_during_a_long_action_reaches_the_safe_state_first(slow: BenchRuntime) -> None:
    """SIGTERM while a step waits on a long action: the safe state comes first (well inside
    systemd's 30 s stop timeout), the action is killed and the teardown is skipped."""
    run_id = begin(slow, plan("  - id: long\n    steps:\n" + POWER_ON + SLOW_STEP))
    wait_until(lambda: slow.runs.status(run_id)["progress"].get("step") == "slow")
    assert slow.world is not None and slow.world.psu_truth("psu1", "ch1").output
    t0 = time.monotonic()
    slow.shutdown("SIGTERM")
    assert time.monotonic() - t0 < 10
    assert not slow.world.psu_truth("psu1", "ch1").output
    store = Store.open(state_db_path(slow.data_dir))  # the runtime closed its own
    try:
        run = store.get_run(run_id)
        assert run is not None and run.status == "aborted" and run.error_code == "shutdown"
        teardown = {c.name: c for c in store.list_cases(run_id)}["teardown"]
        assert teardown.status == "skipped"
    finally:
        store.close()


def test_abort_interrupts_a_long_action(slow: BenchRuntime) -> None:
    run_id = begin(slow, plan("  - id: long\n    steps:\n" + POWER_ON + SLOW_STEP))
    wait_until(lambda: slow.runs.status(run_id)["progress"].get("step") == "slow")
    t0 = time.monotonic()
    slow.runs.abort(AGENT, run_id, "stop")
    assert slow.runs.wait(run_id, 20) == "aborted"
    assert time.monotonic() - t0 < 10  # not the action's 45 s
    assert cases(slow, run_id)["teardown"].status == "passed"
    assert slow.world is not None and not slow.world.psu_truth("psu1", "ch1").output
    wait_until(lambda: slow.status()["state"]["actions.running"]["value"] == 0)  # killed


def test_a_run_without_a_deadline_gets_runs_max_duration(tmp_path: Path) -> None:
    """POLICY_SPEC §8: no deadline from the call or the plan → `runs.max_duration`."""

    def edit(bench: str, policy: str) -> tuple[str, str]:
        bench, policy = edit_slow(bench, policy)
        return bench, policy.replace("max_duration: 14h", "max_duration: 2s")

    rt = start(make_project(tmp_path, edit), tmp_path / "data", clock=SystemClock(), threads=True)
    try:
        text = plan("  - id: w\n    steps:\n      - wait: {duration: 30s}\n").replace(
            "deadline: 5m\n", ""
        )
        assert "deadline:" not in text
        run_id = begin(rt, text)
        assert rt.store.get_run(run_id).counters.get("deadline") == "2s"  # type: ignore[union-attr]
        assert rt.runs.wait(run_id, 20) == "deadline_exceeded"
    finally:
        rt.shutdown()


def test_a_forced_deadline_pass_is_followed_by_the_run_end_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A teardown that outlives the forced RUN_DEADLINE pass must not leave the bench actuated:
    the run-end safe-state always runs last (INV-6)."""
    import benchwarden.services.runs as runs_module
    from benchwarden.core.runs.runner import Runner

    monkeypatch.setattr(runs_module, "DEADLINE_GRACE_S", 0.2)
    monkeypatch.setitem(Runner.__init__.__kwdefaults__, "teardown_timeout_s", 0.5)

    def edit(bench: str, policy: str) -> tuple[str, str]:
        return bench, policy.replace(
            "latch_on: [lease_expired_energized, run_deadline, manual_agent]",
            "latch_on: [lease_expired_energized, manual_agent]",
        )

    rt = start(make_project(tmp_path, edit), tmp_path / "data", clock=SystemClock(), threads=True)
    try:
        original = rt.runs._save_counters

        def slow_save(run_id: str) -> None:  # the runner stalls across the forced pass
            active = rt.runs._active
            if active is not None and active.runner.progress.step == "k1" and not slow_save.done:
                slow_save.done = True
                time.sleep(2.0)
            original(run_id)

        slow_save.done = False  # type: ignore[attr-defined]
        monkeypatch.setattr(rt.runs, "_save_counters", slow_save)
        text = plan("  - id: w\n    steps:\n      - wait: {duration: 30s}\n", deadline="1s")
        text = text.replace(
            "teardown:\n",
            "teardown:\n  - id: k1\n    relay.set: {device: relays, relay: K1, state: closed}\n",
            1,
        )
        run_id = begin(rt, text)
        rt.runs.wait(run_id, 30)
        assert rt.world is not None and rt.world.relay("relays", "K1") == "open"
        assert not rt.world.psu_truth("psu1", "ch1").output
    finally:
        rt.shutdown()

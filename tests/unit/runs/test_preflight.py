"""Preflight (RUN-3, RUN-14, POLICY_SPEC §7.3/§7.5): the projected-state walk from the safe
state, per-step decisions, approvals needed, estimates."""

from __future__ import annotations

from datetime import UTC, datetime

from benchwarden.core.policy import Principal
from benchwarden.core.runs.expand import expand
from benchwarden.core.runs.preflight import preflight
from tests.sim_project import policy_from, sim_policy_data
from tests.unit.runs.helpers import (
    OPERATOR,
    SMALL,
    STARTUP,
    autonomous,
    clock,
    compiled,
    plan,
)


def run(text: str, policy: object = None, **kw: object) -> object:
    e = expand(plan(text))
    return preflight(
        e,
        policy or compiled(),
        kw.pop("who", OPERATOR),
        clock(),
        unattended=kw.pop("unattended", True),
        **kw,
    )  # type: ignore[arg-type]


def test_the_example_plan_needs_a_plan_approval_in_assisted_mode() -> None:
    """TEST_PLAN §6 step 9: valid, 9 instances, approval needed (assisted + the flash step)."""
    r = run(STARTUP, deadline="2h")
    d = r.to_dict()
    assert d["valid"] is True and d["expanded"]["cases"] == 9
    assert r.needs_approval and r.run_decision == "approval_required"
    assert [a["step_ref"] for a in d["approvals_needed"]] == ["setup/flash"]
    assert {x["rule_id"] for x in d["run_reasons"]} == {
        "mode",
        "devices.actions.action.run.actions.flash_ecu.approval",
    }
    assert d["denied_steps"] == [] and d["errors"] == []
    assert 30 < d["estimated_duration_s"] < 60
    assert d["max_duration_s"] > d["estimated_duration_s"]
    assert 0 < d["energized_estimate_s"] < d["estimated_duration_s"]


def test_autonomous_without_approval_steps_needs_no_approval() -> None:
    r = run(SMALL, autonomous(approval="auto"))
    assert r.valid and not r.needs_approval and r.run_decision == "allow"


def test_autonomous_with_an_approval_step_needs_plan_approval() -> None:
    """RUN-14: what needs a human is covered by the plan approval, never asked mid-run."""
    r = run(STARTUP, autonomous(approval="auto"))
    assert r.valid and r.needs_approval
    assert r.approval_rules == ("devices.actions.action.run.actions.flash_ecu.approval",)


def test_a_step_over_the_limit_is_denied_and_the_plan_invalid() -> None:
    text = SMALL.replace("voltage: [9.0, 12.0]", "voltage: [9.0, 24.0]")
    r = run(text)
    assert not r.valid
    denied = r.to_dict()["denied_steps"]
    assert len(denied) == 4  # the four 24 V instances
    assert denied[0]["reasons"][0]["code"] == "LIMIT_EXCEEDED"
    assert denied[0]["step_ref"].startswith("c[voltage=24.0")


def test_the_walk_projects_state_through_interlocks() -> None:
    """K4 closed after the output was switched on is an interlock denial in the walk."""
    text = """
    kind: Plan
    version: 1
    name: short
    cases:
      - id: c
        steps:
          - relay.set: {device: relays, relay: K1, state: closed}
          - psu.set: {device: psu1, channel: ch1, voltage: 12.0, current_limit: 1.0}
          - psu.output: {device: psu1, channel: ch1, enabled: true}
          - relay.set: {device: relays, relay: K4, state: closed}
    """
    r = run(text, unattended=False)
    assert [d["reasons"][0]["code"] for d in r.denied_steps] == ["INTERLOCK"]


def test_recover_steps_and_teardown_are_checked() -> None:
    text = STARTUP.replace(
        "        - wait: {duration: 2s}",
        "        - wait: {duration: 2s}\n"
        "        - psu.set: {device: psu1, channel: ch1, voltage: 30.0, current_limit: 1.0}",
    )
    r = run(text)
    assert not r.valid
    assert all("/recover/" in d["step_ref"] for d in r.denied_steps)


def test_observation_steps_and_captures_are_checked_as_reads() -> None:
    data = sim_policy_data()
    del data["devices"]["can0"]["can.read"]
    r = run(STARTUP, compiled(policy_from(data)))
    refs = {d["step_ref"] for d in r.denied_steps}
    assert "capture/can/can0" in refs
    assert any(ref.endswith("/heartbeat") for ref in refs)
    assert r.denied_steps[0]["reasons"][0]["code"] == "NOT_ALLOWED"


def test_serial_expect_is_a_serial_read() -> None:
    text = (STARTUP.split("teardown:")[0]).replace(
        "      - id: settle",
        '      - serial.expect: {port: dut_console, pattern: "BOOT", within: 1s}\n'
        "      - id: settle",
    )
    data = sim_policy_data()
    data["devices"]["dut_console"].pop("serial.read")
    r = run(text, compiled(policy_from(data)))
    assert any(d["op"] == "serial.read" for d in r.denied_steps)


def test_observe_mode_and_unattended_deny_reject_the_run() -> None:
    data = sim_policy_data()
    data["mode"] = "observe"
    r = run(SMALL, compiled(policy_from(data)))
    assert not r.valid and r.run_decision == "deny"
    assert r.run_reasons[0]["code"] == "MODE_FORBIDS"
    r = run(SMALL, autonomous(unattended="deny"))
    assert not r.valid and r.run_reasons[0]["code"] == "UNATTENDED_FORBIDDEN"


def test_a_deadline_above_the_policy_maximum() -> None:
    r = run(SMALL, deadline="20h")
    assert not r.valid and r.run_reasons[0]["code"] == "LIMIT_EXCEEDED"


def test_time_windows_at_the_planned_start() -> None:
    policy = autonomous(windows=["nights_and_weekends"])
    noon = datetime(2026, 10, 7, 10, 0, tzinfo=UTC)  # Wednesday, 12:00 Berlin
    evening = datetime(2026, 10, 7, 19, 0, tzinfo=UTC)  # 21:00 Berlin
    assert run(SMALL, policy, at=noon).run_reasons[0]["code"] == "OUTSIDE_TIME_WINDOW"
    assert run(SMALL, policy, at=evening).valid
    assert run(SMALL, policy, at=noon, unattended=False).valid  # attended runs ignore windows


def test_rate_and_deadline_warnings() -> None:
    steps = "\n".join(
        "      - psu.set: {device: psu1, channel: ch1, voltage: 5.0, current_limit: 1.0}"
        for _ in range(70)
    )
    text = f"""
kind: Plan
version: 1
name: busy
deadline: 1s
cases:
  - id: c
    steps:
{steps}
"""
    r = run(text, unattended=False, deadline="1s")
    assert any("RATE_LIMITED" in w for w in r.warnings)
    assert any("deadline" in w for w in r.warnings)


def test_an_observer_cannot_start_runs() -> None:
    r = run(SMALL, who=Principal("watcher", "agent", "observer"))
    assert not r.valid

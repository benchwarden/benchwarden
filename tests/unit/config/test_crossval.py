"""Cross-validation (CFG-3, POLICY_SPEC §9): one or more invalid fixtures per rule, plus units."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from benchwarden.config.bench import Bench, FileParam, IntParam, StringParam
from benchwarden.config.crossval import (
    Context,
    _param_problem,
    cross_validate,
    state_key_type,
    validate_files,
)
from benchwarden.config.issues import ConfigIssue
from benchwarden.config.loader import load_profiles, load_text
from benchwarden.config.plan import Plan
from benchwarden.config.policy import Policy

ROOT = Path(__file__).resolve().parents[3]
FIXTURES = ROOT / "tests" / "fixtures" / "config" / "invalid"
SIM = ROOT / "examples" / "sim-bench"
BENCH_TEXT = (SIM / "bench.yaml").read_text(encoding="utf-8")
POLICY_TEXT = (SIM / "policy.yaml").read_text(encoding="utf-8")
SMOKE_TEXT = (SIM / "plans" / "quick-smoke.yaml").read_text(encoding="utf-8")
FIXTURE_DIRS = sorted(p for p in FIXTURES.iterdir() if p.is_dir())


def _validate_dir(d: Path) -> list[ConfigIssue]:
    plans = [d / "plan.yaml"] if (d / "plan.yaml").exists() else []
    return validate_files(d / "bench.yaml", d / "policy.yaml", plans).issues


@pytest.mark.parametrize("fixture", FIXTURE_DIRS, ids=[p.name for p in FIXTURE_DIRS])
def test_invalid_fixture(fixture: Path) -> None:
    expected: dict[str, Any] = yaml.safe_load(
        (fixture / "expected.yaml").read_text(encoding="utf-8")
    )
    issues = _validate_dir(fixture)
    matches = [
        i
        for i in issues
        if i.severity == expected["severity"]
        and i.rule == expected["rule"]
        and i.path == expected["path"]
        and expected["message"] in i.message
        and (i.file or "").endswith(expected["file"])
        and i.line is not None
    ]
    assert matches, "expected issue not found; got:\n" + "\n".join(i.format() for i in issues)


def test_every_rule_has_a_fixture() -> None:
    covered = {int(m.group(1)) for p in FIXTURE_DIRS if (m := re.match(r"rule_(\d\d)_", p.name))}
    assert covered == set(range(1, 11))


@pytest.mark.parametrize(
    ("bench", "policy", "plans"),
    [
        (SIM / "bench.yaml", SIM / "policy.yaml", sorted((SIM / "plans").glob("*.yaml"))),
        (
            ROOT / "examples/real-bench-template/bench.yaml",
            ROOT / "examples/real-bench-template/policy.yaml",
            [],
        ),
        (
            ROOT / "examples/sensor-node-bench/bench.yaml",
            ROOT / "examples/sensor-node-bench/policy.yaml",
            sorted((ROOT / "examples/sensor-node-bench/plans").glob("*.yaml")),
        ),
    ],
)
def test_examples_cross_validate_cleanly(bench: Path, policy: Path, plans: list[Path]) -> None:
    report = validate_files(bench, policy, plans)
    assert report.ok
    assert report.issues == [], "\n".join(i.format() for i in report.issues)
    assert len(report.documents()) == 2 + len(plans)


# ---------------------------------------------------------------- unit-level checks
def _ctx(
    bench: str = BENCH_TEXT, policy: str = POLICY_TEXT, plans: tuple[str, ...] = ()
) -> Context:
    return Context(
        bench=load_text(bench, Bench, file="bench.yaml"),
        policy=load_text(policy, Policy, file="policy.yaml"),
        profiles=load_profiles(),
        plans=[load_text(p, Plan, file="plan.yaml") for p in plans],
        bench_dir=SIM,
    )


def _messages(ctx: Context, severity: str = "error") -> list[str]:
    return [f"{i.path}: {i.message}" for i in cross_validate(ctx) if i.severity == severity]


def _one(ctx: Context, fragment: str, severity: str = "error") -> None:
    found = [m for m in _messages(ctx, severity) if fragment in m]
    assert found, f"{fragment!r} not in {_messages(ctx, severity)}"


def test_relay_rule_without_relays_warns() -> None:
    policy, n = re.subn(r"      relays:\n(        K\d: .*\n)+", "", POLICY_TEXT)
    assert n == 1
    _one(_ctx(policy=policy), "allows no relay", "warning")


def test_can_rule_without_ids_and_extended_ids() -> None:
    policy = POLICY_TEXT.replace(
        "      ids: [{from: 0x200, to: 0x2FF}]\n      min_period_ms", "      min_period_ms"
    )
    _one(_ctx(policy=policy), "allows no CAN id", "warning")
    policy = POLICY_TEXT.replace(
        "- {from: 0x200, to: 0x2FF}    # test", "- {from: 0x200, to: 0x8FF}    # test"
    )
    _one(_ctx(policy=policy), "needs extended (29-bit) ids")


def test_payload_rule_outside_ids_warns() -> None:
    policy = POLICY_TEXT.replace(
        '- {id: 0x7E0, data_prefix: "02 11"', '- {id: 0x300, data_prefix: "02 11"'
    )
    _one(_ctx(policy=policy), "never matches", "warning")


def test_unknown_channel_in_rule() -> None:
    _one(_ctx(policy=POLICY_TEXT.replace("channels: [ch1]", "channels: [ch2]")), "no channel 'ch2'")


def test_rule_without_voltage_max_is_an_error() -> None:
    policy = POLICY_TEXT.replace("voltage: {min: 0.0, max: 14.5}", "voltage: {min: 0.0}")
    _one(_ctx(policy=policy), "has no voltage max", "error")  # ADR-0022 (Phase 8 audit, 4)


def test_actions_device_supports_only_action_run() -> None:
    policy = POLICY_TEXT.replace(
        "  actions:\n    action.run:", "  actions:\n    can.read: {allow: true}\n    action.run:"
    )
    _one(_ctx(policy=policy), "only supports action.run")


def test_no_human_admin_warns() -> None:
    policy = POLICY_TEXT.replace(
        "  lab-admin:    {kind: human, role: admin}",
        "  lab-admin:    {kind: human, role: operator}",
    )
    _one(_ctx(policy=policy), "no human admin", "warning")


def test_safe_state_coverage_warnings() -> None:
    bench = BENCH_TEXT.replace(
        "    - {op: relay.set_safe, device: relays}\n",
        "    - {op: relay.set_safe, device: relays, params: {relay: K1}}\n",
    )
    bench = bench.replace("    - {op: action.cancel_all}\n", "")
    bench = bench.replace(
        "    - {op: psu.output, device: psu1, channel: ch1, params: {enabled: false}}\n", ""
    )
    warnings = _messages(_ctx(bench=bench), "warning")
    assert any("does not switch off psu1.ch1" in w for w in warnings)
    assert any("K2, K3, K4" in w for w in warnings)
    assert any("does not cancel running actions" in w for w in warnings)


def test_safe_state_device_type_and_relay() -> None:
    bench = BENCH_TEXT.replace(
        "    - {op: can.periodic_stop_all, device: can0}",
        "    - {op: can.periodic_stop_all, device: psu1}",
    )
    _one(_ctx(bench=bench), "needs a can device")
    bench = BENCH_TEXT.replace(
        "    - {op: relay.set_safe, device: relays}",
        "    - {op: relay.set_safe, device: relays, params: {relay: K9}}",
    )
    _one(_ctx(bench=bench), "no relay 'K9'")
    bench = BENCH_TEXT.replace(
        "channel: ch1, params: {enabled: false}}", "channel: ch9, params: {enabled: false}}"
    )
    _one(_ctx(bench=bench), "no channel 'ch9'")


def test_profile_channel_and_scpi_checks() -> None:
    bench = BENCH_TEXT.replace(
        '      ch1: {label: "KL30 supply for the ECU"}',
        '      ch1: {label: "KL30"}\n      ch2: {label: "x"}',
    )
    _one(_ctx(bench=bench), "has no channel 'ch2'")
    bench = BENCH_TEXT.replace(
        "    driver: sim.psu\n",
        "    driver: scpi.psu\n    connection: {resource: 'TCPIP0::1.2.3.4::INSTR'}\n",
    )
    _one(_ctx(bench=bench), "has no SCPI templates")
    bench = BENCH_TEXT.replace("      mode: required", "      mode: unsupported")
    _one(_ctx(bench=bench), "without instrument-native OVP/OCP", "warning")


@pytest.mark.parametrize(
    ("key", "kind"),
    [
        ("psu1.ch1.output", "bool"),
        ("psu1.ch1.voltage", "number"),
        ("psu1.ch1.current_meas", "number"),
        ("relays.K1", "relay"),
        ("can0.periodic_tasks", "int"),
        ("actions.running", "int"),
        ("bench.energized", "bool"),
        ("psu1.ch2.output", None),
        ("psu1.ch1.power", None),
        ("relays.K9", None),
        ("dut_console.periodic_tasks", None),
        ("nothing", None),
    ],
)
def test_state_key_types(key: str, kind: str | None) -> None:
    assert state_key_type(_ctx().b, key) == kind


def test_interlock_ordering_on_non_numeric() -> None:
    policy = POLICY_TEXT.replace(
        "        - {state: relays.K4, eq: closed}", "        - {state: relays.K4, gt: 1}"
    )
    _one(_ctx(policy=policy), "does not match that type")


def test_rule_window_unknown() -> None:
    policy = POLICY_TEXT.replace(
        "    psu.output:\n      allow: true\n",
        "    psu.output:\n      allow: true\n      windows: [weekend]\n",
    )
    _one(_ctx(policy=policy), "Unknown time window 'weekend'")


def test_action_argv0_and_unused_param() -> None:
    bench = BENCH_TEXT.replace(
        'allowed_executables: ["{python}"]', 'allowed_executables: ["/usr/bin/python3"]'
    )
    _one(_ctx(bench=bench), "is not listed in allowed_executables")
    bench = BENCH_TEXT.replace('"--image", "{image}", ', "")
    _one(_ctx(bench=bench), "declared but not used", "warning")


def _plan(*replacements: tuple[str, str]) -> str:
    text = SMOKE_TEXT
    for old, new in replacements:
        assert old in text, old
        text = text.replace(old, new)
    return text


def test_plan_wrong_device_type_channel_relay() -> None:
    _one(
        _ctx(
            plans=(
                _plan(
                    ("relay.set: {device: relays, relay: K1", "relay.set: {device: psu1, relay: K1")
                ),
            )
        ),
        "needs a relay device",
    )
    _one(
        _ctx(
            plans=(
                _plan(
                    (
                        "relay.set: {device: relays, relay: K1",
                        "relay.set: {device: relays, relay: K8",
                    )
                ),
            )
        ),
        "no relay 'K8'",
    )
    _one(
        _ctx(
            plans=(
                _plan(
                    (
                        "psu.measure: {device: psu1, channel: ch1",
                        "psu.measure: {device: psu1, channel: ch3",
                    )
                ),
            )
        ),
        "no channel 'ch3'",
    )


def test_plan_placeholder_in_setup_and_unused_matrix_var() -> None:
    text = _plan(
        (
            "  - relay.set: {device: relays, relay: K1, state: closed}",
            '  - relay.set: {device: relays, relay: K1, state: "{state}"}',
        ),
        ("  - id: smoke\n", "  - id: smoke\n    matrix: {v: [1.0]}\n"),
    )
    ctx = _ctx(plans=(text,))
    _one(ctx, "setup and teardown have none")
    _one(ctx, "Matrix variable 'v' is never used", "warning")


def test_plan_assert_field_and_duplicate_step_ids() -> None:
    _one(_ctx(plans=(_plan(("var: hb.count", "var: hb.latency")),)), "not 'latency'")
    text = _plan(("      - id: heartbeat\n", "      - id: boot_log\n"))
    _one(_ctx(plans=(text,)), "Step id 'boot_log' is used twice")


def test_plan_periodic_stop_refers_to_start_step() -> None:
    good = _plan(
        (
            "      - psu.measure:",
            "      - id: stim\n        can.periodic_start: "
            "{bus: can0, id: 0x200, data: '01', period_ms: 100}\n"
            "      - can.periodic_stop: {bus: can0, task_id: stim}\n      - psu.measure:",
        ),
    )
    assert not [m for m in _messages(_ctx(plans=(good,))) if "task_id" in m]
    bad = good.replace("task_id: stim", "task_id: stimulus")
    _one(_ctx(plans=(bad,)), "not the id of an earlier can.periodic_start step")


def test_plan_action_param_checks() -> None:
    base = "  - relay.set: {device: relays, relay: K1, state: closed}\n"

    def with_action(params: str) -> str:
        return _plan((base, base + f"  - action.run: {{name: flash_ecu, params: {params}}}\n"))

    assert not _messages(_ctx(plans=(with_action("{image: firmware/fw-4.2.1.hex}"),)))
    _one(_ctx(plans=(with_action("{}"),)), "needs param 'image'")
    _one(
        _ctx(plans=(with_action("{image: firmware/fw-4.2.1.hex, force: true}"),)),
        "has no param 'force'",
    )
    _one(_ctx(plans=(with_action("{image: firmware/fw-4.2.1.txt}"),)), "extensions")
    _one(_ctx(plans=(with_action("{image: firmware/fw-9.9.9.hex}"),)), "does not exist")
    _one(_ctx(plans=(with_action("{image: ../firmware/fw-4.2.1.hex}"),)), "without '..'")
    text = _plan((base, base + "  - action.run: {name: erase, params: {}}\n"))
    _one(_ctx(plans=(text,)), "Action 'erase' is not declared")


def test_param_problem_types() -> None:
    assert _param_problem(StringParam(type="string", pattern="[a-z]+", max_length=3), "abcd", None)
    assert _param_problem(StringParam(type="string", pattern="[a-z]+"), "AB", None)
    assert _param_problem(StringParam(type="string"), 5, None)
    assert _param_problem(IntParam(type="int", min=1, max=3), 4, None)
    assert _param_problem(IntParam(type="int", min=1), 0, None)
    assert _param_problem(IntParam(type="int"), 1.5, None)
    assert _param_problem(IntParam(type="int"), True, None)
    assert _param_problem(IntParam(type="int", min=0, max=9), 5, None) is None
    assert _param_problem(FileParam(type="file", allowed_dirs=["firmware"]), 7, None)


def test_plan_captures_and_policy_limits() -> None:
    text = _plan(
        (
            "capture:\n  can: [can0]",
            "capture:\n  can: [psu1]\n  psu: [{device: relays, channel: ch1, interval: 1s}, "
            "{device: psu1, channel: ch7, interval: 1s}]",
        )
    )
    msgs = _messages(_ctx(plans=(text,)))
    assert any("not a CAN device" in m for m in msgs)
    assert any("not a PSU" in m for m in msgs)
    assert any("no channel 'ch7'" in m for m in msgs)
    policy = POLICY_TEXT.replace("  max_cases: 2000", "  max_cases: 1")
    text = _plan(("  - id: smoke\n", "  - id: smoke\n    repeat: 2\n"))
    _one(_ctx(policy=policy, plans=(text,)), "expands to 2 case instances")
    text = _plan(("deadline: 5m\n", "deadline: 5m\non_infrastructure_error: continue\n"))
    _one(_ctx(plans=(text,)), "is ignored", "warning")


def test_sim_ecu_references() -> None:
    bench = BENCH_TEXT.replace(
        "      can: can0\n      power: {psu: psu1, channel: ch1, relay: relays.K1}",
        "      can: psu1\n      power: {psu: psu1, channel: ch5, relay: relays.K8}",
    )
    msgs = _messages(_ctx(bench=bench))
    assert any("'psu1' is not a can device" in m for m in msgs)
    assert any("no channel 'ch5'" in m for m in msgs)
    assert any("'relays.K8' is not a relay" in m for m in msgs)


def test_validate_files_reports_load_errors(tmp_path: Path) -> None:
    (tmp_path / "bench.yaml").write_text("kind: Bench\n", encoding="utf-8")
    report = validate_files(
        tmp_path / "bench.yaml", tmp_path / "missing.yaml", [tmp_path / "p.yaml"]
    )
    assert not report.ok
    assert {i.rule for i in report.errors} >= {"kind", "io"}


def test_ovp_above_the_rating_warns() -> None:
    policy = POLICY_TEXT.replace("voltage: {min: 0.0, max: 14.5}", "voltage: {min: 0.0, max: 29.8}")
    _one(_ctx(policy=policy), "OVP would be programmed to 30.3 V", "warning")


def test_ocp_without_a_max_uses_the_rating_and_warns() -> None:
    policy = re.sub(r"current_limit: \{[^}]*\}", "current_limit: {min: 0.0}", POLICY_TEXT, count=1)
    _one(_ctx(policy=policy), "OCP would be programmed to 5.2 A", "warning")


def test_sim_policy_has_protection_headroom() -> None:
    assert not [m for m in _messages(_ctx(), "warning") if "would be programmed" in m]


def test_batch_file_executables_are_refused() -> None:
    """INV-11 (ADR-0022): cmd.exe would parse a .bat/.cmd action's parameters."""
    bench = BENCH_TEXT.replace(
        'allowed_executables: ["{python}"]', 'allowed_executables: ["{python}", "flash.CMD"]', 1
    )
    _one(_ctx(bench=bench), "is a Windows batch file")


def test_a_runaway_param_pattern_is_refused_not_frozen() -> None:
    """ADR-0022: an admin pattern matched against an agent value has a time budget."""
    from benchwarden.config.bench import param_problem

    spec = StringParam.model_validate({"type": "string", "pattern": "(a|aa)+$", "max_length": 100})
    assert "simpler pattern" in (param_problem(spec, "a" * 60 + "b") or "")
    assert param_problem(spec, "aaaa") is None

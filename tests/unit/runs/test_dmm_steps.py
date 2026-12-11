"""dmm.measure plan steps (ADR-0025): expansion, the saved `<id>.value`, assert, and the
load-time checks of the plan."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from benchwarden.config.crossval import validate_files
from benchwarden.core.commands import Command
from benchwarden.core.executor import ExecutionResult
from benchwarden.core.policy import Outcome
from benchwarden.core.runs.expand import expand
from benchwarden.core.runs.model import RunStatus
from tests.unit.runs.helpers import plan
from tests.unit.runs.test_runner import RUN, Env, ok, p

ROOT = Path(__file__).resolve().parents[3]
SNB = ROOT / "examples" / "sensor-node-bench"


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Env]:
    e = Env(tmp_path)
    yield e
    e.store.close()


def reading(value: Any) -> Any:
    def answer(c: Command) -> ExecutionResult:
        return ok({**dict(c.params), "value": value, "unit": "V"})

    return answer


STEP = "      - id: v33\n        dmm.measure: {device: dmm1, point: TP_3V3, quantity: dc_voltage}\n"


def test_expansion_saves_under_the_step_id_or_save_as() -> None:
    text = p(
        STEP
        + "      - dmm.measure: {device: dmm1, point: TP_5V0, quantity: dc_voltage, save_as: r5}\n"
        + "      - id: both\n"
        + "        dmm.measure: {device: dmm1, point: TP_VIN, quantity: dc_voltage, save_as: vin}\n"
        + "      - dmm.measure: {device: dmm1, point: TP_VIN, quantity: dc_voltage}\n"
    )
    steps = expand(plan(text)).cases[0].steps
    assert [(s.step_id, s.save_as) for s in steps] == [
        ("v33", "v33"),
        ("dmm.measure-2", "r5"),
        ("both", "vin"),
        ("dmm.measure-4", None),  # no id, no save_as: the reading is not saved
    ]
    assert steps[0].device == "dmm1"
    assert dict(steps[0].params) == {"point": "TP_3V3", "quantity": "dc_voltage"}
    assert steps[0].is_command and not steps[0].is_actuation


def test_assert_on_the_saved_value_passes(env: Env) -> None:
    env.executor.answers["dmm.measure"] = reading(3.30)
    text = p(STEP + "      - assert: {var: v33.value, ge: 3.20}\n")
    out = env.runner(text).run()
    assert out.status is RunStatus.COMPLETED and out.counters["passed"] == 1
    [measure] = [c for c in env.executor.seen if c.op == "dmm.measure"]
    assert (measure.device, dict(measure.params)) == (
        "dmm1",
        {"point": "TP_3V3", "quantity": "dc_voltage"},
    )
    data = env.store.list_steps(RUN, 1)[0].data
    assert {k: data[k] for k in ("point", "quantity", "value", "unit")} == {
        "point": "TP_3V3",
        "quantity": "dc_voltage",
        "value": 3.30,
        "unit": "V",
    }


def test_assert_on_the_saved_value_fails_with_the_observed_value(env: Env) -> None:
    env.executor.answers["dmm.measure"] = reading(3.17)
    text = p(
        STEP
        + "      - assert: {var: v33.value, ge: 3.20, message: 3V3 rail below tolerance}\n"
        + "      - assert: {var: v33.value, le: 3.40}\n"
    )
    out = env.runner(text).run()
    assert out.status is RunStatus.COMPLETED and out.counters["failed"] == 1
    failure = env.cases()["c#1"].data["failure"]
    assert failure["code"] == "assert:ge" and failure["observed"] == 3.17


def test_save_as_wins_over_the_id(env: Env) -> None:
    env.executor.answers["dmm.measure"] = reading(4.98)
    step = (
        "      - id: m1\n"
        "        dmm.measure: {device: dmm1, point: TP_5V0, quantity: dc_voltage, save_as: r5}\n"
        "      - assert: {var: r5.value, gt: 4.85}\n"
    )
    assert env.runner(p(step)).run().counters["passed"] == 1


def test_a_failed_read_is_a_step_error(env: Env) -> None:
    env.executor.answers["dmm.measure"] = lambda c: ExecutionResult(
        False, Outcome.ALLOW, error_code="DRIVER_TIMEOUT", error_message="slow"
    )
    env.runner(p(STEP + "      - assert: {var: v33.value, ge: 3.2}\n")).run()
    case = env.cases()["c#1"]
    assert case.status == "error"


# ---------------------------------------------------------------------------- load time
def _validate(tmp_path: Path, steps: str) -> list[str]:
    path = tmp_path / "plan.yaml"
    wait = "  - wait: {duration: 10ms}"
    path.write_text(p(steps, setup=wait, teardown=wait))
    report = validate_files(SNB / "bench.yaml", SNB / "policy.yaml", [path])
    return [f"{i.severity}:{i.message}" for i in report.issues]


def test_plan_checks_accept_id_saves(tmp_path: Path) -> None:
    assert _validate(tmp_path, STEP + "      - assert: {var: v33.value, lt: 4}\n") == []


def test_plan_checks_refuse_unknown_points_and_fields(tmp_path: Path) -> None:
    issues = _validate(
        tmp_path,
        "      - id: clk\n"
        + "        dmm.measure: {device: dmm1, point: TP_CLK, quantity: dc_voltage}\n"
        + "      - assert: {var: clk.voltage, lt: 4}\n",
    )
    assert "error:dmm1 has no test point 'TP_CLK'." in issues
    assert "error:dmm.measure saves value, not 'voltage'." in issues


def test_plan_checks_refuse_duplicate_saves_and_unsaved_vars(tmp_path: Path) -> None:
    issues = _validate(
        tmp_path,
        STEP
        + "      - psu.measure: {device: psu1, channel: ch1, save_as: v33}\n"
        + "      - dmm.measure: {device: dmm1, point: TP_VIN, quantity: dc_voltage}\n"
        + "      - assert: {var: vin.value, lt: 20}\n",
    )
    assert "error:save_as 'v33' is used twice in this scope." in issues
    assert any(i.startswith("error:assert uses 'vin'") for i in issues)


def test_plan_checks_refuse_a_dmm_step_on_another_device(tmp_path: Path) -> None:
    issues = _validate(
        tmp_path, "      - dmm.measure: {device: psu1, point: TP_VIN, quantity: dc_voltage}\n"
    )
    assert "error:dmm.measure needs a dmm device, but psu1 is psu." in issues


def test_plan_model_refuses_other_quantities() -> None:
    from benchwarden.config.issues import ConfigError

    with pytest.raises(ConfigError):
        plan(p("      - dmm.measure: {device: dmm1, point: TP_VIN, quantity: ac_voltage}\n"))

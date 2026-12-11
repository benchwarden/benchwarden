"""Declared-action params: option injection and non-finite numbers (POL-11, SEC-3, INV-11).

A placeholder is a whole argv element, so a string value starting with '-' would reach the tool
as an option of its own (`--output=/etc/passwd`). It is refused unless the param declares
`allow_leading_dash: true`; numbers that may be negative get a load-time warning (crossval 9).
"""

from __future__ import annotations

import math
import tempfile
from pathlib import Path

import pytest

from benchwarden.config.bench import Action, FloatParam, IntParam, StringParam, param_problem
from benchwarden.config.crossval import cross_validate
from benchwarden.drivers.actions import DeclaredActions
from benchwarden.errors import ExecCode, ExecutionError
from tests.unit.config.test_crossval import BENCH_TEXT, _ctx

PROBE = "import sys;print(sys.argv)"


@pytest.mark.parametrize("value", ["-x", "--output=/etc/passwd", "-", "--"])
def test_leading_dash_strings_are_refused(value: str) -> None:
    problem = param_problem(StringParam(type="string"), value)
    assert problem is not None
    assert "starts with '-'" in problem and "allow_leading_dash: true" in problem


def test_leading_dash_is_allowed_on_opt_in_and_inner_dashes_always() -> None:
    assert param_problem(StringParam(type="string", allow_leading_dash=True), "-v") is None
    assert param_problem(StringParam(type="string"), "a-b--c") is None
    # the opt-in does not switch off the other checks
    spec = StringParam(type="string", allow_leading_dash=True, pattern="-[a-z]", max_length=2)
    assert param_problem(spec, "-vv") is not None


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf])
def test_non_finite_floats_are_refused(value: float) -> None:
    problem = param_problem(FloatParam(type="float", min=0.0, max=10.0), value)
    assert problem is not None and "finite" in problem
    assert param_problem(FloatParam(type="float"), value) is not None


def _runner(params: dict[str, object]) -> DeclaredActions:
    act = Action.model_validate(
        {
            "argv": ["{python}", "-c", PROBE, "{target}"],
            "params": {"target": {"type": "string", **params}},
            "allowed_executables": ["{python}"],
        }
    )
    d = Path(tempfile.mkdtemp())
    return DeclaredActions({"probe": act}, bench_dir=d, data_dir=d)


def test_the_runner_refuses_an_injected_option() -> None:
    """Defence in depth: the action runner checks again (the repro of the audit finding)."""
    with pytest.raises(ExecutionError) as err:
        _runner({}).prepare("probe", {"target": "--output=/etc/passwd"})
    assert err.value.code is ExecCode.ACTION_FAILED
    assert "starts with '-'" in err.value.message


def test_the_runner_passes_a_dash_value_when_allowed() -> None:
    prepared = _runner({"allow_leading_dash": True}).prepare("probe", {"target": "-v"})
    assert prepared.argv[-1] == "-v"


# ---------------------------------------------------------------- crossval rule 9 warning
def _bench_with(params: str) -> str:
    return BENCH_TEXT.replace(
        "actions:\n  flash_ecu:",
        'actions:\n  count:\n    argv: ["{python}", "-c", "pass", "{n}"]\n'
        f'    allowed_executables: ["{{python}}"]\n    params:\n      n: {params}\n'
        "  flash_ecu:",
    )


@pytest.mark.parametrize(
    "params",
    [
        "{type: int}",
        "{type: int, min: -5, max: 5}",
        "{type: float, max: 2.5}",
        "{type: float, min: -0.5}",
    ],
)
def test_numbers_that_may_be_negative_warn(params: str) -> None:
    issues = [i for i in cross_validate(_ctx(bench=_bench_with(params))) if i.rule == "crossval.9"]
    warned = [i for i in issues if "negative" in i.message]
    assert len(warned) == 1, [i.format() for i in issues]
    assert warned[0].severity == "warning" and warned[0].path == "actions.count.params.n"
    assert warned[0].hint is not None and "min: 0" in warned[0].hint


@pytest.mark.parametrize("params", ["{type: int, min: 0}", "{type: float, min: 0.5, max: 3}"])
def test_non_negative_numbers_do_not_warn(params: str) -> None:
    issues = cross_validate(_ctx(bench=_bench_with(params)))
    assert not [i for i in issues if "negative" in i.message]


def test_int_param_model_still_loads_negative_bounds() -> None:
    assert IntParam(type="int", min=-3).min == -3  # a warning, never a load error

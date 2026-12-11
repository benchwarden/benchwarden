"""Static expansion (RUN-2, POLICY_SPEC §8.2)."""

from __future__ import annotations

import pytest

from benchwarden.core.runs.expand import ExpansionError, expand, instance_name
from tests.unit.runs.helpers import SMALL, STARTUP, plan


def test_the_example_plan_expands_to_nine_instances_in_order() -> None:
    e = expand(plan(STARTUP))
    assert [c.name for c in e.cases] == [
        f"startup[voltage={v}]#{n}" for v in ("9.0", "12.0", "14.0") for n in (1, 2, 3)
    ]
    assert [c.idx for c in e.cases] == list(range(1, 10))
    assert e.step_count == 2 + 9 * (8 + 2) + 2
    assert e.cases[0].retry == 1 and len(e.cases[0].recover) == 2
    assert e.plan_hash.startswith("sha256:")


def test_the_first_matrix_variable_varies_slowest() -> None:
    e = expand(plan(SMALL))
    names = [c.name for c in e.cases]
    assert names[:4] == [
        "c[voltage=9.0,current=1.0]#1",
        "c[voltage=9.0,current=1.0]#2",
        "c[voltage=9.0,current=2.0]#1",
        "c[voltage=9.0,current=2.0]#2",
    ]
    assert len(names) == 8


def test_placeholders_are_substituted_and_typed() -> None:
    e = expand(plan(SMALL))
    step = e.cases[2].steps[0]
    assert step.op == "psu.set" and step.device == "psu1"
    assert step.params == {"channel": "ch1", "voltage": 9.0, "current_limit": 2.0}
    assert isinstance(step.params["voltage"], float)
    assert step.ref == "c[voltage=9.0,current=2.0]#1/psu.set-1"
    assert step.timeout_s == 5.0  # defaults.step_timeout


def test_step_ids_timeouts_and_save_as() -> None:
    e = expand(plan(STARTUP))
    flash = e.setup[0]
    assert (flash.step_id, flash.device, flash.timeout_s) == ("flash", "actions", 120.0)
    heartbeat = e.cases[0].steps[2]
    assert heartbeat.op == "can.expect" and heartbeat.save_as == "hb"
    assert heartbeat.params == {"id": 0x100, "within": "500ms", "min_count": 1}
    assert e.cases[0].recover[0].ref.endswith("/recover/psu.output-1")


def test_a_wrongly_typed_matrix_value_is_an_error() -> None:
    text = SMALL.replace("voltage: [9.0, 12.0]", 'voltage: [9.0, "high"]')
    with pytest.raises(ExpansionError, match="after substituting") as info:
        expand(plan(text))
    assert info.value.hint


def test_limits() -> None:
    with pytest.raises(ExpansionError, match="8 case instances; the policy allows 4"):
        expand(plan(SMALL), max_cases=4)
    with pytest.raises(ExpansionError, match="steps; the policy allows 10"):
        expand(plan(SMALL), max_steps=10)


def test_the_hash_covers_the_expansion() -> None:
    a = expand(plan(SMALL)).plan_hash
    assert expand(plan(SMALL)).plan_hash == a  # deterministic
    assert expand(plan(SMALL.replace("repeat: 2", "repeat: 3"))).plan_hash != a
    assert expand(plan(SMALL.replace("1s", "2s"))).plan_hash != a


def test_instance_names() -> None:
    assert instance_name("smoke", {}, 1) == "smoke#1"
    assert instance_name("c", {"on": True, "mode": "x", "n": 3}, 2) == "c[on=true,mode=x,n=3]#2"
    assert instance_name("c", {"on": False}, 1) == "c[on=false]#1"


def test_expanded_plan_serialises() -> None:
    e = expand(plan(SMALL))
    d = e.to_dict()
    assert d["name"] == "small" and d["unattended"] is True and d["deadline"] == "10m"
    assert len(d["cases"]) == 8 and d["cases"][0]["matrix"] == {"voltage": 9.0, "current": 1.0}
    assert len(e.all_steps()) == e.step_count


def test_a_placeholder_that_is_no_matrix_variable_is_an_error() -> None:
    text = SMALL.replace('voltage: "{voltage}"', 'voltage: "{volts}"')
    with pytest.raises(ExpansionError, match=r"step 1: placeholder \{volts\} is not a matrix") as e:
        expand(plan(text))
    assert e.value.path == "c[voltage=9.0,current=1.0]#1 step 1" and e.value.hint


def test_placeholders_inside_lists_and_dicts() -> None:
    from benchwarden.core.runs.expand import _substitute

    combo = {"b": 7, "s": "x"}
    value = {"data": ["{b}", 0, {"k": "{s}"}], "keep": "{other}", "n": 1}
    assert _substitute(value, combo) == {"data": [7, 0, {"k": "x"}], "keep": "{other}", "n": 1}

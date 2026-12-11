"""Config for meters and the simulated board (ADR-0025): models and cross-validation."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from benchwarden.config.bench import Bench, SimDmmDevice, SimSensorNodeDevice
from benchwarden.config.crossval import validate_files
from benchwarden.config.ops import DEVICE_TYPE_BY_DRIVER, OPS, PLAN_OPS, POLICY_OPS, DeviceType
from benchwarden.config.policy import Policy
from benchwarden.core.state import BenchLayout

ROOT = Path(__file__).resolve().parents[3]
SNB = ROOT / "examples" / "sensor-node-bench"


def _data(name: str) -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load((SNB / name).read_text(encoding="utf-8"))
    return data


def _issues(tmp_path: Path, bench: dict[str, Any], policy: dict[str, Any]) -> list[str]:
    (tmp_path / "bench.yaml").write_text(yaml.safe_dump(bench, sort_keys=False))
    (tmp_path / "policy.yaml").write_text(yaml.safe_dump(policy, sort_keys=False))
    report = validate_files(tmp_path / "bench.yaml", tmp_path / "policy.yaml")
    return [f"{i.severity}:{i.path}:{i.message}" for i in report.issues]


def test_catalogue() -> None:
    assert OPS["dmm.measure"].device_type is DeviceType.DMM
    assert OPS["dmm.measure"].save_fields == ("value",)
    assert "dmm.measure" in POLICY_OPS and "dmm.measure" in PLAN_OPS
    assert DEVICE_TYPE_BY_DRIVER["sim.dmm"] is DeviceType.DMM
    assert DEVICE_TYPE_BY_DRIVER["sim.sensor_node"] is None


def test_models_and_layout() -> None:
    bench = Bench.model_validate(_data("bench.yaml"))
    dmm = bench.devices["dmm1"]
    assert isinstance(dmm, SimDmmDevice) and list(dmm.points) == ["TP_VIN", "TP_5V0", "TP_3V3"]
    board = bench.devices["snb"]
    assert isinstance(board, SimSensorNodeDevice) and board.sim.power.relay is None
    layout = BenchLayout.from_bench(bench)
    assert layout.dmm_points == {"dmm1": ("TP_VIN", "TP_5V0", "TP_3V3")}
    assert not any(k.startswith("dmm1") for k in layout.key_types)  # no state keys


@pytest.mark.parametrize("points", [{}, {"bad point": {}}, {"TP_1": {"label": "x", "extra": 1}}])
def test_points_are_required_and_strict(points: dict[str, Any]) -> None:
    data = _data("bench.yaml")
    data["devices"]["dmm1"]["points"] = points
    with pytest.raises(ValidationError):
        Bench.model_validate(data)


def test_rule_points_and_quantity_are_strict() -> None:
    data = _data("policy.yaml")
    data["devices"]["dmm1"]["dmm.measure"]["limits"] = {"value": {"max": 1}}
    with pytest.raises(ValidationError, match="no numeric parameter"):
        Policy.model_validate(data)


def test_example_validates_cleanly(tmp_path: Path) -> None:
    assert _issues(tmp_path, _data("bench.yaml"), _data("policy.yaml")) == []


def test_policy_point_must_exist(tmp_path: Path) -> None:
    policy = _data("policy.yaml")
    policy["devices"]["dmm1"]["dmm.measure"]["points"] = ["TP_3V3", "TP_3V"]
    assert _issues(tmp_path, _data("bench.yaml"), policy) == [
        "error:devices.dmm1.dmm.measure.points[1]:dmm1 has no test point 'TP_3V'."
    ]


def test_policy_cannot_reference_the_board_or_put_psu_ops_on_a_meter(tmp_path: Path) -> None:
    policy = _data("policy.yaml")
    policy["devices"]["snb"] = {"dmm.measure": {"allow": True}}
    policy["devices"]["dmm1"]["psu.measure"] = {"allow": True}
    issues = _issues(tmp_path, _data("bench.yaml"), policy)
    assert (
        "error:devices.snb:'snb' is a simulated world device (sim.sensor_node) and cannot be "
        "referenced by policy." in issues
    )
    assert (
        "error:devices.dmm1.psu.measure:psu.measure applies to psu devices, but dmm1 is a dmm "
        "device." in issues
    )


def test_board_wiring_is_checked(tmp_path: Path) -> None:
    bench = _data("bench.yaml")
    bench["devices"]["snb"]["sim"] = {
        "power": {"psu": "dmm1", "channel": "ch9", "relay": "relays.K1"},
        "serial": "psu1",
        "dmm": "console",
    }
    issues = _issues(tmp_path, bench, _data("policy.yaml"))
    assert "error:devices.snb.sim.power.psu:'dmm1' is not a psu device of this bench." in issues
    assert "error:devices.snb.sim.serial:'psu1' is not a serial device of this bench." in issues
    assert "error:devices.snb.sim.dmm:'console' is not a dmm device of this bench." in issues
    assert "error:devices.snb.sim.power.relay:'relays.K1' is not a relay of this bench." in issues


def test_board_channel_and_unknown_points_are_reported(tmp_path: Path) -> None:
    bench = _data("bench.yaml")
    bench["devices"]["snb"]["sim"]["power"]["channel"] = "ch2"
    bench["devices"]["dmm1"]["points"]["TP_CLK"] = {"label": "clock"}
    issues = _issues(tmp_path, bench, _data("policy.yaml"))
    assert "error:devices.snb.sim.power.channel:psu1 has no channel 'ch2'." in issues
    assert (
        "warning:devices.dmm1.points.TP_CLK:The simulated board snb has no test point 'TP_CLK', "
        "so reading it fails." in issues
    )


def test_points_are_connection_endpoints(tmp_path: Path) -> None:
    bench = _data("bench.yaml")
    bench["connections"].append({"from": "dmm1.TP_X", "to": "dut"})
    issues = _issues(tmp_path, bench, _data("policy.yaml"))
    assert any(
        i.startswith("error:connections[5].from:Unknown connection endpoint") for i in issues
    )

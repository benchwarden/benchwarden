"""Input hardening through the runtime: option-like action params, non-finite numbers that
reach command construction, and owner-only data files (POL-11, SEC-2, SEC-3, AUD-1)."""

from __future__ import annotations

import math
import os
import stat
from pathlib import Path

import pytest

from benchwarden.core.audit import iter_records
from benchwarden.serve import server_info_path, write_server_info
from tests.integration.conftest import make_project, start

AGENT = "stdio-agent"
ACTIONS = """actions:
  probe:
    argv: ["{python}", "-c", "pass", "{target}"]
    params: {target: {type: string}}
    allowed_executables: ["{python}"]
  probe_dash:
    argv: ["{python}", "-c", "pass", "{target}"]
    params: {target: {type: string, allow_leading_dash: true}}
    allowed_executables: ["{python}"]
"""


def _edit(bench: str, policy: str) -> tuple[str, str]:
    bench = bench.replace("actions:\n", ACTIONS, 1)
    policy = policy.replace(
        "        flash_ecu: {allow: true, approval: always}",
        "        flash_ecu: {allow: true, approval: always}\n"
        "        probe: {allow: true}\n        probe_dash: {allow: true}",
    )
    return bench, policy


def test_a_leading_dash_param_is_denied_by_the_policy(tmp_path: Path) -> None:
    rt = start(make_project(tmp_path, _edit), tmp_path / "data")
    try:
        params = {"name": "probe", "params": {"target": "--output=/etc/passwd"}}
        result = rt.policy_check(AGENT, "action.run", "actions", params)
        assert result.outcome.value == "deny"
        reason = result.reasons[0]
        assert reason.code.value == "INVALID_PARAMS"
        assert reason.rule_id == "bench.actions.probe.params.target"
        assert "starts with '-'" in reason.message and "allow_leading_dash" in reason.message
        ok = {"name": "probe_dash", "params": {"target": "--verbose"}}
        assert rt.policy_check(AGENT, "action.run", "actions", ok).outcome.value == "allow"
        plain = {"name": "probe", "params": {"target": "a-b"}}
        assert rt.policy_check(AGENT, "action.run", "actions", plain).outcome.value == "allow"
    finally:
        rt.shutdown()


@pytest.mark.parametrize(
    ("op", "device", "params"),
    [
        ("psu.set", "psu1", {"channel": "ch1", "voltage": math.nan, "current_limit": 1.0}),
        ("psu.set", "psu1", {"channel": "ch1", "voltage": 5.0, "current_limit": math.inf}),
        ("action.run", "actions", {"name": "flash_ecu", "params": {"image": -math.inf}}),
    ],
)
def test_non_finite_values_are_audited_invalid_params(
    tmp_path: Path, op: str, device: str, params: dict[str, object]
) -> None:
    """NaN compares False with every limit and is not JSON: if one gets past the tool
    boundary (a plan, a future transport), it is an audited INVALID_PARAMS deny, not a crash."""
    rt = start(make_project(tmp_path), tmp_path / "data")
    try:
        result = rt.call(AGENT, op, device, params)
        assert result.outcome.value == "deny" and not result.ok
        assert result.reasons[0].code.value == "INVALID_PARAMS"
        assert result.audit_seq is not None
        records = [r for r in iter_records(rt.data_dir / "audit") if r["seq"] == result.audit_seq]
        assert records and records[0]["decision"]["outcome"] == "deny"
        assert rt.world is not None
        truth = rt.world.psu_truth("psu1", "ch1")
        assert not truth.output and not math.isnan(truth.voltage_set)
    finally:
        rt.shutdown()


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")
def test_data_directory_is_owner_only(tmp_path: Path) -> None:
    data = tmp_path / "data"
    rt = start(make_project(tmp_path), data)
    try:
        write_server_info(data, {"pid": 1})
        rt.artifacts.write("captures/x/t.txt", b"x")
        for d in (data, data / "audit", data / "run", data / "secrets", data / "captures"):
            assert stat.S_IMODE(d.stat().st_mode) == 0o700, d
        files = [*(data / "audit").glob("audit-*.jsonl"), server_info_path(data)]
        assert len(files) == 2
        for f in files:
            assert stat.S_IMODE(f.stat().st_mode) == 0o600, f
    finally:
        rt.shutdown()


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")
def test_existing_loose_modes_are_tightened(tmp_path: Path) -> None:
    data = tmp_path / "data"
    (data / "audit").mkdir(parents=True)
    data.chmod(0o755)
    (data / "audit").chmod(0o755)
    rt = start(make_project(tmp_path), data)
    rt.shutdown()
    for f in (data / "audit").glob("audit-*.jsonl"):
        f.chmod(0o644)
    rt = start(make_project(tmp_path), data)
    try:
        assert stat.S_IMODE(data.stat().st_mode) == 0o700
        assert stat.S_IMODE((data / "audit").stat().st_mode) == 0o700
        for f in (data / "audit").glob("audit-*.jsonl"):
            assert stat.S_IMODE(f.stat().st_mode) == 0o600, f
    finally:
        rt.shutdown()

"""`benchwarden doctor` and services.bench.doctor(): read-only health checks (CLI-3)."""

from __future__ import annotations

import json
import os
import shutil
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from benchwarden.cli.main import app
from benchwarden.clock import FakeClock
from benchwarden.config.loader import load_profiles
from benchwarden.core.audit import AuditKind, AuditWriter, audit_files
from benchwarden.drivers.sim.world import SimWorld
from benchwarden.services.bench import DoctorReport, doctor, server_running
from tests.sim_project import ROOT, SIM, sim_bench

runner = CliRunner()
VISA_FILE = ROOT / "tests" / "fixtures" / "visa" / "generic_psu.yaml"


def statuses(report: DoctorReport) -> dict[str, str]:
    return {f"{c.area}:{c.name}": c.status for c in report.checks}


def message(report: DoctorReport, key: str) -> str:
    return next(c.message for c in report.checks if f"{c.area}:{c.name}" == key)


@pytest.fixture
def world(tmp_path: Path) -> Any:
    w = SimWorld.from_bench(
        sim_bench(),
        load_profiles(SIM),
        FakeClock(),
        tmp_path / "data",
        can_channels={"can0": f"bw-doc-{uuid.uuid4().hex[:6]}"},
    )
    yield w
    w.close()


def run_doctor(tmp_path: Path, world: SimWorld | None = None, **kw: Any) -> DoctorReport:
    return doctor(SIM / "bench.yaml", SIM / "policy.yaml", tmp_path / "data", world=world, **kw)


def test_sim_bench_is_healthy_and_nothing_is_actuated(tmp_path: Path, world: SimWorld) -> None:
    report = run_doctor(tmp_path, world)
    assert report.ok, [c for c in report.checks if c.status == "fail"]
    s = statuses(report)
    assert s["device:psu1 identity"] == "ok"
    assert message(report, "device:psu1 identity") == "BenchWarden,SimPSU,SIM0001,0.1"
    assert s["device:psu1 profile"] == "ok"
    assert message(report, "device:psu1 protection") == "native protection: OVP + OCP"
    assert s["device:relays identity"] == "skip"
    assert s["actions:flash_ecu"] == "ok"
    assert world.actuations() == []
    assert {c.method for c in world.calls} == {"identity", "get_protection"}


def test_wrong_identity_fails(tmp_path: Path, world: SimWorld) -> None:
    world.set_fault("psu1", wrong_identity=True)
    report = run_doctor(tmp_path, world)
    assert not report.ok
    assert statuses(report)["device:psu1 identity"] == "fail"
    assert "does not match expect_identity" in message(report, "device:psu1 identity")


def test_unreadable_protection_levels_warn(tmp_path: Path, world: SimWorld) -> None:
    original = world.before

    def flaky(device: str, method: str, args: Any, *, actuation: bool) -> None:
        original(device, method, args, actuation=actuation)
        if method == "get_protection":
            world.set_fault("psu1", timeout=True)
            original(device, method, args, actuation=actuation)

    world.before = flaky  # type: ignore[method-assign]
    report = run_doctor(tmp_path, world)
    assert statuses(report)["device:psu1.ch1 levels"] == "warn"


def test_device_probe_failure_is_reported(tmp_path: Path, world: SimWorld) -> None:
    world.set_fault("psu1", timeout=True)
    report = run_doctor(tmp_path, world)
    assert statuses(report)["device:psu1 identity"] == "fail"


def test_no_devices(tmp_path: Path) -> None:
    report = run_doctor(tmp_path, probe_devices=False)
    s = statuses(report)
    assert s["device:psu1"] == "skip" and "--no-devices" in message(report, "device:psu1")
    assert "device:ecu" not in s  # world devices are never probed


def test_own_world_is_built_for_sim_benches(tmp_path: Path) -> None:
    assert run_doctor(tmp_path).ok


def test_devices_are_skipped_while_a_server_runs(tmp_path: Path) -> None:
    run_dir = tmp_path / "data" / "run"
    run_dir.mkdir(parents=True)
    (run_dir / "server.json").write_text(json.dumps({"pid": os.getpid()}))
    report = run_doctor(tmp_path)
    assert f"pid {os.getpid()}" in message(report, "device:psu1")
    assert server_running(tmp_path / "data") == os.getpid()


@pytest.mark.parametrize("content", ["{not json", json.dumps({"pid": 2**22 + 12345}), "{}"])
def test_stale_or_bad_server_json_is_ignored(tmp_path: Path, content: str) -> None:
    run_dir = tmp_path / "data" / "run"
    run_dir.mkdir(parents=True)
    (run_dir / "server.json").write_text(content)
    assert server_running(tmp_path / "data") is None


def test_invalid_config(tmp_path: Path) -> None:
    bench = tmp_path / "bench.yaml"
    bench.write_text("kind: Bench\nversion: 1\n")
    report = doctor(bench, None, tmp_path / "data")
    assert not report.config_ok and not report.ok
    assert statuses(report)["config:validate"] == "fail"


# ---------------------------------------------------------------- files and audit
@pytest.mark.posix_only
def test_file_permissions(tmp_path: Path, world: SimWorld) -> None:
    data = tmp_path / "data"
    (data / "secrets").mkdir(parents=True)
    token = data / "secrets" / "admin.token"
    token.write_text("bwt_x")
    token.chmod(0o644)
    (data / "state.db").write_text("")
    (data / "state.db").chmod(0o600)
    report = run_doctor(tmp_path, world)
    s = statuses(report)
    assert s["files:admin token"] == "fail"
    assert s["files:state.db"] == "ok"
    assert s["files:data dir"] == "ok"
    hint = next(c.hint for c in report.checks if c.name == "admin token")
    assert hint == f"chmod 600 {token}"


def test_data_dir_that_is_a_file(tmp_path: Path) -> None:
    (tmp_path / "data").write_text("x")
    report = run_doctor(tmp_path, probe_devices=False)
    assert statuses(report)["files:data dir"] == "fail"


@pytest.mark.posix_only
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root can write anyway")
def test_data_dir_not_writable(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    data.chmod(0o555)
    try:
        report = run_doctor(tmp_path, probe_devices=False)
    finally:
        data.chmod(0o755)
    assert statuses(report)["files:data dir"] == "fail"


def write_audit(data: Path) -> None:
    with AuditWriter.open(data / "audit", FakeClock(), bench_name="sim", version="0") as w:
        w.append(AuditKind.SYSTEM, event="start")


def test_audit_chain_ok_and_broken(tmp_path: Path) -> None:
    data = tmp_path / "data"
    write_audit(data)
    assert statuses(run_doctor(tmp_path, probe_devices=False))["audit:chain"] == "ok"
    path = audit_files(data / "audit")[0][1]
    path.write_bytes(path.read_bytes().replace(b'"start"', b'"stop!"'))
    report = run_doctor(tmp_path, probe_devices=False)
    assert statuses(report)["audit:chain"] == "fail"
    assert message(report, "audit:chain") == "broken at seq 1"


# ---------------------------------------------------------------- a real-driver bench
def real_project(tmp_path: Path, **device_overrides: Any) -> Path:
    project = tmp_path / "real"
    shutil.copytree(ROOT / "examples" / "real-bench-template", project)
    bench = yaml.safe_load((project / "bench.yaml").read_text())
    bench["devices"]["psu1"]["connection"]["resource"] = "TCPIP0::localhost::inst0::INSTR"
    bench["devices"]["psu1"]["expect_identity"] = "^ACME,PSU-3000"
    bench["devices"]["can0"]["connection"] = {"interface": "virtual", "channel": "bw-doc-real"}
    bench["devices"]["relays"]["connection"] = {"transport": "tcp", "host": "127.0.0.1:1"}
    bench["devices"]["dut_console"]["connection"] = {"port": "loop://"}
    bench["actions"]["flash_ecu"]["argv"][0] = "/nonexistent/flash"
    bench["actions"]["flash_ecu"]["allowed_executables"] = ["/nonexistent/flash"]
    for key, value in device_overrides.items():
        bench["devices"]["psu1"][key] = value
    (project / "bench.yaml").write_text(yaml.safe_dump(bench, sort_keys=False))
    return project


def test_real_bench_reports_each_device(tmp_path: Path) -> None:
    import logging

    logging.getLogger("pymodbus").setLevel(logging.CRITICAL)
    shutil.copy(VISA_FILE, tmp_path / "psu.yaml")
    project = real_project(tmp_path)
    report = doctor(
        project / "bench.yaml",
        project / "policy.yaml",
        tmp_path / "data",
        visa_backend=f"{tmp_path / 'psu.yaml'}@sim",
    )
    s = statuses(report)
    assert s["device:psu1"] == "ok"
    assert s["device:psu1 identity"] == "ok"
    assert s["device:psu1 profile"] == "warn"  # generic_scpi_psu is verified: false
    assert message(report, "device:psu1 protection") == "native protection: OVP"
    levels = message(report, "device:psu1.ch1 levels")
    assert levels.startswith("OVP 33 V (switched off)")  # OFF at power-on; doctor never writes
    assert "programmed and switched on before the first actuation" in levels
    assert s["device:can0"] == "ok"
    assert s["device:dut_console"] == "ok"
    assert s["device:relays"] == "fail"  # nothing listens on 127.0.0.1:1
    assert s["actions:flash_ecu"] == "fail"
    assert not report.ok


def test_unpinned_identity_and_unsupported_protection_warn(tmp_path: Path) -> None:
    shutil.copy(VISA_FILE, tmp_path / "psu.yaml")
    project = real_project(tmp_path, native_protection={"mode": "unsupported"})
    bench = yaml.safe_load((project / "bench.yaml").read_text())
    del bench["devices"]["psu1"]["expect_identity"]
    (project / "bench.yaml").write_text(yaml.safe_dump(bench, sort_keys=False))
    report = doctor(
        project / "bench.yaml",
        project / "policy.yaml",
        tmp_path / "data",
        visa_backend=f"{tmp_path / 'psu.yaml'}@sim",
    )
    s = statuses(report)
    assert s["device:psu1 identity"] == "warn"
    assert s["device:psu1 protection"] == "warn"


def test_missing_extra_fails_the_package_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib.metadata
    import importlib.util

    import benchwarden.services.bench as svc

    real_version = importlib.metadata.version

    def version(dist: str) -> str:
        if dist in ("pyvisa", "cantools"):
            raise importlib.metadata.PackageNotFoundError(dist)
        return real_version(dist)

    real_spec = importlib.util.find_spec
    monkeypatch.setattr(svc.importlib.metadata, "version", version)
    monkeypatch.setattr(
        importlib.util, "find_spec", lambda n, *a: None if n == "pyvisa" else real_spec(n, *a)
    )
    project = real_project(tmp_path)
    report = doctor(project / "bench.yaml", project / "policy.yaml", tmp_path / "data")
    s = statuses(report)
    assert s["packages:pyvisa"] == "fail"
    assert s["packages:cantools"] == "skip"  # optional and unused
    assert s["device:psu1"] == "fail"
    assert "benchwarden[visa]" in message(report, "device:psu1")


def test_psu_without_ovp_capability_fails() -> None:
    from benchwarden.drivers.base import PsuCapabilities
    from benchwarden.services.bench import _probe_psu

    class NoOvp:
        capabilities = PsuCapabilities(channels=("ch1",), ovp=False)

    report = DoctorReport()
    device = sim_bench().devices["psu1"]
    _probe_psu(report, "psu1", device, NoOvp(), load_profiles(SIM))  # type: ignore[arg-type]
    assert statuses(report)["device:psu1 protection"] == "fail"


# ---------------------------------------------------------------- the CLI
def invoke(tmp_path: Path, *args: str) -> Any:
    return runner.invoke(
        app,
        [
            "--data-dir",
            str(tmp_path / "data"),
            "doctor",
            "--bench",
            str(SIM / "bench.yaml"),
            "--policy",
            str(SIM / "policy.yaml"),
            *args,
        ],
    )


def test_cli_on_the_sim_bench(tmp_path: Path) -> None:
    result = invoke(tmp_path)
    assert result.exit_code == 0, result.output
    assert "  [ok  ] psu1 identity: BenchWarden,SimPSU,SIM0001,0.1" in result.output
    assert result.output.rstrip().endswith("Nothing was actuated.")


def test_cli_json(tmp_path: Path) -> None:
    result = invoke(tmp_path, "--json", "--no-devices")
    data = json.loads(result.output)
    assert data["ok"] is True
    assert {"area", "name", "status", "message", "hint"} <= set(data["checks"][0])


def test_cli_failure_exit_code_and_hints(tmp_path: Path) -> None:
    write_audit(tmp_path / "data")
    path = audit_files(tmp_path / "data" / "audit")[0][1]
    path.write_bytes(path.read_bytes().replace(b'"start"', b'"stop!"'))
    result = invoke(tmp_path, "--no-devices")
    assert result.exit_code == 1
    assert "  [FAIL] chain: broken at seq 1" in result.output
    assert "Hint: Run benchwarden audit verify for details." in result.output


def test_cli_invalid_config_exits_2(tmp_path: Path) -> None:
    bench = tmp_path / "bench.yaml"
    bench.write_text("kind: Bench\nversion: 1\n")
    result = runner.invoke(app, ["doctor", "--bench", str(bench), "--policy", str(bench)])
    assert result.exit_code == 2


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pid check")
def test_cli_skips_devices_while_a_server_runs(tmp_path: Path) -> None:
    run_dir = tmp_path / "data" / "run"
    run_dir.mkdir(parents=True)
    (run_dir / "server.json").write_text(json.dumps({"pid": os.getpid()}))
    result = invoke(tmp_path)
    assert "not probed: a BenchWarden server" in result.output

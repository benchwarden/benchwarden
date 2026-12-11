"""sim.serial (boot log) and sim.flasher (a real subprocess) (DRV-3)."""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from benchwarden.drivers.base import SerialPort
from benchwarden.drivers.sim.ecu import EcuState
from benchwarden.drivers.sim.flasher import flash, main, version_from_image
from benchwarden.errors import ExecutionError

from .conftest import TO, Sim


def test_serial_conforms(sim: Sim) -> None:
    assert isinstance(sim.serial, SerialPort)
    assert sim.serial.device_id == "dut_console"
    with pytest.raises(ExecutionError, match="identity is not supported"):
        sim.serial.identity(timeout=TO)


def test_read_returns_the_boot_log_once(sim: Sim) -> None:
    sim.power_up()
    sim.advance(0.3)
    got = sim.serial.read(0.0, 4096, None, timeout=TO)
    assert got.text.splitlines() == [
        "SimECU bootloader",
        "BOOT fw=4.2.0",
        "INIT CAN 500k OK",
        "APP RUNNING",
    ]
    assert (got.matched, got.truncated) == (None, False)
    assert sim.serial.read(0.0, 4096, None, timeout=TO).text == ""


def test_read_is_bounded_and_leaves_the_rest(sim: Sim) -> None:
    sim.power_up()
    sim.advance(0.3)
    first = sim.serial.read(1.0, 10, None, timeout=TO)
    assert first.text == "SimECU boo"
    assert first.truncated
    assert sim.serial.read(0.0, 4096, None, timeout=TO).text.startswith("tloader\n")


def test_read_with_pattern_returns_as_soon_as_it_matches(sim: Sim) -> None:
    sim.power_up()

    def boot_later() -> None:
        time.sleep(0.05)
        sim.advance(0.3)

    threading.Thread(target=boot_later).start()
    start = time.monotonic()
    got = sim.serial.read(2.0, 4096, r"BOOT fw=(\d+\.\d+\.\d+)", timeout=2.0)
    assert time.monotonic() - start < 1.0
    assert got.matched
    assert "BOOT fw=4.2.0" in got.text


def test_read_with_pattern_that_never_matches(sim: Sim) -> None:
    got = sim.serial.read(0.05, 100, "APP RUNNING", timeout=TO)
    assert (got.text, got.matched) == ("", False)


def test_write_is_recorded(sim: Sim) -> None:
    sim.serial.write(b"help\n", timeout=TO)
    assert sim.world.console("dut_console").written == [b"help\n"]
    assert sim.world.calls[-1].method == "write" and sim.world.calls[-1].actuation


@pytest.mark.parametrize(("duration", "max_bytes"), [(1.0, 0), (-1.0, 10)])
def test_bad_read_arguments(sim: Sim, duration: float, max_bytes: int) -> None:
    with pytest.raises(ExecutionError):
        sim.serial.read(duration, max_bytes, None, timeout=TO)


def test_console_write_to_a_missing_console_is_a_no_op(sim: Sim) -> None:
    sim.world.console_write("nope", "x")


# ---------------------------------------------------------------- flasher
@pytest.mark.parametrize(
    ("name", "version"),
    [("fw-4.2.1.hex", "4.2.1"), ("ecu_10.0.3_release.bin", "10.0.3"), ("fw.hex", None)],
)
def test_version_from_image(name: str, version: str | None) -> None:
    assert version_from_image(Path(name)) == version


def test_flash_writes_the_firmware_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    image = tmp_path / "fw-4.2.1.hex"
    image.write_text(":00000001FF\n")
    assert flash(image, tmp_path / "data", 0.0) == 0
    assert (tmp_path / "data" / "sim" / "ecu_firmware.txt").read_text() == "4.2.1\n"
    out = capsys.readouterr().out
    assert "SimFlasher: 100 %" in out and "done" in out


def test_flash_rejects_bad_images(tmp_path: Path) -> None:
    assert flash(tmp_path / "fw.hex", tmp_path, 0.0) == 2
    assert flash(tmp_path / "fw-1.2.3.hex", tmp_path, 0.0) == 2  # missing


def test_flash_reports_write_errors(tmp_path: Path) -> None:
    image = tmp_path / "fw-1.2.3.hex"
    image.write_text("x")
    blocker = tmp_path / "data"
    blocker.write_text("not a directory")
    assert flash(image, blocker, 0.0) == 1


def test_main_arguments(tmp_path: Path) -> None:
    image = tmp_path / "fw-4.2.1.hex"
    image.write_text("x")
    assert main(["--image", str(image), "--data-dir", str(tmp_path), "--delay", "0"]) == 0
    assert main(["--image", str(image)]) == 2
    assert main(["--image", str(image), "--data-dir", str(tmp_path), "--delay", "-1"]) == 2
    assert main(["--help"]) == 0


@pytest.mark.slow
def test_flasher_as_a_subprocess_then_the_ecu_boots_the_new_version(sim: Sim) -> None:
    image = sim.data_dir.parent / "firmware" / "fw-4.2.1.hex"
    image.parent.mkdir()
    image.write_text(":00000001FF\n")
    module = "benchwarden.drivers.sim.flasher"
    argv = [sys.executable, "-m", module, "--image", str(image)]
    argv += ["--data-dir", str(sim.data_dir), "--delay", "0.1"]
    proc = subprocess.run(argv, capture_output=True, text=True, timeout=20, check=False)  # noqa: S603 - fixed argv
    assert proc.returncode == 0, proc.stderr
    assert "fw 4.2.1 written" in proc.stdout
    sim.power_up()
    sim.advance(0.3)
    assert sim.world.ecu("ecu").state is EcuState.RUNNING
    assert sim.world.ecu("ecu").firmware == "4.2.1"


def test_a_cancelled_sim_read_ends_at_once(sim: Sim) -> None:
    """Phase 8 audit, finding 1."""
    from benchwarden.errors import ExecCode, ExecutionError

    with pytest.raises(ExecutionError) as err:
        sim.serial.read(5.0, 100, "never", timeout=6.0, cancelled=lambda: True)
    assert err.value.code is ExecCode.CANCELLED

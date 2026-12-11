"""Emulated firmware on the simulated SN-B board (ADR-0029): the emulator process follows the
board's power, its UART is relayed to the console, and failures leave the board silent, never
raise. The emulator is a Python stand-in (tests/fixtures/sim/fake_emulator.py) that speaks the
firmware's protocol over the same TCP relay QEMU offers; a real QEMU run is in tests/e2e.

Real time: the relay connects over a socket, so the tests poll with short real sleeps while the
world ticks on its fake clock.
"""

from __future__ import annotations

import contextlib
import gzip
import socket
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from benchwarden.clock import FakeClock
from benchwarden.config.bench import EMULATORS, Bench, SimFirmware
from benchwarden.config.loader import load_file, load_profiles
from benchwarden.drivers.registry import DriverContext, build_drivers
from benchwarden.drivers.sim.emulator import (
    EmulatedFirmware,
    build_argv,
    default_executable,
    resolve_executable,
)
from benchwarden.drivers.sim.psu import SimPsu
from benchwarden.drivers.sim.sensor_node import BoardState, SimSensorNode
from benchwarden.drivers.sim.serial import SimSerialPort
from benchwarden.drivers.sim.world import SimWorld

ROOT = Path(__file__).resolve().parents[3]
SNB = ROOT / "examples" / "sensor-node-bench"
FAKE = ROOT / "tests" / "fixtures" / "sim" / "fake_emulator.py"
T0 = datetime(2026, 11, 11, 9, 0, tzinfo=UTC)
TO = 1.0
IMAGE = b"\xe9SN-B flash image (not a real one)" + bytes(64)


def fake_argv(*extra: str) -> list[str]:
    return [str(FAKE), "--chip", "{chip}", "--image", "{image}", "--port", "{uart_port}", *extra]


def wait_for(condition: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.02)
    raise AssertionError("condition not met in time")


@dataclass
class Board:
    world: SimWorld
    clock: FakeClock
    psu: SimPsu
    console: SimSerialPort
    data_dir: Path

    @property
    def node(self) -> SimSensorNode:
        return self.world.sensor_node("snb")

    @property
    def firmware(self) -> EmulatedFirmware:
        assert self.node.firmware is not None
        return self.node.firmware

    def supply(self, volts: float, on: bool = True) -> None:
        self.psu.set("ch1", volts, 0.25, timeout=TO)
        self.psu.output("ch1", on, timeout=TO)
        self.world.tick()

    def settle(self, state: BoardState, timeout: float = 5.0) -> None:
        """Tick the world (fake clock) until the board reaches `state` (real-time wait)."""

        def reached() -> bool:
            self.clock.advance(0.01)
            self.world.tick()
            return self.node.state is state

        try:
            wait_for(reached, timeout)
        except AssertionError:
            fw = self.node.firmware
            log = fw.work_dir / "emulator.log" if fw is not None else None
            text = log.read_text(errors="replace") if log and log.is_file() else "(no log)"
            raise AssertionError(f"board not {state.name}; emulator.log:\n{text}") from None

    def read_until(self, text: str, timeout: float = 5.0) -> str:
        got = ""

        def seen() -> bool:
            nonlocal got
            got += self.console.read(0.05, 65536, None, timeout=TO).text
            return text in got

        wait_for(seen, timeout)
        return got

    def send(self, line: str) -> None:
        self.console.write((line + "\n").encode(), timeout=TO)
        self.world.tick()


@contextlib.contextmanager
def make_board(
    tmp_path: Path, *, image_name: str = "flash.bin", **firmware: Any
) -> Iterator[Board]:
    bench_dir = tmp_path / "bench"
    bench_dir.mkdir()
    image = bench_dir / image_name
    if image_name.endswith(".gz"):
        image.write_bytes(gzip.compress(IMAGE))
    else:
        image.write_bytes(IMAGE)
    data = yaml.safe_load((SNB / "bench.yaml").read_text(encoding="utf-8"))
    data["devices"]["snb"]["sim"]["firmware"] = {
        "image": image_name,
        "executable": sys.executable,
        "argv": fake_argv(),
        "boot_timeout": "3s",
        **firmware,
    }
    (bench_dir / "bench.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")
    for name in ("policy.yaml",):
        (bench_dir / name).write_bytes((SNB / name).read_bytes())
    bench = load_file(bench_dir / "bench.yaml", Bench).model
    clock = FakeClock(T0, mono=50.0)
    profiles = load_profiles(SNB)
    data_dir = tmp_path / "data"
    world = SimWorld.from_bench(bench, profiles, clock, data_dir, bench_dir=bench_dir)
    built = build_drivers(DriverContext(bench, profiles, bench_dir, data_dir, world, clock))
    psu, console = built.drivers["psu1"], built.drivers["console"]
    assert isinstance(psu, SimPsu) and isinstance(console, SimSerialPort)
    try:
        yield Board(world, clock, psu, console, data_dir)
    finally:
        world.close()


@pytest.fixture
def board(tmp_path: Path) -> Iterator[Board]:
    with make_board(tmp_path) as made:
        yield made


# ---------------------------------------------------------------------------- power and boot
def test_power_on_starts_the_emulator_and_the_firmware_boot_line_arrives(board: Board) -> None:
    assert board.node.state.value == "off" and board.firmware.starts == 0
    board.supply(12.0)
    assert board.node.state.value == "booting"  # until the emulator's UART is up
    board.settle(BoardState.RUNNING)
    assert board.firmware.running and board.firmware.connected
    assert "SN-B boot ok" in board.read_until("SN-B boot ok")
    assert board.node.boots == 1 and board.firmware.error is None
    assert (board.data_dir / "sim" / "snb" / "flash.bin").read_bytes() == IMAGE
    assert (board.data_dir / "sim" / "snb" / "emulator.log").is_file()


def test_the_firmware_answers_and_the_model_follows_the_mode(board: Board) -> None:
    board.supply(12.0)
    board.settle(BoardState.RUNNING)
    board.read_until("SN-B boot ok")
    board.send("version")
    assert "SN-B fw 2.1.0-rc1" in board.read_until("SN-B fw")
    board.send("mode active")
    board.read_until("MODE ACTIVE")
    assert board.node.mode == "active"  # the current draw follows the firmware's mode
    board.send("selftest")
    board.read_until("SELFTEST PASS")
    board.send("frobnicate")
    board.read_until("ERR unknown command")
    assert board.node.commands == ["version", "mode active", "selftest", "frobnicate"]


def test_power_off_kills_the_emulator_and_power_on_boots_it_again(board: Board) -> None:
    board.supply(12.0)
    board.settle(BoardState.RUNNING)
    board.read_until("SN-B boot ok")
    board.supply(12.0, on=False)
    assert board.node.state is BoardState.OFF
    wait_for(lambda: not board.firmware.running)
    board.send("version")  # lost: the board is off
    board.supply(12.0)
    board.settle(BoardState.RUNNING)
    assert "SN-B boot ok" in board.read_until("SN-B boot ok")
    assert board.node.boots == 2 and board.firmware.starts == 2
    assert board.node.commands == []


def test_a_slow_connect_is_not_given_up_while_the_emulator_accepts_it(
    board: Board, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows retries a refused loopback connect after about 500 ms. A connect given up at that
    moment is still accepted by the emulator, which then loses its only relay connection."""
    connect = socket.create_connection
    handshake_s = 0.6

    def windows_like(address: tuple[str, int], timeout: float) -> socket.socket:
        began = time.monotonic()
        while True:
            try:
                sock = connect(address, timeout=timeout)
                break
            except ConnectionRefusedError:
                if time.monotonic() - began > 2.0:
                    raise
                time.sleep(0.02)
        if timeout < handshake_s:  # the caller gave up, but the emulator has accepted
            sock.close()
            raise TimeoutError("timed out")
        return sock

    monkeypatch.setattr(socket, "create_connection", windows_like)
    board.supply(12.0)
    board.settle(BoardState.RUNNING)
    assert "SN-B boot ok" in board.read_until("SN-B boot ok")
    assert board.firmware.error is None


def test_a_gz_image_is_unpacked_once_per_bench_start(tmp_path: Path) -> None:
    with make_board(tmp_path, image_name="flash.bin.gz") as board:
        board.supply(12.0)
        board.settle(BoardState.RUNNING)
        work = board.data_dir / "sim" / "snb" / "flash.bin"
        assert work.read_bytes() == IMAGE
        first = work.stat().st_mtime_ns
        board.supply(12.0, on=False)
        wait_for(lambda: not board.firmware.running)
        board.supply(12.0)
        board.settle(BoardState.RUNNING)
        assert work.stat().st_mtime_ns == first  # the firmware's flash persists across cycles


def test_world_close_stops_the_emulator(tmp_path: Path) -> None:
    with make_board(tmp_path) as board:
        board.supply(12.0)
        board.settle(BoardState.RUNNING)
        firmware = board.firmware
        board.world.close()
        assert not firmware.running and not firmware.connected
    assert not firmware.running  # closing again is harmless


def test_a_relative_data_dir_still_gives_the_emulator_absolute_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`benchwarden --data-dir data serve` hands the world a relative data directory; the
    emulator runs with its work directory as cwd, so the image path must be absolute."""
    monkeypatch.chdir(tmp_path)
    bench_dir = tmp_path / "bench"
    bench_dir.mkdir()
    (bench_dir / "flash.bin").write_bytes(IMAGE)
    data = yaml.safe_load((SNB / "bench.yaml").read_text(encoding="utf-8"))
    data["devices"]["snb"]["sim"]["firmware"] = {
        "image": "flash.bin",
        "executable": sys.executable,
        "argv": fake_argv(),
        "boot_timeout": "3s",
    }
    (bench_dir / "bench.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")
    bench = load_file(bench_dir / "bench.yaml", Bench).model
    clock = FakeClock(T0, mono=50.0)
    world = SimWorld.from_bench(
        bench, load_profiles(SNB), clock, Path("data"), bench_dir=Path("bench")
    )
    built = build_drivers(
        DriverContext(bench, load_profiles(SNB), bench_dir, Path("data"), world, clock)
    )
    psu, console = built.drivers["psu1"], built.drivers["console"]
    assert isinstance(psu, SimPsu) and isinstance(console, SimSerialPort)
    try:
        board = Board(world, clock, psu, console, tmp_path / "data")
        board.supply(12.0)
        board.settle(BoardState.RUNNING)
        assert board.firmware.work_dir.is_absolute()
        assert "SN-B boot ok" in board.read_until("SN-B boot ok")
    finally:
        world.close()


# ---------------------------------------------------------------------------- failures
def test_a_missing_emulator_leaves_the_board_booting_and_silent(tmp_path: Path) -> None:
    with make_board(tmp_path, executable="no-such-emulator-xyz") as board:
        board.supply(12.0)
        wait_for(lambda: board.firmware.error is not None)
        assert "not found" in (board.firmware.error or "")
        board.clock.advance(1.0)
        board.world.tick()
        assert board.node.state is BoardState.BOOTING and not board.firmware.running
        assert board.console.read(0.0, 65536, None, timeout=TO).text == ""


def test_an_emulator_that_exits_early_is_reported(tmp_path: Path) -> None:
    with make_board(tmp_path, argv=fake_argv("--exit-early")) as board:
        board.supply(12.0)
        wait_for(lambda: board.firmware.error is not None)
        assert "exited with code 3" in (board.firmware.error or "")
        assert board.node.state is BoardState.BOOTING
        log = (board.data_dir / "sim" / "snb" / "emulator.log").read_text(encoding="utf-8")
        assert "exiting early" in log


def test_an_emulator_that_never_opens_its_uart_times_out(tmp_path: Path) -> None:
    sleeper = tmp_path / "sleep.py"
    sleeper.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
    argv = [str(sleeper)]
    with make_board(tmp_path, argv=argv, boot_timeout="500ms") as board:
        board.supply(12.0)
        wait_for(lambda: board.firmware.error is not None, timeout=5.0)
        assert "did not open its UART within 0.5 s" in (board.firmware.error or "")
        wait_for(lambda: not board.firmware.running)


# ---------------------------------------------------------------------------- config and argv
def test_argv_placeholders_are_checked_at_load() -> None:
    with pytest.raises(ValidationError, match="unknown placeholder"):
        SimFirmware(image="fw.bin", argv=["--port", "{uart_prot}"])
    ok = SimFirmware(image="fw.bin", argv=["--chip", "{chip}", "x={image}:{uart_port}"])
    assert ok.emulator == "qemu" and ok.boot_timeout.seconds == 10.0


def test_default_executables_and_argv_templates(tmp_path: Path) -> None:
    qemu = SimFirmware(image="fw.bin")
    assert default_executable(qemu) == "qemu-system-xtensa"
    assert default_executable(SimFirmware(image="fw.bin", chip="esp32c3")) == "qemu-system-riscv32"
    assert default_executable(SimFirmware(image="fw.bin", emulator="esp-emu")) == "esp-emu"
    argv = build_argv(qemu, Path("/opt/qemu-system-xtensa"), tmp_path / "flash.bin", 5555)
    assert argv[:3] == [str(Path("/opt/qemu-system-xtensa")), "-nographic", "-machine"]
    assert "esp32" in argv and f"file={tmp_path / 'flash.bin'},if=mtd,format=raw" in argv
    assert "tcp:127.0.0.1:5555,server=on,wait=on" in argv
    assert argv[1:] == [
        a.replace("{chip}", "esp32")
        .replace("{image}", str(tmp_path / "flash.bin"))
        .replace("{uart_port}", "5555")
        for a in EMULATORS["qemu"][1]
    ]
    esp = SimFirmware(image="fw.bin", emulator="esp-emu", chip="esp32c3")
    assert build_argv(esp, Path("esp-emu"), Path("f.bin"), 7)[1:] == [
        "--chip", "esp32c3", "--firmware", "f.bin", "--uart-tcp", "127.0.0.1:7"
    ]  # fmt: skip


def test_executable_resolution(tmp_path: Path) -> None:
    assert (
        resolve_executable(SimFirmware(image="fw.bin", executable="no-such-xyz"), tmp_path) is None
    )
    here = resolve_executable(SimFirmware(image="fw.bin", executable=sys.executable), tmp_path)
    assert here is not None and here.is_file()
    local = tmp_path / "tools" / "emu"
    local.parent.mkdir()
    local.write_text("#!/bin/sh\n", encoding="utf-8")
    rel = resolve_executable(SimFirmware(image="fw.bin", executable="tools/emu"), tmp_path)
    assert rel == local.resolve()
    assert (
        resolve_executable(SimFirmware(image="fw.bin", executable="tools/nope"), tmp_path) is None
    )

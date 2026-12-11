"""An emulated microcontroller running real firmware: the digital half of a simulated board
(ADR-0029, `sim.sensor_node` with `firmware:`).

`EmulatedFirmware` owns one emulator process per board (Espressif's QEMU fork or esp-emu).
Power on starts it, connects to its UART0 TCP port and relays bytes both ways: what the bench
writes to the board's console goes to the firmware, what the firmware prints goes to the console
buffer the bench reads. Power off kills the process, as a power cut would; the next power-on
starts it again and the firmware boots again. The flash image is copied (and gunzipped if it
ends in `.gz`) into the data directory once per bench start, so the firmware's own flash writes
persist across power cycles like real flash and the packaged image is never modified.

The process is started as an argv list, never a shell (INV-11): the executable is a name
resolved on PATH or a path, the arguments come from the bench file's template with the
placeholders `{chip}`, `{image}` and `{uart_port}` filled in by BenchWarden, and the child runs
with an environment of PATH only. Its stdout and stderr go to `emulator.log` next to the image
(in stdio mode nothing may reach our stdout). QEMU is started with `wait=on` on the serial
port, so the guest only boots once the relay is connected and no boot output is lost.

Nothing here raises into the world tick: a missing executable, a process that exits early or
one that does not open its UART within `boot_timeout` leaves the board "booting" with a silent
UART and logs an error. `benchwarden validate` and `benchwarden doctor` report the image and the
executable before a run.
"""

from __future__ import annotations

import contextlib
import gzip
import logging
import os
import shutil
import socket
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path

from benchwarden.config.bench import (
    EMULATORS,
    PLACEHOLDER_RE,
    SimFirmware,
    default_emulator_executable,
)

log = logging.getLogger(__name__)

CONNECT_POLL_S = 0.05
SOCKET_TIMEOUT_S = 0.5
STOP_GRACE_S = 1.0
READ_CHUNK = 4096

default_executable = default_emulator_executable


def resolve_executable(config: SimFirmware, base_dir: Path) -> Path | None:
    """The emulator binary as a path: a bare name is looked up on PATH, anything with a
    directory part is taken relative to the bench file. None if it is not there."""
    name = config.executable or default_executable(config)
    if os.sep in name or (os.altsep is not None and os.altsep in name):
        path = (base_dir / name).resolve()
        return path if path.is_file() else None
    found = shutil.which(name)
    return Path(found).resolve() if found else None


def build_argv(config: SimFirmware, executable: Path, image: Path, uart_port: int) -> list[str]:
    """The command line: argv[0] and the template's arguments with the placeholders filled."""
    values = {"chip": config.chip, "image": str(image), "uart_port": str(uart_port)}
    args = config.argv if config.argv is not None else EMULATORS[config.emulator][1]
    return [str(executable), *(PLACEHOLDER_RE.sub(lambda m: values[m.group(1)], a) for a in args)]


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class EmulatedFirmware:
    """One emulator process, started and stopped with the board's power."""

    def __init__(
        self,
        device_id: str,
        config: SimFirmware,
        base_dir: Path,
        work_dir: Path,
        on_output: Callable[[bytes], None],
    ) -> None:
        self.device_id = device_id
        self.config = config
        self.base_dir = base_dir.resolve()
        # Absolute: the process runs with this directory as its cwd, so a relative data
        # directory (`--data-dir data`) must never reach the emulator's command line.
        self.work_dir = work_dir.resolve()
        self._on_output = on_output
        self._lock = threading.Lock()
        self._generation = 0
        self._proc: subprocess.Popen[bytes] | None = None
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._image: Path | None = None
        self.error: str | None = None  # why the last start failed (doctor, tests)
        self.starts = 0

    # ------------------------------------------------------------------ queries
    @property
    def connected(self) -> bool:
        """The UART relay is up: the firmware is running and its output reaches the console."""
        with self._lock:
            return self._sock is not None

    @property
    def running(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def executable(self) -> Path | None:
        return resolve_executable(self.config, self.base_dir)

    def source_image(self) -> Path:
        return (self.base_dir / self.config.image).resolve()

    # ------------------------------------------------------------------ the image
    def prepare_image(self) -> Path:
        """The working copy of the flash image (made once per bench start). Raises OSError."""
        if self._image is not None and self._image.is_file():
            return self._image
        source = self.source_image()
        self.work_dir.mkdir(parents=True, exist_ok=True)
        target = self.work_dir / "flash.bin"
        if source.suffix == ".gz":
            with gzip.open(source, "rb") as src, target.open("wb") as dst:
                shutil.copyfileobj(src, dst)
        else:
            shutil.copyfile(source, target)
        self._image = target
        return target

    # ------------------------------------------------------------------ power
    def start(self) -> None:
        """Power on: start the process and the relay on a background thread. Returns at once."""
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return
            self._generation += 1
            generation = self._generation
            self.error = None
            self.starts += 1
        self._thread = threading.Thread(
            target=self._launch, args=(generation,), name=f"emu-{self.device_id}", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        """Power off: kill the process and drop the relay. Returns at once; a helper thread
        waits for the process to end."""
        with self._lock:
            self._generation += 1
            proc, sock = self._proc, self._sock
            self._proc, self._sock = None, None
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
            sock.close()
        if proc is not None and proc.poll() is None:
            proc.terminate()
            threading.Thread(target=self._reap, args=(proc,), daemon=True).start()

    def close(self) -> None:
        """Bench shutdown: stop and wait for the relay thread."""
        self.stop()
        thread = self._thread
        if thread is not None:
            thread.join(STOP_GRACE_S + 1.0)

    def write(self, data: bytes) -> None:
        """Bytes from the bench to the firmware's UART; dropped while the relay is down."""
        with self._lock:
            sock = self._sock
        if sock is None:
            return
        try:
            sock.sendall(data)
        except OSError as exc:
            log.warning("emulator %s: UART write failed: %s", self.device_id, exc)

    # ------------------------------------------------------------------ the process
    def _fail(self, generation: int, why: str) -> None:
        log.error("emulator %s: %s", self.device_id, why)
        with self._lock:
            if self._generation == generation:
                self.error = why

    def _launch(self, generation: int) -> None:
        executable = self.executable()
        if executable is None:
            wanted = self.config.executable or default_executable(self.config)
            self._fail(generation, f"emulator {wanted!r} not found")
            return
        try:
            image = self.prepare_image()
        except OSError as exc:
            self._fail(generation, f"flash image {self.config.image}: {exc}")
            return
        port = free_port()
        argv = build_argv(self.config, executable, image, port)
        env = {"PATH": os.environ.get("PATH", "")}
        if os.name == "nt":  # pragma: no cover - Windows needs it to load DLLs
            env["SYSTEMROOT"] = os.environ.get("SYSTEMROOT", "")
        try:
            with (self.work_dir / "emulator.log").open("ab") as logfile:
                logfile.write(f"\n== start {time.strftime('%Y-%m-%d %H:%M:%S')}: {argv}\n".encode())
                proc = subprocess.Popen(  # an argv list from the bench file, never a shell
                    argv,
                    stdin=subprocess.DEVNULL,
                    stdout=logfile,
                    stderr=subprocess.STDOUT,
                    cwd=self.work_dir,
                    env=env,
                )
        except OSError as exc:
            self._fail(generation, f"could not start {argv[0]}: {exc}")
            return
        with self._lock:
            if self._generation != generation:  # powered off while starting
                proc.terminate()
                threading.Thread(target=self._reap, args=(proc,), daemon=True).start()
                return
            self._proc = proc
        sock = self._connect(proc, port, generation)
        if sock is None:
            return
        with self._lock:
            if self._generation != generation:
                sock.close()
                return
            self._sock = sock
        self._relay(sock, generation)

    def _connect(
        self, proc: subprocess.Popen[bytes], port: int, generation: int
    ) -> socket.socket | None:
        deadline = time.monotonic() + self.config.boot_timeout.seconds
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                self._fail(
                    generation,
                    f"emulator exited with code {proc.returncode} before opening its UART "
                    "(see emulator.log)",
                )
                return None
            with self._lock:
                if self._generation != generation:
                    return None
            # One attempt may use all the time left. The emulator takes a single connection, and
            # Windows retries a refused loopback connect after ~500 ms: giving up early could
            # drop the connection the emulator has just accepted.
            left = max(deadline - time.monotonic(), CONNECT_POLL_S)
            try:
                sock = socket.create_connection(("127.0.0.1", port), timeout=left)
            except OSError:
                time.sleep(CONNECT_POLL_S)
                continue
            sock.settimeout(SOCKET_TIMEOUT_S)
            return sock
        self._fail(
            generation,
            f"emulator did not open its UART within {self.config.boot_timeout.seconds:g} s",
        )
        proc.terminate()
        threading.Thread(target=self._reap, args=(proc,), daemon=True).start()
        with self._lock:
            if self._proc is proc:
                self._proc = None
        return None

    def _relay(self, sock: socket.socket, generation: int) -> None:
        """The firmware's UART output into the console, until the relay is torn down."""
        while True:
            with self._lock:
                if self._generation != generation:
                    return
            try:
                data = sock.recv(READ_CHUNK)
            except TimeoutError:
                continue
            except OSError:
                return
            if not data:  # the emulator closed its end (exited)
                with self._lock:
                    if self._generation == generation and self._sock is sock:
                        self._sock = None
                return
            self._on_output(data)

    @staticmethod
    def _reap(proc: subprocess.Popen[bytes]) -> None:
        try:
            proc.wait(STOP_GRACE_S)
        except subprocess.TimeoutExpired:
            proc.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(STOP_GRACE_S)

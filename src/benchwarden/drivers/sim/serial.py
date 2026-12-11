"""Simulated serial console of a simulated DUT (sim.serial).

`read()` returns what the DUT printed since the last read: it waits (real time) until `pattern`
matches or `duration_s` passes, takes at most `max_bytes` and leaves the rest for the next read.
`write()` records what the bench sent. The sim ECU does not answer; the sim SN-B board
(`sim.sensor_node`) reads it as UART input and answers its commands.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from benchwarden import patterns
from benchwarden.clock import SystemClock
from benchwarden.drivers.base import (
    CANCEL_POLL_S,
    SerialCapabilities,
    SerialRead,
    driver_error,
    read_cancelled,
    unsupported,
)
from benchwarden.drivers.sim.world import SimWorld
from benchwarden.errors import ExecCode


class SimSerialPort:
    """A SerialPort backed by a SimWorld console."""

    def __init__(self, device_id: str, world: SimWorld) -> None:
        self._id = device_id
        self._world = world
        self._caps = SerialCapabilities(identity=False)
        self._wait_clock = SystemClock()  # read windows are real time, even on a fake world clock

    @property
    def device_id(self) -> str:
        return self._id

    @property
    def capabilities(self) -> SerialCapabilities:
        return self._caps

    def identity(self, *, timeout: float) -> str:
        raise unsupported(self._id, "identity")

    def write(self, data: bytes, *, timeout: float) -> None:
        self._world.before(self._id, "write", {"bytes": len(data)}, actuation=True)
        with self._world.lock:
            self._world.console(self._id).written.append(bytes(data))

    def read(
        self,
        duration_s: float,
        max_bytes: int,
        pattern: str | None,
        *,
        timeout: float,
        cancelled: Callable[[], bool] | None = None,
    ) -> SerialRead:
        self._world.before(
            self._id, "read", {"duration_s": duration_s, "max_bytes": max_bytes}, actuation=False
        )
        if max_bytes <= 0 or duration_s < 0:
            raise driver_error(
                ExecCode.DRIVER_PROTOCOL_ERROR, self._id, "max_bytes must be > 0, duration >= 0."
            )
        regex = patterns.compile_pattern(pattern) if pattern is not None else None
        wait = min(duration_s, timeout)
        clock = self._wait_clock
        with self._world.console_changed:
            console = self._world.console(self._id)
            deadline = clock.monotonic() + wait
            while True:
                text = bytes(console.buffer[:max_bytes]).decode("utf-8", errors="replace")
                matched = bool(_search(self._id, regex, text)) if regex is not None else None
                full = len(console.buffer) >= max_bytes
                remaining = deadline - clock.monotonic()
                if matched or full or remaining <= 0:
                    break
                if cancelled is not None and cancelled():
                    raise read_cancelled(self._id, "read")
                self._world.console_changed.wait(min(remaining, CANCEL_POLL_S))
            taken = min(len(console.buffer), max_bytes)
            truncated = len(console.buffer) > max_bytes
            del console.buffer[:taken]
        return SerialRead(text, matched, truncated)

    def close(self) -> None:
        """Nothing to release."""


def _search(device: str, compiled: Any, text: str) -> Any:
    """A bounded match (ADR-0022): a runaway pattern is a protocol error, never a frozen
    process."""
    try:
        return patterns.search(compiled, text)
    except patterns.PatternTooSlow as exc:
        raise driver_error(ExecCode.DRIVER_PROTOCOL_ERROR, device, str(exc)) from None

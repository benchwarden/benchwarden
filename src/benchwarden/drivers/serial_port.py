"""Serial port driver over pyserial (serial, DRV-11, SHOULD).

`port` may be a device (`/dev/ttyUSB1`, `COM3`) or any pyserial URL (`loop://` in tests).
`read()` collects bytes until `pattern` matches, `max_bytes` arrive or `duration_s` passes, in
short polls so the read window is honoured. pyserial errors map onto the driver codes.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from benchwarden import patterns
from benchwarden.clock import Clock, SystemClock
from benchwarden.config.bench import SerialConnection
from benchwarden.drivers.base import (
    SerialCapabilities,
    SerialRead,
    driver_error,
    driver_errors,
    read_cancelled,
    unsupported,
)
from benchwarden.errors import ExecCode

_POLL_S = 0.02


@contextmanager
def _serial_errors(device: str, action: str) -> Iterator[None]:
    import serial

    with driver_errors(device, action):
        try:
            yield
        except serial.SerialTimeoutException as exc:
            raise TimeoutError(str(exc)) from exc
        except serial.SerialException as exc:
            raise OSError(str(exc)) from exc


class SerialPortDriver:
    """A SerialPort over a pyserial port object."""

    def __init__(self, device_id: str, port: Any, *, clock: Clock | None = None) -> None:
        self._id = device_id
        self._port = port
        self._clock: Clock = clock or SystemClock()
        self._caps = SerialCapabilities(identity=False)

    @classmethod
    def open(cls, device_id: str, conn: SerialConnection) -> SerialPortDriver:
        """Open the port from bench.yaml fields. Raises DRIVER_IO_ERROR if it can't be opened."""
        import serial

        try:
            port = serial.serial_for_url(
                conn.port, baudrate=conn.baudrate, timeout=conn.timeout.seconds
            )
        except (serial.SerialException, OSError, ValueError) as exc:
            raise driver_error(
                ExecCode.DRIVER_IO_ERROR, device_id, f"cannot open {conn.port} ({exc})."
            ) from exc
        return cls(device_id, port)

    @property
    def device_id(self) -> str:
        return self._id

    @property
    def capabilities(self) -> SerialCapabilities:
        return self._caps

    def identity(self, *, timeout: float) -> str:
        raise unsupported(self._id, "identity")

    def write(self, data: bytes, *, timeout: float) -> None:
        with _serial_errors(self._id, "write"):
            self._port.write_timeout = timeout
            self._port.write(data)
            self._port.flush()

    def read(
        self,
        duration_s: float,
        max_bytes: int,
        pattern: str | None,
        *,
        timeout: float,
        cancelled: Callable[[], bool] | None = None,
    ) -> SerialRead:
        if max_bytes <= 0 or duration_s < 0:
            raise driver_error(
                ExecCode.DRIVER_PROTOCOL_ERROR, self._id, "max_bytes must be > 0, duration >= 0."
            )
        regex = patterns.compile_pattern(pattern) if pattern is not None else None
        deadline = self._clock.monotonic() + min(duration_s, timeout)
        buf = bytearray()
        matched: bool | None = None if regex is None else False
        with _serial_errors(self._id, "read"):
            self._port.timeout = _POLL_S
            while len(buf) < max_bytes:
                chunk = self._port.read(max_bytes - len(buf))
                buf.extend(chunk)
                if regex is not None and _search(self._id, regex, buf.decode("utf-8", "replace")):
                    matched = True
                    break
                if self._clock.monotonic() >= deadline:
                    break
                if cancelled is not None and cancelled():
                    raise read_cancelled(self._id, "read")
        return SerialRead(buf.decode("utf-8", errors="replace"), matched, len(buf) >= max_bytes)

    def close(self) -> None:
        with _serial_errors(self._id, "close"):
            self._port.close()


def _search(device: str, compiled: Any, text: str) -> Any:
    """A bounded match (ADR-0022): a runaway pattern is a protocol error, never a frozen
    process."""
    try:
        return patterns.search(compiled, text)
    except patterns.PatternTooSlow as exc:
        raise driver_error(ExecCode.DRIVER_PROTOCOL_ERROR, device, str(exc)) from None

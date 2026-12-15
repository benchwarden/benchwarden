"""Driver protocols: PowerSupply, RelayBoard, CanBus, SerialPort, Multimeter, ActionRunner (DRV-1,
DRV-9).

Every driver method is synchronous, runs on its device worker thread (drivers/worker.py) and takes
an explicit `timeout` in seconds. Drivers raise only `ExecutionError` with one of the driver codes
(`DRIVER_TIMEOUT`, `DRIVER_IO_ERROR`, `DRIVER_PROTOCOL_ERROR`, `DEVICE_FAULT`; actions also
`ACTION_*` and `CANCELLED`). `driver_errors()` maps library exceptions onto those codes.

Drivers do no policy: they do exactly what they are told. Only the executor, the safety runtime and
the monitor reach them, through a device worker and a ticket (INV-1).
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable

from benchwarden.errors import ExecCode, ExecutionError

RelayState = Literal["open", "closed"]
TraceFormat = Literal["asc", "blf"]


# ---------------------------------------------------------------------------- errors
CANCEL_POLL_S = 0.05  # long reads check their `cancelled` hook at least this often


def read_cancelled(device: str, what: str) -> ExecutionError:
    """The error of a read that a safe-state pass interrupted."""
    return driver_error(ExecCode.CANCELLED, device, f"{what} interrupted by safe-state.")


def driver_error(code: ExecCode, device: str, message: str) -> ExecutionError:
    """An ExecutionError whose message names the device."""
    return ExecutionError(code, f"{device}: {message}")


@contextmanager
def driver_errors(device: str, action: str) -> Iterator[None]:
    """Map library exceptions raised inside the block onto the driver error codes (DRV-9).

    `ExecutionError` passes through. Timeouts become DRIVER_TIMEOUT, OS/connection errors
    DRIVER_IO_ERROR, and malformed answers (ValueError, UnicodeError, KeyError, IndexError)
    DRIVER_PROTOCOL_ERROR. Anything else is left to the worker (INTERNAL_ERROR).
    """
    try:
        yield
    except ExecutionError:
        raise
    except TimeoutError as exc:
        raise driver_error(ExecCode.DRIVER_TIMEOUT, device, f"{action} timed out.") from exc
    except OSError as exc:
        raise driver_error(ExecCode.DRIVER_IO_ERROR, device, f"{action} failed: {exc}.") from exc
    except (ValueError, UnicodeError, KeyError, IndexError) as exc:
        raise driver_error(
            ExecCode.DRIVER_PROTOCOL_ERROR, device, f"{action} got an unexpected answer: {exc}."
        ) from exc


def unsupported(device: str, what: str) -> ExecutionError:
    return driver_error(ExecCode.DRIVER_PROTOCOL_ERROR, device, f"{what} is not supported.")


# ---------------------------------------------------------------------------- values
@dataclass(frozen=True, slots=True)
class PsuReadback:
    """Setpoints and output state as reported by the instrument."""

    voltage: float
    current_limit: float
    output: bool


@dataclass(frozen=True, slots=True)
class Measurement:
    voltage: float
    current: float


@dataclass(frozen=True, slots=True)
class Protection:
    """Programmed protection levels; None where the instrument has none (or none is set).

    `*_enabled` says whether the protection is switched on. None means "not reported" and never
    counts as on (ADR-0039)."""

    ovp: float | None
    ocp: float | None
    ovp_enabled: bool | None = None
    ocp_enabled: bool | None = None


@dataclass(frozen=True, slots=True)
class CanFrame:
    id: int
    data: bytes
    extended: bool = False
    fd: bool = False
    brs: bool = False
    timestamp: float = 0.0
    is_rx: bool = True
    is_error: bool = False


@dataclass(frozen=True, slots=True)
class IdRange:
    start: int
    end: int  # inclusive


IdFilter = Sequence[int | IdRange]


def id_matches(frame_id: int, ids: IdFilter | None) -> bool:
    """True if no filter is given or the id is listed or inside a listed range."""
    if ids is None:
        return True
    for item in ids:
        if isinstance(item, IdRange):
            if item.start <= frame_id <= item.end:
                return True
        elif frame_id == item:
            return True
    return False


@dataclass(frozen=True, slots=True)
class CanReceive:
    frames: tuple[CanFrame, ...]  # at most max_frames matching frames, in arrival order
    count_total: int  # matching frames seen during the window (may exceed len(frames))
    per_id: Mapping[int, int]
    dropped: int = 0  # frames lost because the receive queue overflowed


@dataclass(frozen=True, slots=True)
class TraceInfo:
    trace_id: str
    frames: int
    fmt: TraceFormat


@dataclass(frozen=True, slots=True)
class SerialRead:
    text: str
    matched: bool | None  # None when no pattern was given
    truncated: bool = False


DmmQuantity = Literal["dc_voltage"]


@dataclass(frozen=True, slots=True)
class DmmReading:
    """One meter reading at a test point, in SI units (`V` for dc_voltage)."""

    value: float
    unit: str


ActionState = Literal["running", "completed", "failed", "timeout", "cancelled"]


@dataclass(frozen=True, slots=True)
class ActionStatus:
    action_id: str
    name: str
    state: ActionState
    exit_code: int | None = None
    duration_ms: int | None = None
    output_tail: str = ""  # last <= 2 KiB of output (device_text)
    output_bytes: int = 0
    output_truncated: bool = False


# ---------------------------------------------------------------------------- capabilities
@dataclass(frozen=True, slots=True)
class PsuCapabilities:
    channels: tuple[str, ...]
    identity: bool = True
    readback: bool = True
    ovp: bool = False
    ocp: bool = False
    trip_query: bool = False


@dataclass(frozen=True, slots=True)
class RelayCapabilities:
    relays: tuple[str, ...]
    identity: bool = False
    readback: bool = False


@dataclass(frozen=True, slots=True)
class CanCapabilities:
    identity: bool = False
    fd: bool = False
    trace_formats: tuple[TraceFormat, ...] = ("asc", "blf")


@dataclass(frozen=True, slots=True)
class SerialCapabilities:
    identity: bool = False


@dataclass(frozen=True, slots=True)
class DmmCapabilities:
    points: tuple[str, ...]
    quantities: tuple[DmmQuantity, ...] = ("dc_voltage",)
    identity: bool = False


@dataclass(frozen=True, slots=True)
class ActionCapabilities:
    actions: tuple[str, ...] = field(default_factory=tuple)
    identity: bool = False


# ---------------------------------------------------------------------------- protocols
@runtime_checkable
class Driver(Protocol):
    """What every driver has. `identity()` raises DRIVER_PROTOCOL_ERROR if unsupported."""

    @property
    def device_id(self) -> str: ...

    def identity(self, *, timeout: float) -> str: ...

    def close(self) -> None: ...


@runtime_checkable
class PowerSupply(Driver, Protocol):
    @property
    def capabilities(self) -> PsuCapabilities: ...

    def set(self, channel: str, voltage: float, current_limit: float, *, timeout: float) -> None:
        """Program the voltage and current-limit setpoints (output state unchanged)."""
        ...

    def output(self, channel: str, enabled: bool, *, timeout: float) -> None: ...

    def read_back(self, channel: str, *, timeout: float) -> PsuReadback: ...

    def measure(self, channel: str, *, timeout: float) -> Measurement: ...

    def set_protection(
        self, channel: str, *, ovp: float | None, ocp: float | None, timeout: float
    ) -> None:
        """Program OVP and/or OCP and switch them on (None leaves that protection alone)."""
        ...

    def get_protection(self, channel: str, *, timeout: float) -> Protection: ...

    def protection_tripped(self, channel: str, *, timeout: float) -> bool | None:
        """True/False if the instrument reports a trip; None if it can't be queried."""
        ...


@runtime_checkable
class RelayBoard(Driver, Protocol):
    @property
    def capabilities(self) -> RelayCapabilities: ...

    def set(self, relay: str, state: RelayState, *, timeout: float) -> None: ...

    def get(self, relay: str, *, timeout: float) -> RelayState | None:
        """The read-back contact state, or None if the board can't report it."""
        ...


@runtime_checkable
class CanBus(Driver, Protocol):
    @property
    def capabilities(self) -> CanCapabilities: ...

    def send(self, frame: CanFrame, *, timeout: float) -> None: ...

    def periodic_start(
        self, frame: CanFrame, period_s: float, duration_s: float | None, *, timeout: float
    ) -> str:
        """Start a periodic transmission; returns its task id. Stops itself after duration_s."""
        ...

    def periodic_stop(self, task_id: str, *, timeout: float) -> bool:
        """Stop one task. False if it was unknown or had already stopped."""
        ...

    def periodic_stop_all(self, *, timeout: float) -> int:
        """Stop every periodic task; returns how many were running."""
        ...

    def periodic_count(self) -> int: ...

    def receive(
        self,
        duration_s: float,
        max_frames: int,
        ids: IdFilter | None,
        *,
        timeout: float,
        cancelled: Callable[[], bool] | None = None,
    ) -> CanReceive:
        """Frames that arrive during the next duration_s seconds, filtered and bounded. Checks
        `cancelled()` at least every `CANCEL_POLL_S` and then raises CANCELLED (a safe-state pass
        must never wait for a long read)."""
        ...

    def start_trace(self, sink: Any, fmt: TraceFormat) -> str:
        """Write every frame (rx and tx) to the file path `sink` until stopped."""
        ...

    def stop_trace(self, trace_id: str) -> TraceInfo: ...


@runtime_checkable
class SerialPort(Driver, Protocol):
    @property
    def capabilities(self) -> SerialCapabilities: ...

    def write(self, data: bytes, *, timeout: float) -> None: ...

    def read(
        self,
        duration_s: float,
        max_bytes: int,
        pattern: str | None,
        *,
        timeout: float,
        cancelled: Callable[[], bool] | None = None,
    ) -> SerialRead:
        """Read for up to duration_s (less if `pattern` matches), at most max_bytes. Checks
        `cancelled()` at least every `CANCEL_POLL_S` and then raises CANCELLED."""
        ...


@runtime_checkable
class Multimeter(Driver, Protocol):
    """A meter that reaches named test points through a scanner (ADR-0025)."""

    @property
    def capabilities(self) -> DmmCapabilities: ...

    def measure(self, point: str, quantity: DmmQuantity, *, timeout: float) -> DmmReading:
        """Route the scanner to `point` and take one reading. Never drives the point: in
        dc_voltage the meter input is high impedance."""
        ...


class OutputSink(Protocol):
    """Where an action's output goes. The runner calls `close()` once the process has ended."""

    def write(self, data: bytes) -> int: ...

    def close(self) -> None: ...


@runtime_checkable
class ActionRunner(Driver, Protocol):
    @property
    def capabilities(self) -> ActionCapabilities: ...

    def run(
        self,
        name: str,
        params: Mapping[str, Any],
        *,
        output: OutputSink | None,
        wait_s: float,
        timeout: float,
    ) -> ActionStatus:
        """Start a declared action and wait up to wait_s for it to finish."""
        ...

    def status(self, action_id: str) -> ActionStatus: ...

    def wait(self, action_id: str, timeout_s: float) -> ActionStatus: ...

    def cancel_all(self, *, timeout: float) -> int:
        """Kill every running action; returns how many were running."""
        ...

    def running(self) -> int: ...

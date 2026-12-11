"""CAN driver over python-can (`can`, and `sim.can` on the virtual interface) (DRV-6).

- **One reader thread per bus** drains the interface into a bounded queue (frames carry an
  increasing sequence number) and feeds any active trace writers. `receive()` takes the frames that
  arrive after it was called, so two consumers never split frames between them.
- `send()` and periodic tasks write their transmitted frames into active traces too (periodic
  frames through python-can's `modifier_callback`), so traces show both directions.
- Periodic tasks get ids `<device>-p<n>`. A task with a duration stops itself; `periodic_count()`
  counts only tasks still running.
- Traces: ASC (python-can `ASCWriter`) and BLF (`BLFWriter`) written to a file path; the caller
  registers the finished file as an artifact.
- python-can errors map onto the driver codes (DRV-9).
"""

from __future__ import annotations

import collections
import copy
import itertools
import logging
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import can
from can.util import channel2int

from benchwarden.clock import Clock, SystemClock
from benchwarden.config.bench import CanConnection
from benchwarden.drivers.base import (
    CANCEL_POLL_S,
    CanCapabilities,
    CanFrame,
    CanReceive,
    IdFilter,
    TraceFormat,
    TraceInfo,
    driver_error,
    id_matches,
    read_cancelled,
    unsupported,
)
from benchwarden.errors import ExecCode, ExecutionError

log = logging.getLogger(__name__)

QUEUE_FRAMES = 10_000
_READ_POLL_S = 0.05


class BusHooks(Protocol):
    """Called before every bus operation (the simulator records calls and injects faults)."""

    def before(self, method: str, args: Mapping[str, Any], *, actuation: bool) -> None: ...


def _to_message(frame: CanFrame) -> can.Message:
    return can.Message(
        arbitration_id=frame.id,
        data=frame.data,
        is_extended_id=frame.extended,
        is_fd=frame.fd,
        bitrate_switch=frame.brs,
    )


def _to_frame(msg: can.Message, *, is_rx: bool = True) -> CanFrame:
    return CanFrame(
        id=msg.arbitration_id,
        data=bytes(msg.data),
        extended=msg.is_extended_id,
        fd=msg.is_fd,
        brs=msg.bitrate_switch,
        timestamp=msg.timestamp,
        is_rx=is_rx,
        is_error=msg.is_error_frame,
    )


def _map_can_error(device: str, action: str, exc: Exception) -> ExecutionError:
    if isinstance(exc, can.CanTimeoutError | TimeoutError):
        return driver_error(ExecCode.DRIVER_TIMEOUT, device, f"{action} timed out.")
    return driver_error(ExecCode.DRIVER_IO_ERROR, device, f"{action} failed: {exc}.")


@dataclass
class _Task:
    task: Any  # can.broadcastmanager.CyclicSendTaskABC
    end: float | None  # monotonic end time for tasks with a duration


def _traceable(msg: can.Message) -> can.Message:
    """`msg` with a channel the trace formats can store. python-can takes the number at the end of
    the channel name and BLF keeps it (+1) in 16 bits, so a name such as
    /dev/tty.usbmodem1234561 made the writer refuse the frame. Such a frame gets the writer's
    default channel, as sent frames do."""
    number = channel2int(msg.channel)
    if number is None or 0 <= number < 0xFFFF:
        return msg
    clean = copy.copy(msg)
    clean.channel = None
    return clean


class _Trace:
    def __init__(self, trace_id: str, writer: can.Listener, fmt: TraceFormat) -> None:
        self.trace_id = trace_id
        self.writer = writer
        self.fmt = fmt
        self.frames = 0
        self.stopped = False
        self.lock = threading.Lock()

    def add(self, msg: can.Message) -> None:
        with self.lock:
            if self.stopped:  # a frame that raced stop_trace(): the file is already closed
                return
            self.writer.on_message_received(_traceable(msg))
            self.frames += 1

    def stop(self) -> None:
        with self.lock:
            self.stopped = True
            self.writer.stop()


class CanBusDriver:
    """A CanBus over one python-can bus. Thread-safe where the reader thread is involved."""

    def __init__(
        self,
        device_id: str,
        bus: can.BusABC,
        *,
        fd: bool = False,
        hooks: BusHooks | None = None,
        clock: Clock | None = None,
        queue_frames: int = QUEUE_FRAMES,
    ) -> None:
        self._id = device_id
        self._bus = bus
        self._hooks = hooks
        self._clock: Clock = clock or SystemClock()
        self._caps = CanCapabilities(identity=False, fd=fd)
        self._cond = threading.Condition()
        self._frames: collections.deque[tuple[int, CanFrame]] = collections.deque(
            maxlen=queue_frames
        )
        self._seq = 0
        self._tasks: dict[str, _Task] = {}
        self._task_ids = itertools.count(1)
        self._traces: dict[str, _Trace] = {}
        self._trace_ids = itertools.count(1)
        self._traces_lock = threading.Lock()
        self._closed = threading.Event()
        self._reader = threading.Thread(
            target=self._read_loop, name=f"can-{device_id}", daemon=True
        )
        self._reader.start()

    @classmethod
    def open(
        cls, device_id: str, conn: CanConnection, *, hooks: BusHooks | None = None
    ) -> CanBusDriver:
        """Open a bus from bench.yaml connection fields. Raises DRIVER_IO_ERROR on failure."""
        kwargs: dict[str, Any] = {"interface": conn.interface, "channel": conn.channel}
        if conn.bitrate is not None:
            kwargs["bitrate"] = conn.bitrate
        if conn.fd:
            kwargs["fd"] = True
        if conn.data_bitrate is not None:
            kwargs["data_bitrate"] = conn.data_bitrate
        if conn.app_name is not None:
            kwargs["app_name"] = conn.app_name
        try:
            bus = can.Bus(**kwargs)
        except (can.CanError, OSError, ValueError, ImportError) as exc:
            raise driver_error(
                ExecCode.DRIVER_IO_ERROR, device_id, f"cannot open CAN bus ({exc})."
            ) from exc
        return cls(device_id, bus, fd=conn.fd, hooks=hooks)

    # ------------------------------------------------------------------ Driver
    @property
    def device_id(self) -> str:
        return self._id

    @property
    def capabilities(self) -> CanCapabilities:
        return self._caps

    def identity(self, *, timeout: float) -> str:
        raise unsupported(self._id, "identity")

    # ------------------------------------------------------------------ hooks / reader
    def _before(self, method: str, actuation: bool, **args: Any) -> None:
        if self._hooks is not None:
            self._hooks.before(method, args, actuation=actuation)

    def _read_loop(self) -> None:
        while not self._closed.is_set():
            try:
                msg = self._bus.recv(timeout=_READ_POLL_S)
            except (can.CanError, OSError, ValueError) as exc:
                if self._closed.is_set():
                    return
                log.warning("can %s: receive failed: %s", self._id, exc)
                self._closed.wait(_READ_POLL_S)
                continue
            if msg is None:
                continue
            self._to_traces(msg)
            frame = _to_frame(msg)
            with self._cond:
                self._seq += 1
                self._frames.append((self._seq, frame))
                self._cond.notify_all()

    def _to_traces(self, msg: can.Message) -> None:
        with self._traces_lock:
            traces = list(self._traces.values())
        for trace in traces:
            try:
                trace.add(msg)
            except Exception:  # a broken trace file must never stop the reader or a send
                log.exception("can %s: writing to trace %s failed", self._id, trace.trace_id)

    def _tx_copy(self, msg: can.Message) -> can.Message:
        return can.Message(
            timestamp=self._clock.now_utc().timestamp(),
            arbitration_id=msg.arbitration_id,
            data=msg.data,
            is_extended_id=msg.is_extended_id,
            is_fd=msg.is_fd,
            bitrate_switch=msg.bitrate_switch,
            is_rx=False,
        )

    # ------------------------------------------------------------------ CanBus
    def send(self, frame: CanFrame, *, timeout: float) -> None:
        self._before("send", True, id=frame.id, data=frame.data.hex())
        msg = _to_message(frame)
        try:
            self._bus.send(msg, timeout=timeout)
        except (can.CanError, OSError, ValueError) as exc:
            raise _map_can_error(self._id, "send", exc) from exc
        self._to_traces(self._tx_copy(msg))

    def periodic_start(
        self, frame: CanFrame, period_s: float, duration_s: float | None, *, timeout: float
    ) -> str:
        self._before(
            "periodic_start",
            True,
            id=frame.id,
            data=frame.data.hex(),
            period_s=period_s,
            duration_s=duration_s,
        )
        if period_s <= 0:
            raise driver_error(ExecCode.DRIVER_PROTOCOL_ERROR, self._id, "period must be > 0.")
        msg = _to_message(frame)

        def on_send(sent: can.Message) -> None:
            self._to_traces(self._tx_copy(sent))

        try:
            task = self._bus.send_periodic(
                msg, period_s, duration=duration_s, store_task=False, modifier_callback=on_send
            )
        except (can.CanError, OSError, ValueError) as exc:
            raise _map_can_error(self._id, "periodic_start", exc) from exc
        task_id = f"{self._id}-p{next(self._task_ids)}"
        end = None if duration_s is None else self._clock.monotonic() + duration_s
        self._tasks[task_id] = _Task(task, end)
        return task_id

    def _running(self, entry: _Task) -> bool:
        if getattr(entry.task, "stopped", False):
            return False
        return entry.end is None or self._clock.monotonic() < entry.end

    def periodic_stop(self, task_id: str, *, timeout: float) -> bool:
        self._before("periodic_stop", True, task_id=task_id)
        entry = self._tasks.pop(task_id, None)
        if entry is None:
            return False
        was_running = self._running(entry)
        try:
            entry.task.stop()
        except (can.CanError, OSError, ValueError) as exc:
            raise _map_can_error(self._id, "periodic_stop", exc) from exc
        return was_running

    def periodic_stop_all(self, *, timeout: float) -> int:
        self._before("periodic_stop_all", True)
        count = 0
        errors: list[Exception] = []
        for task_id in list(self._tasks):
            entry = self._tasks.pop(task_id)
            count += self._running(entry)
            try:
                entry.task.stop()
            except (can.CanError, OSError, ValueError) as exc:  # keep stopping the others
                errors.append(exc)
        if errors:
            raise _map_can_error(self._id, "periodic_stop_all", errors[0]) from errors[0]
        return count

    def periodic_count(self) -> int:
        return sum(1 for entry in self._tasks.values() if self._running(entry))

    def receive(
        self,
        duration_s: float,
        max_frames: int,
        ids: IdFilter | None,
        *,
        timeout: float,
        cancelled: Callable[[], bool] | None = None,
    ) -> CanReceive:
        self._before("receive", False, duration_s=duration_s, max_frames=max_frames)
        if duration_s < 0 or max_frames < 0:
            raise driver_error(
                ExecCode.DRIVER_PROTOCOL_ERROR, self._id, "duration and max_frames must be >= 0."
            )
        deadline = self._clock.monotonic() + min(duration_s, timeout)
        with self._cond:
            cursor = self._seq
        kept: list[CanFrame] = []
        per_id: dict[int, int] = {}
        total = 0
        dropped = 0
        while True:
            with self._cond:
                remaining = deadline - self._clock.monotonic()
                while self._seq == cursor and remaining > 0:
                    if cancelled is not None and cancelled():
                        raise read_cancelled(self._id, "receive")
                    self._cond.wait(min(remaining, CANCEL_POLL_S))
                    remaining = deadline - self._clock.monotonic()
                new = self._since(cursor)
                if new and new[0][0] > cursor + 1:
                    dropped += new[0][0] - cursor - 1
                cursor = self._seq
            for _, frame in new:
                if id_matches(frame.id, ids):
                    total += 1
                    per_id[frame.id] = per_id.get(frame.id, 0) + 1
                    if len(kept) < max_frames:
                        kept.append(frame)
            if remaining <= 0:
                return CanReceive(tuple(kept), total, per_id, dropped)
            if cancelled is not None and cancelled():
                raise read_cancelled(self._id, "receive")

    def _since(self, cursor: int) -> list[tuple[int, CanFrame]]:
        """Queued frames newer than `cursor`, oldest first (condition held)."""
        out: list[tuple[int, CanFrame]] = []
        for item in reversed(self._frames):
            if item[0] <= cursor:
                break
            out.append(item)
        out.reverse()
        return out

    def start_trace(self, sink: Any, fmt: TraceFormat) -> str:
        """Start writing every frame to the file at `sink` (a path) in ASC or BLF format."""
        path = Path(sink)
        try:
            writer: can.Listener = can.ASCWriter(path) if fmt == "asc" else can.BLFWriter(path)
        except (OSError, ValueError) as exc:
            raise driver_error(
                ExecCode.DRIVER_IO_ERROR, self._id, f"cannot start a {fmt} trace ({exc})."
            ) from exc
        trace_id = f"{self._id}-t{next(self._trace_ids)}"
        with self._traces_lock:
            self._traces[trace_id] = _Trace(trace_id, writer, fmt)
        return trace_id

    def stop_trace(self, trace_id: str) -> TraceInfo:
        with self._traces_lock:
            trace = self._traces.pop(trace_id, None)
        if trace is None:
            raise driver_error(ExecCode.DRIVER_PROTOCOL_ERROR, self._id, f"no trace {trace_id}.")
        trace.stop()
        return TraceInfo(trace_id, trace.frames, trace.fmt)

    def close(self) -> None:
        """Stop periodic tasks and traces, stop the reader and shut the bus down."""
        for entry in self._tasks.values():
            try:
                entry.task.stop()
            except Exception:
                log.exception("can %s: stopping a periodic task failed", self._id)
        self._tasks.clear()
        for trace_id in list(self._traces):
            self.stop_trace(trace_id)
        self._closed.set()
        self._reader.join(timeout=1.0)
        try:
            self._bus.shutdown()
        except Exception:
            log.exception("can %s: bus shutdown failed", self._id)

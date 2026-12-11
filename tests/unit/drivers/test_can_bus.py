"""CAN driver on python-can's virtual interface: send, periodic, receive, traces (DRV-6)."""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import can
import pytest

from benchwarden.config.bench import CanConnection
from benchwarden.drivers.base import CanBus, CanFrame, IdRange
from benchwarden.drivers.can_bus import CanBusDriver
from benchwarden.errors import ExecCode, ExecutionError

from .conftest import TO, Sim


@pytest.fixture
def channel() -> str:
    return f"bw-can-{uuid.uuid4().hex[:8]}"


@pytest.fixture
def pair(channel: str) -> Iterator[tuple[CanBusDriver, can.BusABC]]:
    """The driver under test and a peer bus on the same virtual channel."""
    driver = CanBusDriver.open("can0", CanConnection(interface="virtual", channel=channel))
    peer = can.Bus(interface="virtual", channel=channel, receive_own_messages=False)
    yield driver, peer
    driver.close()
    peer.shutdown()


def peer_send(peer: can.BusABC, ids: list[int], delay: float = 0.02) -> threading.Thread:
    def run() -> None:
        time.sleep(delay)
        for i in ids:
            peer.send(can.Message(arbitration_id=i, data=[i & 0xFF], is_extended_id=i > 0x7FF))

    t = threading.Thread(target=run)
    t.start()
    return t


def test_conforms_and_has_no_identity(pair: tuple[CanBusDriver, can.BusABC]) -> None:
    driver, _ = pair
    assert isinstance(driver, CanBus)
    assert driver.device_id == "can0"
    assert driver.capabilities.trace_formats == ("asc", "blf")
    with pytest.raises(ExecutionError, match="identity is not supported"):
        driver.identity(timeout=TO)


def test_send_reaches_the_bus(pair: tuple[CanBusDriver, can.BusABC]) -> None:
    driver, peer = pair
    driver.send(CanFrame(0x123, b"\x02\x10\x01"), timeout=TO)
    msg = peer.recv(timeout=1.0)
    assert msg is not None
    assert (msg.arbitration_id, bytes(msg.data)) == (0x123, b"\x02\x10\x01")


def test_extended_and_fd_frames(pair: tuple[CanBusDriver, can.BusABC]) -> None:
    driver, peer = pair
    driver.send(
        CanFrame(0x18DAF110, bytes(range(12)), extended=True, fd=True, brs=True), timeout=TO
    )
    msg = peer.recv(timeout=1.0)
    assert msg is not None
    assert (msg.is_extended_id, msg.is_fd, msg.bitrate_switch) == (True, True, True)
    assert len(msg.data) == 12


def test_receive_takes_only_frames_after_the_call(pair: tuple[CanBusDriver, can.BusABC]) -> None:
    driver, peer = pair
    peer.send(can.Message(arbitration_id=0x1, data=[1]))
    time.sleep(0.1)  # the reader has queued it before receive() starts
    t = peer_send(peer, [0x100, 0x101])
    got = driver.receive(0.3, 10, None, timeout=TO)
    t.join()
    assert [f.id for f in got.frames] == [0x100, 0x101]
    assert got.count_total == 2
    assert got.dropped == 0
    assert all(f.is_rx and f.data for f in got.frames)


def test_receive_filters_by_id_list_and_range(pair: tuple[CanBusDriver, can.BusABC]) -> None:
    driver, peer = pair
    t = peer_send(peer, [0x100, 0x200, 0x7E8, 0x7E9, 0x7F0, 0x100])
    got = driver.receive(0.3, 10, [0x100, IdRange(0x7E0, 0x7EF)], timeout=TO)
    t.join()
    assert [f.id for f in got.frames] == [0x100, 0x7E8, 0x7E9, 0x100]
    assert dict(got.per_id) == {0x100: 2, 0x7E8: 1, 0x7E9: 1}


def test_receive_is_bounded_but_counts_everything(pair: tuple[CanBusDriver, can.BusABC]) -> None:
    driver, peer = pair
    t = peer_send(peer, [0x100] * 30)
    got = driver.receive(0.3, 5, None, timeout=TO)
    t.join()
    assert len(got.frames) == 5
    assert got.count_total == 30


def test_receive_window_is_capped_by_the_timeout(pair: tuple[CanBusDriver, can.BusABC]) -> None:
    driver, _ = pair
    start = time.monotonic()
    got = driver.receive(10.0, 5, None, timeout=0.1)
    assert time.monotonic() - start < 0.5
    assert got.count_total == 0


def test_receive_reports_dropped_frames(channel: str) -> None:
    driver = CanBusDriver.open("can0", CanConnection(interface="virtual", channel=channel))
    driver._frames = type(driver._frames)(maxlen=3)  # a tiny queue for the test
    peer = can.Bus(interface="virtual", channel=channel)
    try:

        def burst() -> None:
            time.sleep(0.02)
            with driver._cond:  # hold the reader back so frames pile up in the queue
                for i in range(10):
                    peer.send(can.Message(arbitration_id=0x300 + i, data=[]))
                time.sleep(0.2)

        t = threading.Thread(target=burst)
        t.start()
        got = driver.receive(0.5, 100, None, timeout=TO)
        t.join()
        assert got.count_total + got.dropped == 10
    finally:
        driver.close()
        peer.shutdown()


@pytest.mark.parametrize(("duration", "frames"), [(-1.0, 5), (1.0, -1)])
def test_bad_receive_arguments(
    pair: tuple[CanBusDriver, can.BusABC], duration: float, frames: int
) -> None:
    with pytest.raises(ExecutionError) as err:
        pair[0].receive(duration, frames, None, timeout=TO)
    assert err.value.code is ExecCode.DRIVER_PROTOCOL_ERROR


@pytest.mark.slow
def test_periodic_with_auto_stop(pair: tuple[CanBusDriver, can.BusABC]) -> None:
    driver, peer = pair
    task = driver.periodic_start(CanFrame(0x3E, b"\x02\x3e\x80"), 0.02, 0.1, timeout=TO)
    assert task == "can0-p1"
    assert driver.periodic_count() == 1
    time.sleep(0.25)
    assert driver.periodic_count() == 0
    n = 0
    while peer.recv(timeout=0) is not None:
        n += 1
    assert 4 <= n <= 6
    assert not driver.periodic_stop(task, timeout=TO)  # it had already stopped


@pytest.mark.slow
def test_periodic_stop_and_stop_all(pair: tuple[CanBusDriver, can.BusABC]) -> None:
    driver, _ = pair
    a = driver.periodic_start(CanFrame(0x1, b"\x01"), 0.05, None, timeout=TO)
    driver.periodic_start(CanFrame(0x2, b"\x02"), 0.05, None, timeout=TO)
    driver.periodic_start(CanFrame(0x3, b"\x03"), 0.05, None, timeout=TO)
    assert driver.periodic_count() == 3
    assert driver.periodic_stop(a, timeout=TO)
    assert not driver.periodic_stop("can0-p99", timeout=TO)
    assert driver.periodic_stop_all(timeout=TO) == 2
    assert driver.periodic_count() == 0
    assert driver.periodic_stop_all(timeout=TO) == 0


def test_periodic_needs_a_positive_period(pair: tuple[CanBusDriver, can.BusABC]) -> None:
    with pytest.raises(ExecutionError, match="period must be > 0"):
        pair[0].periodic_start(CanFrame(0x1, b""), 0.0, None, timeout=TO)


@pytest.mark.parametrize("fmt", ["asc", "blf"])
def test_a_channel_name_ending_in_a_large_number_still_traces_received_frames(
    tmp_path: Path, fmt: str
) -> None:
    """python-can reads a channel number off the end of the name and BLF stores it in 16 bits, so
    a serial adapter such as /dev/tty.usbmodem1234561 lost every received frame."""
    channel = f"bw-{uuid.uuid4().hex}-usbmodem1234561"
    driver = CanBusDriver.open("can0", CanConnection(interface="virtual", channel=channel))
    peer = can.Bus(interface="virtual", channel=channel)
    path = tmp_path / f"trace.{fmt}"
    try:
        trace_id = driver.start_trace(path, fmt)  # type: ignore[arg-type]
        thread = peer_send(peer, [0x7E8])
        assert driver.receive(2.0, 1, [0x7E8], timeout=TO).count_total == 1
        thread.join()
        driver.stop_trace(trace_id)
    finally:
        driver.close()
        peer.shutdown()
    frames = list(can.ASCReader(path) if fmt == "asc" else can.BLFReader(path))
    assert [(m.arbitration_id, m.channel) for m in frames] == [(0x7E8, 0)]


@pytest.mark.slow
@pytest.mark.parametrize("fmt", ["asc", "blf"])
def test_trace_round_trip_includes_both_directions(
    pair: tuple[CanBusDriver, can.BusABC], tmp_path: Path, fmt: str
) -> None:
    driver, peer = pair
    path = tmp_path / f"trace.{fmt}"
    trace_id = driver.start_trace(path, fmt)  # type: ignore[arg-type]
    driver.send(CanFrame(0x7E0, b"\x02\x10\x01"), timeout=TO)
    peer.send(can.Message(arbitration_id=0x7E8, data=[0x02, 0x50, 0x01]))
    task = driver.periodic_start(CanFrame(0x3E, b"\x02\x3e\x80"), 0.02, 0.05, timeout=TO)
    deadline = time.monotonic() + 3.0  # under load the reader thread may lag: wait, don't sleep
    while driver._traces[trace_id].frames < 4 and time.monotonic() < deadline:
        time.sleep(0.02)
    time.sleep(0.1)
    info = driver.stop_trace(trace_id)
    driver.periodic_stop(task, timeout=TO)
    reader = can.ASCReader(path) if fmt == "asc" else can.BLFReader(path)
    frames = list(reader)
    ids = [m.arbitration_id for m in frames]
    assert 0x7E0 in ids and 0x7E8 in ids and 0x3E in ids
    assert info.frames == len(frames)
    assert info.fmt == fmt
    tx = [m for m in frames if m.arbitration_id == 0x7E0]
    assert tx[0].is_rx is False


def test_stop_unknown_trace(pair: tuple[CanBusDriver, can.BusABC]) -> None:
    with pytest.raises(ExecutionError, match="no trace"):
        pair[0].stop_trace("can0-t9")


def test_trace_to_an_unwritable_path(pair: tuple[CanBusDriver, can.BusABC], tmp_path: Path) -> None:
    with pytest.raises(ExecutionError) as err:
        pair[0].start_trace(tmp_path / "missing" / "t.asc", "asc")
    assert err.value.code is ExecCode.DRIVER_IO_ERROR


def test_close_stops_tasks_and_traces(channel: str, tmp_path: Path) -> None:
    driver = CanBusDriver.open("can0", CanConnection(interface="virtual", channel=channel))
    driver.periodic_start(CanFrame(0x1, b"\x01"), 0.05, None, timeout=TO)
    driver.start_trace(tmp_path / "t.asc", "asc")
    driver.close()
    assert driver.periodic_count() == 0
    assert (tmp_path / "t.asc").read_text().startswith("date ")


def test_open_failure_is_an_io_error() -> None:
    with pytest.raises(ExecutionError) as err:
        CanBusDriver.open("can0", CanConnection(interface="no-such-interface", channel="x"))
    assert err.value.code is ExecCode.DRIVER_IO_ERROR
    assert "cannot open CAN bus" in err.value.message


def test_open_passes_the_connection_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}
    real_bus = can.Bus

    def fake_bus(**kwargs: object) -> can.BusABC:
        seen.update(kwargs)
        return real_bus(interface="virtual", channel=f"bw-{uuid.uuid4().hex[:6]}")

    monkeypatch.setattr(can, "Bus", fake_bus)
    conn = CanConnection(
        interface="vector",
        channel=0,
        bitrate=500000,
        fd=True,
        data_bitrate=2000000,
        app_name="BenchWarden",
    )
    driver = CanBusDriver.open("can0", conn)
    driver.close()
    assert seen == {
        "interface": "vector",
        "channel": 0,
        "bitrate": 500000,
        "fd": True,
        "data_bitrate": 2000000,
        "app_name": "BenchWarden",
    }
    assert driver.capabilities.fd


class BrokenBus(can.BusABC):
    """A bus whose operations all fail (for the error mapping)."""

    def __init__(self, error: Exception) -> None:
        self._error = error
        self.channel_info = "broken"
        self.recv_calls = 0

    def send(self, msg: can.Message, timeout: float | None = None) -> None:
        raise self._error

    def _recv_internal(self, timeout: float | None) -> tuple[None, bool]:
        self.recv_calls += 1
        time.sleep(0.01)
        raise can.CanOperationError("rx failed")

    def send_periodic(
        self, *args: object, **kwargs: object
    ) -> can.broadcastmanager.CyclicSendTaskABC:
        raise self._error

    def shutdown(self) -> None:
        raise RuntimeError("shutdown failed")


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (can.CanOperationError("tx failed"), ExecCode.DRIVER_IO_ERROR),
        (can.CanTimeoutError("tx timeout"), ExecCode.DRIVER_TIMEOUT),
        (OSError(19, "No such device"), ExecCode.DRIVER_IO_ERROR),
    ],
)
def test_bus_errors_map_to_driver_codes(error: Exception, code: ExecCode) -> None:
    bus = BrokenBus(error)
    driver = CanBusDriver("can0", bus)
    try:
        with pytest.raises(ExecutionError) as err:
            driver.send(CanFrame(0x1, b""), timeout=TO)
        assert err.value.code is code
        with pytest.raises(ExecutionError) as err:
            driver.periodic_start(CanFrame(0x1, b""), 0.1, None, timeout=TO)
        assert err.value.code is code
        time.sleep(0.05)
        assert bus.recv_calls >= 1  # the reader keeps going after receive errors
    finally:
        driver.close()  # shutdown errors are logged, not raised


class FailingTask:
    stopped = False

    def stop(self) -> None:
        raise can.CanOperationError("stop failed")


def test_periodic_stop_errors(pair: tuple[CanBusDriver, can.BusABC]) -> None:
    from benchwarden.drivers.can_bus import _Task

    driver, _ = pair
    driver._tasks["can0-p1"] = _Task(FailingTask(), None)
    with pytest.raises(ExecutionError, match="periodic_stop failed"):
        driver.periodic_stop("can0-p1", timeout=TO)
    driver._tasks["can0-p2"] = _Task(FailingTask(), None)
    driver._tasks["can0-p3"] = _Task(FailingTask(), None)
    with pytest.raises(ExecutionError, match="periodic_stop_all failed"):
        driver.periodic_stop_all(timeout=TO)
    assert driver._tasks == {}  # every task was removed even though stopping failed
    driver._tasks["can0-p4"] = _Task(FailingTask(), None)


# ---------------------------------------------------------------- the sim hooks
def test_sim_can_records_calls_and_injects_bus_errors(sim: Sim) -> None:
    sim.can0.send(CanFrame(0x123, b"\x01"), timeout=TO)
    sim.can0.receive(0.0, 1, None, timeout=TO)
    assert [(c.method, c.actuation) for c in sim.world.calls] == [
        ("send", True),
        ("receive", False),
    ]
    sim.world.set_fault("can0", bus_error=True)
    with pytest.raises(ExecutionError) as err:
        sim.can0.send(CanFrame(0x123, b"\x01"), timeout=TO)
    assert err.value.code is ExecCode.DRIVER_IO_ERROR
    with pytest.raises(ExecutionError):
        sim.can0.receive(0.1, 1, None, timeout=TO)
    with pytest.raises(ExecutionError):
        sim.can0.periodic_stop_all(timeout=TO)


def test_a_failing_trace_never_stops_the_reader(
    pair: tuple[CanBusDriver, can.BusABC], tmp_path: Path
) -> None:
    driver, peer = pair
    trace_id = driver.start_trace(tmp_path / "t.asc", "asc")

    def broken(msg: can.Message) -> None:
        raise ValueError("I/O operation on closed file")

    driver._traces[trace_id].writer.on_message_received = broken  # type: ignore[method-assign]
    driver.send(CanFrame(0x123, b"\x01"), timeout=TO)  # the send itself still succeeds
    peer.send(can.Message(arbitration_id=0x100, data=[1]))
    t = peer_send(peer, [0x101])
    got = driver.receive(0.3, 10, [0x101], timeout=TO)
    t.join()
    assert got.count_total == 1  # the reader is alive


def test_frames_after_stop_are_ignored(
    pair: tuple[CanBusDriver, can.BusABC], tmp_path: Path
) -> None:
    from benchwarden.drivers.can_bus import _Trace

    driver, _ = pair
    trace_id = driver.start_trace(tmp_path / "t.asc", "asc")
    trace: _Trace = driver._traces[trace_id]
    driver.stop_trace(trace_id)
    trace.add(can.Message(arbitration_id=1, data=[]))
    assert trace.frames == 0


def test_a_cancelled_receive_ends_at_once(pair: tuple[CanBusDriver, can.BusABC]) -> None:
    """Phase 8 audit, finding 1: a long receive stops within one poll once cancelled."""
    driver, _ = pair
    calls = iter([False, False, True])
    start = time.monotonic()
    with pytest.raises(ExecutionError) as err:
        driver.receive(5.0, 10, None, timeout=6.0, cancelled=lambda: next(calls, True))
    assert err.value.code is ExecCode.CANCELLED and "interrupted by safe-state" in err.value.message
    assert time.monotonic() - start < 0.5

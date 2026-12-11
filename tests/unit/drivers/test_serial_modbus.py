"""serial (pyserial loop://, DRV-11) and modbus.relay (in-process pymodbus server, DRV-12)."""

from __future__ import annotations

import asyncio
import logging
import socket
import threading
import time
import warnings
from collections.abc import Iterator
from typing import Any

import pytest
import serial

from benchwarden.config.bench import ModbusConnection, RelaySpec, SerialConnection
from benchwarden.drivers.base import RelayBoard, SerialPort
from benchwarden.drivers.modbus_relay import ModbusRelayBoard
from benchwarden.drivers.serial_port import SerialPortDriver
from benchwarden.errors import ExecCode, ExecutionError

TO = 1.0


# ---------------------------------------------------------------- serial
@pytest.fixture
def loop_port() -> Iterator[SerialPortDriver]:
    driver = SerialPortDriver.open("dut_console", SerialConnection(port="loop://", baudrate=115200))
    yield driver
    driver.close()


def test_serial_conforms(loop_port: SerialPortDriver) -> None:
    assert isinstance(loop_port, SerialPort)
    assert loop_port.device_id == "dut_console"
    assert not loop_port.capabilities.identity
    with pytest.raises(ExecutionError, match="identity is not supported"):
        loop_port.identity(timeout=TO)


def test_loopback_write_then_read(loop_port: SerialPortDriver) -> None:
    loop_port.write(b"BOOT fw=4.2.1\nAPP RUNNING\n", timeout=TO)
    got = loop_port.read(0.2, 4096, None, timeout=TO)
    assert got.text == "BOOT fw=4.2.1\nAPP RUNNING\n"
    assert (got.matched, got.truncated) == (None, False)


def test_read_stops_at_the_pattern(loop_port: SerialPortDriver) -> None:
    loop_port.write(b"SimECU bootloader\nBOOT fw=4.2.1\n", timeout=TO)
    start = time.monotonic()
    got = loop_port.read(2.0, 4096, r"BOOT fw=\d", timeout=TO)
    assert time.monotonic() - start < 0.5
    assert got.matched


def test_read_is_bounded(loop_port: SerialPortDriver) -> None:
    loop_port.write(b"x" * 100, timeout=TO)
    got = loop_port.read(1.0, 10, None, timeout=TO)
    assert got.text == "x" * 10 and got.truncated


def test_read_without_data_waits_for_the_window(loop_port: SerialPortDriver) -> None:
    start = time.monotonic()
    got = loop_port.read(0.1, 100, "never", timeout=TO)
    assert 0.08 <= time.monotonic() - start < 0.5
    assert (got.text, got.matched) == ("", False)


@pytest.mark.parametrize(("duration", "max_bytes"), [(1.0, 0), (-1.0, 10)])
def test_bad_read_arguments(loop_port: SerialPortDriver, duration: float, max_bytes: int) -> None:
    with pytest.raises(ExecutionError):
        loop_port.read(duration, max_bytes, None, timeout=TO)


def test_open_failure() -> None:
    with pytest.raises(ExecutionError) as err:
        SerialPortDriver.open("x", SerialConnection(port="/dev/does-not-exist-bw"))
    assert err.value.code is ExecCode.DRIVER_IO_ERROR


class BrokenPort:
    def __init__(self, exc: Exception) -> None:
        self.exc = exc
        self.timeout = 0.0
        self.write_timeout = 0.0

    def write(self, data: bytes) -> int:
        raise self.exc

    def read(self, n: int) -> bytes:
        raise self.exc

    def flush(self) -> None: ...

    def close(self) -> None:
        raise self.exc


@pytest.mark.parametrize(
    ("exc", "code"),
    [
        (serial.SerialTimeoutException("write timeout"), ExecCode.DRIVER_TIMEOUT),
        (
            serial.SerialException("device reports readiness to read but returned no data"),
            ExecCode.DRIVER_IO_ERROR,
        ),
    ],
)
def test_serial_errors_map_to_driver_codes(exc: Exception, code: ExecCode) -> None:
    driver = SerialPortDriver("x", BrokenPort(exc))
    for call in (
        lambda: driver.write(b"a", timeout=TO),
        lambda: driver.read(0.1, 10, None, timeout=TO),
        driver.close,
    ):
        with pytest.raises(ExecutionError) as err:
            call()
        assert err.value.code is code


# ---------------------------------------------------------------- modbus
class ModbusServer:
    """A pymodbus TCP server with 16 coils, on localhost, in its own event-loop thread."""

    def __init__(self) -> None:
        from pymodbus.simulator import DataType, SimData, SimDevice

        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        self.port = sock.getsockname()[1]
        sock.close()
        bits = DataType.BITS
        regs = DataType.REGISTERS
        self.device = SimDevice(
            1,
            (
                [SimData(0, count=16, values=False, datatype=bits)],
                [SimData(0, count=1, values=False, datatype=bits)],
                [SimData(0, count=1, values=0, datatype=regs)],
                [SimData(0, count=1, values=0, datatype=regs)],
            ),
        )
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._server: Any = None
        self._thread = threading.Thread(target=self._run, daemon=True)

    async def _main(self) -> None:
        from pymodbus.server import ModbusTcpServer

        self._server = ModbusTcpServer(self.device, address=("127.0.0.1", self.port))
        task = asyncio.create_task(self._server.serve_forever())
        await asyncio.sleep(0.05)
        self._ready.set()
        await task

    def _run(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_until_complete(self._main())

    def __enter__(self) -> ModbusServer:
        self._thread.start()
        assert self._ready.wait(5.0)
        return self

    def __exit__(self, *exc: object) -> None:
        asyncio.run_coroutine_threadsafe(self._server.shutdown(), self._loop).result(5.0)
        self._thread.join(5.0)


RELAYS = {
    "K1": RelaySpec(safe="open", index=0),
    "K2": RelaySpec(safe="open", index=1),
    "K3": RelaySpec(safe="closed", index=2),
}


@pytest.fixture
def server() -> Iterator[ModbusServer]:
    logging.getLogger("pymodbus").setLevel(logging.CRITICAL)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        with ModbusServer() as s:
            yield s


def board(server: ModbusServer, coil_base: int = 0, unit: int = 1) -> ModbusRelayBoard:
    conn = ModbusConnection(transport="tcp", host="127.0.0.1", unit_id=unit, coil_base=coil_base)
    return ModbusRelayBoard.open("relays", conn, RELAYS, port=server.port)


@pytest.mark.slow
def test_modbus_set_and_read_back(server: ModbusServer) -> None:
    relays = board(server)
    try:
        assert isinstance(relays, RelayBoard)
        assert relays.capabilities.readback
        assert relays.capabilities.relays == ("K1", "K2", "K3")
        relays.set("K3", "closed", timeout=TO)
        assert relays.get("K3", timeout=TO) == "closed"
        assert relays.get("K1", timeout=TO) == "open"
        relays.set("K3", "open", timeout=TO)
        assert relays.get("K3", timeout=TO) == "open"
        with pytest.raises(ExecutionError, match="no relay 'K9'"):
            relays.set("K9", "closed", timeout=TO)
        with pytest.raises(ExecutionError, match="bad state"):
            relays.set("K1", "ajar", timeout=TO)  # type: ignore[arg-type]
        with pytest.raises(ExecutionError, match="identity is not supported"):
            relays.identity(timeout=TO)
        assert relays.device_id == "relays"
    finally:
        relays.close()


@pytest.mark.slow
def test_modbus_coil_base_offsets_every_relay(server: ModbusServer) -> None:
    relays = board(server, coil_base=10)
    try:
        relays.set("K2", "closed", timeout=TO)  # coil 11
        direct = board(server)
        try:
            # Read coil 11 through a board whose K1 sits at coil 0 ... by index arithmetic.
            assert direct._client.read_coils(11, count=1, device_id=1).bits[0] is True
        finally:
            direct.close()
    finally:
        relays.close()


@pytest.mark.slow
def test_modbus_exception_response_is_a_device_fault(server: ModbusServer) -> None:
    relays = board(server, coil_base=100)  # beyond the 16 coils: illegal data address
    try:
        with pytest.raises(ExecutionError) as err:
            relays.set("K1", "closed", timeout=TO)
        assert err.value.code is ExecCode.DEVICE_FAULT
        with pytest.raises(ExecutionError):
            relays.get("K1", timeout=TO)
    finally:
        relays.close()


def test_modbus_connection_refused() -> None:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    logging.getLogger("pymodbus").setLevel(logging.CRITICAL)
    conn = ModbusConnection(transport="tcp", host="127.0.0.1", unit_id=1)
    with pytest.raises(ExecutionError) as err:
        ModbusRelayBoard.open("relays", conn, RELAYS, port=port)
    assert err.value.code is ExecCode.DRIVER_IO_ERROR


def test_modbus_rtu_open_failure() -> None:
    logging.getLogger("pymodbus").setLevel(logging.CRITICAL)
    conn = ModbusConnection(transport="rtu", port="/dev/does-not-exist-bw")
    with pytest.raises(ExecutionError):
        ModbusRelayBoard.open("relays", conn, RELAYS)


def test_modbus_lost_connection_is_an_io_error() -> None:
    from pymodbus.exceptions import ConnectionException

    class Dead:
        def write_coil(self, *a: object, **k: object) -> object:
            raise ConnectionException("gone")

        def read_coils(self, *a: object, **k: object) -> object:
            raise ConnectionException("gone")

        def close(self) -> None: ...

    relays = ModbusRelayBoard("relays", Dead(), RELAYS)
    for call in (
        lambda: relays.set("K1", "open", timeout=TO),
        lambda: relays.get("K1", timeout=TO),
    ):
        with pytest.raises(ExecutionError) as err:
            call()
        assert err.value.code is ExecCode.DRIVER_IO_ERROR


def test_relays_without_index_use_their_order() -> None:
    relays = ModbusRelayBoard(
        "r", object(), {"A": RelaySpec(safe="open"), "B": RelaySpec(safe="open")}, coil_base=4
    )
    assert relays._coils == {"A": 4, "B": 5}


def test_tcp_host_may_carry_a_port(server: ModbusServer) -> None:
    conn = ModbusConnection(transport="tcp", host=f"127.0.0.1:{server.port}", unit_id=1)
    relays = ModbusRelayBoard.open("relays", conn, RELAYS)
    relays.close()


def test_a_cancelled_read_ends_at_once(loop_port: SerialPortDriver) -> None:
    """Phase 8 audit, finding 1."""
    start = time.monotonic()
    with pytest.raises(ExecutionError) as err:
        loop_port.read(5.0, 100, "never", timeout=6.0, cancelled=lambda: True)
    assert err.value.code is ExecCode.CANCELLED
    assert time.monotonic() - start < 0.5

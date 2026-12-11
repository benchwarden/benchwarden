"""Modbus relay board driver over pymodbus (modbus.relay, DRV-12, SHOULD).

Each relay is one coil at `coil_base + index` on unit `unit_id`; a set coil means *closed*.
`get()` reads the coil back. The client is synchronous (pymodbus `ModbusTcpClient` or
`ModbusSerialClient` for RTU). Modbus exceptions and I/O errors map onto the driver codes.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from benchwarden.config.bench import ModbusConnection, RelaySpec
from benchwarden.drivers.base import (
    RelayCapabilities,
    RelayState,
    driver_error,
    driver_errors,
    unsupported,
)
from benchwarden.errors import ExecCode


class ModbusRelayBoard:
    """A RelayBoard over a pymodbus client."""

    def __init__(
        self,
        device_id: str,
        client: Any,
        relays: dict[str, RelaySpec],
        *,
        unit_id: int = 1,
        coil_base: int = 0,
    ) -> None:
        self._id = device_id
        self._client = client
        self._unit = unit_id
        self._coils = {
            name: coil_base + (spec.index if spec.index is not None else i)
            for i, (name, spec) in enumerate(relays.items())
        }
        self._caps = RelayCapabilities(relays=tuple(relays), identity=False, readback=True)

    @classmethod
    def open(
        cls,
        device_id: str,
        conn: ModbusConnection,
        relays: dict[str, RelaySpec],
        *,
        port: int = 502,
    ) -> ModbusRelayBoard:
        """Connect to the board. Raises DRIVER_IO_ERROR if the connection fails."""
        from pymodbus.client import ModbusSerialClient, ModbusTcpClient

        client: Any
        if conn.transport == "tcp":
            host, _, port_text = (conn.host or "").partition(":")
            client = ModbusTcpClient(host, port=int(port_text) if port_text else port, retries=1)
        else:
            client = ModbusSerialClient(conn.port or "", retries=1)
        if not client.connect():
            raise driver_error(
                ExecCode.DRIVER_IO_ERROR, device_id, "cannot connect to the Modbus relay board."
            )
        return cls(device_id, client, relays, unit_id=conn.unit_id, coil_base=conn.coil_base)

    @property
    def device_id(self) -> str:
        return self._id

    @property
    def capabilities(self) -> RelayCapabilities:
        return self._caps

    def identity(self, *, timeout: float) -> str:
        raise unsupported(self._id, "identity")

    def _coil(self, relay: str) -> int:
        try:
            return self._coils[relay]
        except KeyError:
            raise driver_error(
                ExecCode.DRIVER_PROTOCOL_ERROR, self._id, f"no relay {relay!r}."
            ) from None

    def _check(self, response: Any, action: str) -> Any:
        if response.isError():
            raise driver_error(
                ExecCode.DEVICE_FAULT, self._id, f"{action}: the board answered {response}."
            )
        return response

    def set(self, relay: str, state: RelayState, *, timeout: float) -> None:
        coil = self._coil(relay)
        if state not in ("open", "closed"):
            raise driver_error(ExecCode.DRIVER_PROTOCOL_ERROR, self._id, f"bad state {state!r}.")
        with _modbus_errors(self._id, "set"):
            self._check(
                self._client.write_coil(coil, state == "closed", device_id=self._unit), "set"
            )

    def get(self, relay: str, *, timeout: float) -> RelayState | None:
        coil = self._coil(relay)
        with _modbus_errors(self._id, "get"):
            response = self._check(
                self._client.read_coils(coil, count=1, device_id=self._unit), "get"
            )
            return "closed" if response.bits[0] else "open"

    def close(self) -> None:
        self._client.close()


@contextmanager
def _modbus_errors(device: str, action: str) -> Iterator[None]:
    """Map pymodbus exceptions (connection lost, no response) onto DRIVER_IO_ERROR."""
    from pymodbus.exceptions import ModbusException

    with driver_errors(device, action):
        try:
            yield
        except ModbusException as exc:
            raise OSError(str(exc)) from exc

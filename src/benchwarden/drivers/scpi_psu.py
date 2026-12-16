"""SCPI power supply driver over PyVISA, driven by device-profile templates (scpi.psu, DRV-5).

Every command comes from the profile's `scpi` templates (POLICY_SPEC §4); the driver never invents
a command. Templates are `str.format` strings with `{value}` and `{index}` only (checked at load
time). For multi-channel models `select_channel` (e.g. `INST:NSEL {index}`) is sent before every
channel operation; `{index}` is the channel's 1-based position in the profile's `channels`.

The driver talks to a small `ScpiTransport` (`write`, `query`): `VisaTransport` wraps a PyVISA
resource, and tests wrap it to record the exact strings sent. PyVISA timeouts map to
DRIVER_TIMEOUT, other VISA errors to DRIVER_IO_ERROR, answers that don't parse to
DRIVER_PROTOCOL_ERROR.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, Protocol

from benchwarden.config.profile import DeviceProfile, ScpiTemplates
from benchwarden.drivers.base import (
    Measurement,
    Protection,
    PsuCapabilities,
    PsuReadback,
    driver_error,
    driver_errors,
    unsupported,
)
from benchwarden.errors import ExecCode

_TRUE = {"1", "ON", "TRUE", "YES"}
_FALSE = {"0", "OFF", "FALSE", "NO"}


class ScpiTransport(Protocol):
    def write(self, command: str, *, timeout: float) -> None: ...

    def query(self, command: str, *, timeout: float) -> str: ...

    def close(self) -> None: ...


class VisaTransport:
    """A ScpiTransport over a PyVISA message-based resource."""

    def __init__(self, resource: Any) -> None:
        self._res = resource

    @classmethod
    def open(
        cls, device_id: str, resource_name: str, *, backend: str = "@py", timeout_s: float = 2.0
    ) -> VisaTransport:
        """Open a VISA resource. `backend` is "@py", "@ivi" or a pyvisa-sim "file.yaml@sim"."""
        import pyvisa

        try:
            rm = pyvisa.ResourceManager(backend)
            res: Any = rm.open_resource(
                resource_name, read_termination="\n", write_termination="\n"
            )
        except (pyvisa.errors.Error, OSError, ValueError) as exc:
            raise driver_error(
                ExecCode.DRIVER_IO_ERROR, device_id, f"cannot open {resource_name} ({exc})."
            ) from exc
        res.timeout = int(timeout_s * 1000)
        return cls(res)

    def _timeout(self, seconds: float) -> None:
        self._res.timeout = max(1, int(seconds * 1000))

    def write(self, command: str, *, timeout: float) -> None:
        with _visa_errors():
            self._timeout(timeout)
            self._res.write(command)

    def query(self, command: str, *, timeout: float) -> str:
        with _visa_errors():
            self._timeout(timeout)
            return str(self._res.query(command)).strip()

    def close(self) -> None:
        with _visa_errors():
            self._res.close()


@contextmanager
def _visa_errors() -> Iterator[None]:
    """Turn PyVISA errors into the builtin exceptions driver_errors() understands."""
    import pyvisa

    try:
        yield
    except pyvisa.errors.VisaIOError as exc:
        if exc.error_code == pyvisa.constants.StatusCode.error_timeout:
            raise TimeoutError(str(exc)) from exc
        raise OSError(str(exc)) from exc
    except pyvisa.errors.Error as exc:
        raise OSError(str(exc)) from exc


def parse_bool(text: str) -> bool:
    """`1`/`0`/`ON`/`OFF` (any case, numbers like `1.0` too). Raises ValueError otherwise."""
    word = text.strip().upper()
    if word in _TRUE:
        return True
    if word in _FALSE:
        return False
    return float(word) != 0.0


class ScpiPsu:
    """A PowerSupply over SCPI, using one device profile's templates."""

    def __init__(
        self,
        device_id: str,
        profile: DeviceProfile,
        transport: ScpiTransport,
        channels: list[str],
    ) -> None:
        if profile.scpi is None:
            raise ValueError(f"profile {profile.id!r} has no scpi templates")
        self._id = device_id
        self._profile = profile
        self._t: ScpiTemplates = profile.scpi
        self._io = transport
        self._channels = tuple(channels)
        caps = profile.native_protection
        self._caps = PsuCapabilities(
            channels=self._channels,
            identity=profile.identity is not None,
            readback=True,
            ovp=caps.ovp and self._t.set_ovp is not None and self._t.get_ovp is not None,
            ocp=caps.ocp and self._t.set_ocp is not None and self._t.get_ocp is not None,
            trip_query=self._t.get_protection_tripped is not None,
        )

    @property
    def device_id(self) -> str:
        return self._id

    @property
    def capabilities(self) -> PsuCapabilities:
        return self._caps

    # ------------------------------------------------------------------ helpers
    def _index(self, channel: str) -> int:
        if channel not in self._channels:
            raise driver_error(ExecCode.DRIVER_PROTOCOL_ERROR, self._id, f"no channel {channel!r}.")
        return self._profile.channels.index(channel) + 1

    def _select(self, channel: str, timeout: float) -> int:
        index = self._index(channel)
        if self._t.select_channel is not None:
            self._io.write(self._t.select_channel.format(index=index), timeout=timeout)
        return index

    def _write(self, template: str, index: int, timeout: float, value: float | None = None) -> None:
        self._io.write(template.format(value=value, index=index), timeout=timeout)

    def _query(self, template: str, index: int, timeout: float) -> str:
        return self._io.query(template.format(index=index, value=None), timeout=timeout)

    def _float(self, template: str, index: int, timeout: float) -> float:
        return float(self._query(template, index, timeout))

    # ------------------------------------------------------------------ PowerSupply
    def identity(self, *, timeout: float) -> str:
        if self._profile.identity is None:
            raise unsupported(self._id, "identity")
        with driver_errors(self._id, "identity"):
            return self._io.query(self._profile.identity.query, timeout=timeout)

    def set(self, channel: str, voltage: float, current_limit: float, *, timeout: float) -> None:
        with driver_errors(self._id, "set"):
            index = self._select(channel, timeout)
            self._write(self._t.set_voltage, index, timeout, voltage)
            self._write(self._t.set_current, index, timeout, current_limit)

    def output(self, channel: str, enabled: bool, *, timeout: float) -> None:
        with driver_errors(self._id, "output"):
            index = self._select(channel, timeout)
            self._write(self._t.output_on if enabled else self._t.output_off, index, timeout)

    def read_back(self, channel: str, *, timeout: float) -> PsuReadback:
        with driver_errors(self._id, "read back"):
            index = self._select(channel, timeout)
            return PsuReadback(
                self._float(self._t.get_voltage_setpoint, index, timeout),
                self._float(self._t.get_current_setpoint, index, timeout),
                parse_bool(self._query(self._t.get_output, index, timeout)),
            )

    def measure(self, channel: str, *, timeout: float) -> Measurement:
        with driver_errors(self._id, "measure"):
            index = self._select(channel, timeout)
            return Measurement(
                self._float(self._t.measure_voltage, index, timeout),
                self._float(self._t.measure_current, index, timeout),
            )

    def set_protection(
        self, channel: str, *, ovp: float | None, ocp: float | None, timeout: float
    ) -> None:
        if ovp is not None and not self._caps.ovp:
            raise unsupported(self._id, "OVP programming")
        if ocp is not None and not self._caps.ocp:
            raise unsupported(self._id, "OCP programming")
        with driver_errors(self._id, "set protection"):
            index = self._select(channel, timeout)
            if ovp is not None and self._t.set_ovp is not None:
                self._write(self._t.set_ovp, index, timeout, ovp)
                if self._t.enable_ovp is not None:  # level first, then the switch
                    self._write(self._t.enable_ovp, index, timeout)
            if ocp is not None and self._t.set_ocp is not None:
                self._write(self._t.set_ocp, index, timeout, ocp)
                if self._t.enable_ocp is not None:
                    self._write(self._t.enable_ocp, index, timeout)

    def get_protection(self, channel: str, *, timeout: float) -> Protection:
        with driver_errors(self._id, "get protection"):
            index = self._select(channel, timeout)
            ovp = self._float(self._t.get_ovp, index, timeout) if self._t.get_ovp else None
            ocp = self._float(self._t.get_ocp, index, timeout) if self._t.get_ocp else None
            caps = self._profile.native_protection
            return Protection(
                ovp,
                ocp,
                ovp_enabled=self._switch(
                    self._t.get_ovp_enabled, caps.ovp, caps.ovp_always_on, index, timeout
                ),
                ocp_enabled=self._switch(
                    self._t.get_ocp_enabled, caps.ocp, caps.ocp_always_on, index, timeout
                ),
            )

    def _switch(
        self, template: str | None, declared: bool, always_on: bool, index: int, timeout: float
    ) -> bool | None:
        """Whether a protection is on: asked, declared always on, or unknown (None)."""
        if not declared:
            return None
        if template is not None:
            return parse_bool(self._query(template, index, timeout))
        return True if always_on else None

    def protection_tripped(self, channel: str, *, timeout: float) -> bool | None:
        template = self._t.get_protection_tripped
        if template is None:
            return None
        with driver_errors(self._id, "trip query"):
            index = self._select(channel, timeout)
            return parse_bool(self._query(template, index, timeout))

    def close(self) -> None:
        with driver_errors(self._id, "close"):
            self._io.close()

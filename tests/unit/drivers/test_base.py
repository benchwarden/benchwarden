"""Driver base helpers: error taxonomy mapping (DRV-9) and CAN id filters."""

from __future__ import annotations

import pytest

from benchwarden.drivers.base import IdRange, driver_errors, id_matches, unsupported
from benchwarden.errors import ExecCode, ExecutionError


@pytest.mark.parametrize(
    ("exc", "code"),
    [
        (TimeoutError("slow"), ExecCode.DRIVER_TIMEOUT),
        (OSError(5, "I/O error"), ExecCode.DRIVER_IO_ERROR),
        (ConnectionResetError("reset"), ExecCode.DRIVER_IO_ERROR),
        (ValueError("could not convert 'X' to float"), ExecCode.DRIVER_PROTOCOL_ERROR),
        (UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad"), ExecCode.DRIVER_PROTOCOL_ERROR),
        (KeyError("k"), ExecCode.DRIVER_PROTOCOL_ERROR),
        (IndexError("i"), ExecCode.DRIVER_PROTOCOL_ERROR),
    ],
)
def test_library_errors_map_to_driver_codes(exc: Exception, code: ExecCode) -> None:
    with pytest.raises(ExecutionError) as err, driver_errors("psu1", "measure"):
        raise exc
    assert err.value.code is code
    assert err.value.message.startswith("psu1: measure")
    assert err.value.__cause__ is exc


def test_execution_errors_pass_through() -> None:
    original = ExecutionError(ExecCode.DEVICE_FAULT, "psu1: tripped")
    with pytest.raises(ExecutionError) as err, driver_errors("psu1", "x"):
        raise original
    assert err.value is original


def test_other_errors_are_left_to_the_worker() -> None:
    with pytest.raises(ZeroDivisionError), driver_errors("psu1", "x"):
        raise ZeroDivisionError


def test_unsupported() -> None:
    err = unsupported("relays", "identity")
    assert err.code is ExecCode.DRIVER_PROTOCOL_ERROR
    assert err.message == "relays: identity is not supported."


def test_id_filters() -> None:
    assert id_matches(0x100, None)
    assert id_matches(0x100, [0x100])
    assert not id_matches(0x101, [0x100])
    assert id_matches(0x7E8, [0x100, IdRange(0x7E0, 0x7EF)])
    assert not id_matches(0x7F0, [IdRange(0x7E0, 0x7EF)])
    assert not id_matches(0x100, [])

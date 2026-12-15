"""The packaged RIGOL DP832 profile: manual commands only, channel-safe, OVP and OCP switched on.

The command list and the answers come from the DP800 Series Programming Guide (Dec. 2013,
PGH03105-1110). These tests show the profile matches the manual; they do not replace the hardware
protocol (TEST_PLAN §7), so the profile stays `verified: false`.
"""

from __future__ import annotations

import re
import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest

from benchwarden.config.loader import load_profiles
from benchwarden.config.profile import DeviceProfile
from benchwarden.drivers.checks import ProtectionTargets, program_protection
from benchwarden.drivers.scpi_psu import ScpiPsu, VisaTransport
from benchwarden.errors import ExecCode, ExecutionError

VISA_FILE = Path(__file__).resolve().parents[2] / "fixtures" / "visa" / "rigol_dp832.yaml"
RESOURCE = "TCPIP0::localhost::inst0::INSTR"
TO = 1.0

# Short forms of the commands in the manual, with the page that documents each.
MANUAL = {
    "*IDN?": "2-24",
    ":INST:NSEL": "2-32",
    ":MEAS:CURR?": "2-34",
    ":MEAS:VOLT?": "2-35",
    ":OUTP:OCP": "2-54",
    ":OUTP:OCP?": "2-54",
    ":OUTP:OCP:VAL": "2-55",
    ":OUTP:OCP:VAL?": "2-55",
    ":OUTP:OVP:QUES?": "2-56",
    ":OUTP:OVP": "2-58",
    ":OUTP:OVP?": "2-58",
    ":OUTP:OVP:VAL": "2-59",
    ":OUTP:OVP:VAL?": "2-59",
    ":OUTP": "2-61",
    ":OUTP?": "2-61",
    ":SOUR{index}:CURR": "2-78",
    ":SOUR{index}:CURR?": "2-78",
    ":SOUR{index}:VOLT": "2-85",
    ":SOUR{index}:VOLT?": "2-85",
}


class Recording:
    """Wraps a transport and records every command string."""

    def __init__(self, inner: VisaTransport) -> None:
        self.inner = inner
        self.log: list[str] = []

    def write(self, command: str, *, timeout: float) -> None:
        self.log.append(command)
        self.inner.write(command, timeout=timeout)

    def query(self, command: str, *, timeout: float) -> str:
        self.log.append(command)
        return self.inner.query(command, timeout=timeout)

    def close(self) -> None:
        self.inner.close()


def dp832() -> DeviceProfile:
    profile = load_profiles().get("rigol_dp832")
    assert profile is not None
    return profile


@pytest.fixture
def psu(tmp_path: Path) -> Iterator[tuple[ScpiPsu, Recording]]:
    path = tmp_path / "rigol_dp832.yaml"
    shutil.copy(VISA_FILE, path)  # pyvisa-sim keeps one device per file: use a private copy
    rec = Recording(VisaTransport.open("psu1", RESOURCE, backend=f"{path}@sim"))
    driver = ScpiPsu("psu1", dp832(), rec, ["ch1", "ch2"])
    yield driver, rec
    driver.close()


def test_is_unverified_and_uses_only_documented_commands() -> None:
    profile = dp832()
    assert profile.verified is False
    assert profile.scpi is not None and profile.identity is not None
    commands = [c for c in profile.scpi.model_dump().values() if c is not None]
    commands.append(profile.identity.query)
    headers = {re.split(r"\s", c, maxsplit=1)[0] for c in commands}
    assert headers == set(MANUAL)


def test_every_channel_command_names_its_channel() -> None:
    """A front-panel channel change between two commands must not redirect one of them."""
    scpi = dp832().scpi
    assert scpi is not None
    for name, template in scpi.model_dump().items():
        if template is not None:
            assert "{index}" in template, name


def test_the_5_v_channel_is_not_reachable(psu: tuple[ScpiPsu, Recording]) -> None:
    driver, rec = psu
    assert dp832().channels == ["ch1", "ch2"]
    with pytest.raises(ExecutionError) as err:
        driver.set("ch3", 5.0, 1.0, timeout=TO)
    assert err.value.code is ExecCode.DRIVER_PROTOCOL_ERROR
    assert rec.log == []


def test_protection_is_switched_on_for_one_channel_only(psu: tuple[ScpiPsu, Recording]) -> None:
    """The DP832's OVP and OCP are OFF by default: the level alone would protect nothing."""
    driver, rec = psu
    caps = driver.capabilities
    assert (caps.ovp, caps.ocp, caps.trip_query) == (True, True, True)
    before = driver.get_protection("ch2", timeout=TO)
    assert (before.ovp, before.ovp_enabled, before.ocp_enabled) == (33.0, False, False)
    rec.log.clear()
    result = program_protection(
        driver, "ch2", ProtectionTargets(15.0, 2.2), dp832().native_protection, timeout=TO
    )
    assert result.ok, result.reason
    assert rec.log == [
        ":INST:NSEL 2",
        ":OUTP:OVP:VAL CH2,15.0000",
        ":OUTP:OVP CH2,ON",
        ":OUTP:OCP:VAL CH2,2.2000",
        ":OUTP:OCP CH2,ON",
        ":INST:NSEL 2",
        ":OUTP:OVP:VAL? CH2",
        ":OUTP:OCP:VAL? CH2",
        ":OUTP:OVP? CH2",
        ":OUTP:OCP? CH2",
    ]
    other = driver.get_protection("ch1", timeout=TO)
    assert (other.ovp, other.ovp_enabled, other.ocp_enabled) == (33.0, False, False)


def test_set_output_and_read_back_per_channel(psu: tuple[ScpiPsu, Recording]) -> None:
    driver, rec = psu
    driver.set("ch2", 5.0, 0.5, timeout=TO)
    driver.output("ch2", True, timeout=TO)
    assert rec.log == [
        ":INST:NSEL 2",
        ":SOUR2:VOLT 5.0000",
        ":SOUR2:CURR 0.5000",
        ":INST:NSEL 2",
        ":OUTP CH2,ON",
    ]
    ch2 = driver.read_back("ch2", timeout=TO)
    ch1 = driver.read_back("ch1", timeout=TO)
    assert (ch2.voltage, ch2.current_limit, ch2.output) == (5.0, 0.5, True)
    assert (ch1.voltage, ch1.current_limit, ch1.output) == (0.0, 3.0, False)
    driver.output("ch2", False, timeout=TO)
    assert driver.read_back("ch2", timeout=TO).output is False


def test_identity_measure_and_trip_answers(psu: tuple[ScpiPsu, Recording]) -> None:
    driver, _ = psu
    assert re.search(r"^RIGOL TECHNOLOGIES,DP832,", driver.identity(timeout=TO))
    m = driver.measure("ch1", timeout=TO)
    assert (m.voltage, m.current) == (12.001, 0.25)
    assert driver.protection_tripped("ch1", timeout=TO) is True  # the instrument answers YES
    assert driver.protection_tripped("ch2", timeout=TO) is False  # and NO

"""scpi.psu against pyvisa-sim: exact command strings, read-back, protection, errors (DRV-5)."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from benchwarden.config.loader import load_profiles
from benchwarden.config.profile import DeviceProfile
from benchwarden.drivers.base import PowerSupply
from benchwarden.drivers.scpi_psu import ScpiPsu, VisaTransport, parse_bool
from benchwarden.errors import ExecCode, ExecutionError

NORMAL = "TCPIP0::localhost::inst0::INSTR"
WRONG_IDN = "TCPIP0::localhost::inst1::INSTR"
OVP_MISMATCH = "TCPIP0::localhost::inst2::INSTR"
GARBAGE = "TCPIP0::localhost::inst3::INSTR"
OVP_STUCK_OFF = "TCPIP0::localhost::inst4::INSTR"
NO_OVP_SWITCH = "TCPIP0::localhost::inst5::INSTR"
TO = 1.0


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


def generic() -> DeviceProfile:
    profile = load_profiles().get("generic_scpi_psu")
    assert profile is not None
    return profile


def open_psu(backend: str, resource: str = NORMAL) -> tuple[ScpiPsu, Recording]:
    transport = Recording(VisaTransport.open("psu1", resource, backend=backend))
    return ScpiPsu("psu1", generic(), transport, ["ch1"]), transport


@pytest.fixture
def psu(backend: str) -> Iterator[tuple[ScpiPsu, Recording]]:
    driver, rec = open_psu(backend)
    yield driver, rec
    driver.close()


def test_conforms_and_derives_capabilities(psu: tuple[ScpiPsu, Recording]) -> None:
    driver, _ = psu
    assert isinstance(driver, PowerSupply)
    caps = driver.capabilities
    assert (caps.channels, caps.identity, caps.ovp, caps.ocp, caps.trip_query) == (
        ("ch1",),
        True,
        True,
        False,  # the generic profile has no OCP templates
        True,
    )
    assert driver.device_id == "psu1"


def test_identity(psu: tuple[ScpiPsu, Recording]) -> None:
    driver, rec = psu
    assert driver.identity(timeout=TO) == "ACME,PSU-3000,SN1234,1.02"
    assert rec.log == ["*IDN?"]


def test_set_sends_the_profile_templates(psu: tuple[ScpiPsu, Recording]) -> None:
    driver, rec = psu
    driver.set("ch1", 12.0, 2.0, timeout=TO)
    assert rec.log == ["VOLT 12.0000", "CURR 2.0000"]


def test_output_and_read_back(psu: tuple[ScpiPsu, Recording]) -> None:
    driver, rec = psu
    driver.set("ch1", 13.5, 1.25, timeout=TO)
    driver.output("ch1", True, timeout=TO)
    rb = driver.read_back("ch1", timeout=TO)
    assert (rb.voltage, rb.current_limit, rb.output) == (13.5, 1.25, True)
    driver.output("ch1", False, timeout=TO)
    assert not driver.read_back("ch1", timeout=TO).output
    assert rec.log == [
        "VOLT 13.5000",
        "CURR 1.2500",
        "OUTP ON",
        "VOLT?",
        "CURR?",
        "OUTP?",
        "OUTP OFF",
        "VOLT?",
        "CURR?",
        "OUTP?",
    ]


def test_measure(psu: tuple[ScpiPsu, Recording]) -> None:
    driver, rec = psu
    m = driver.measure("ch1", timeout=TO)
    assert (m.voltage, m.current) == (0.0, 0.0)
    assert rec.log == ["MEAS:VOLT?", "MEAS:CURR?"]


def test_protection_program_and_read_back(psu: tuple[ScpiPsu, Recording]) -> None:
    driver, rec = psu
    driver.set_protection("ch1", ovp=15.0, ocp=None, timeout=TO)
    p = driver.get_protection("ch1", timeout=TO)
    assert (p.ovp, p.ocp) == (15.0, None)
    assert (p.ovp_enabled, p.ocp_enabled) == (True, None)
    assert driver.protection_tripped("ch1", timeout=TO) is False
    assert rec.log == [
        "VOLT:PROT 15.0000",
        "VOLT:PROT:STAT ON",  # the level alone does not switch the protection on (ADR-0039)
        "VOLT:PROT?",
        "VOLT:PROT:STAT?",
        "VOLT:PROT:TRIP?",
    ]


def test_the_ovp_switch_is_reported_as_the_instrument_has_it(
    psu: tuple[ScpiPsu, Recording],
) -> None:
    driver, _ = psu
    assert driver.get_protection("ch1", timeout=TO).ovp_enabled is False  # OFF at power-on


def test_always_on_protection_sends_no_switch_command(backend: str) -> None:
    data = generic().model_dump()
    data["scpi"] |= {"enable_ovp": None, "get_ovp_enabled": None}
    data["native_protection"] |= {"ovp_always_on": True}
    rec = Recording(VisaTransport.open("psu1", NO_OVP_SWITCH, backend=backend))
    driver = ScpiPsu("psu1", DeviceProfile.model_validate(data), rec, ["ch1"])
    driver.set_protection("ch1", ovp=15.0, ocp=None, timeout=TO)
    p = driver.get_protection("ch1", timeout=TO)
    assert (p.ovp, p.ovp_enabled) == (15.0, True)
    assert rec.log == ["VOLT:PROT 15.0000", "VOLT:PROT?"]
    driver.close()


def test_ocp_is_unsupported_without_templates(psu: tuple[ScpiPsu, Recording]) -> None:
    driver, rec = psu
    with pytest.raises(ExecutionError, match="OCP programming is not supported"):
        driver.set_protection("ch1", ovp=None, ocp=1.0, timeout=TO)
    assert rec.log == []


def test_ovp_mismatch_variant_reads_back_a_different_level(backend: str) -> None:
    driver, _ = open_psu(backend, OVP_MISMATCH)
    driver.set_protection("ch1", ovp=15.0, ocp=None, timeout=TO)
    assert driver.get_protection("ch1", timeout=TO).ovp == 16.0
    driver.close()


def test_wrong_idn_variant(backend: str) -> None:
    driver, _ = open_psu(backend, WRONG_IDN)
    assert driver.identity(timeout=TO) == "Other Vendor,X1,0,1.0"
    driver.close()


def test_garbage_answer_is_a_protocol_error(backend: str) -> None:
    driver, _ = open_psu(backend, GARBAGE)
    with pytest.raises(ExecutionError) as err:
        driver.measure("ch1", timeout=TO)
    assert err.value.code is ExecCode.DRIVER_PROTOCOL_ERROR
    assert "measure got an unexpected answer" in err.value.message
    driver.close()


def test_out_of_range_write_surfaces_on_the_next_query(psu: tuple[ScpiPsu, Recording]) -> None:
    driver, _ = psu
    driver.set("ch1", 99.0, 1.0, timeout=TO)  # the instrument rejects it ("ERROR" queued)
    with pytest.raises(ExecutionError) as err:
        driver.read_back("ch1", timeout=TO)
    assert err.value.code is ExecCode.DRIVER_PROTOCOL_ERROR


def test_unknown_channel(psu: tuple[ScpiPsu, Recording]) -> None:
    driver, rec = psu
    with pytest.raises(ExecutionError, match="no channel 'ch2'"):
        driver.output("ch2", True, timeout=TO)
    assert rec.log == []


def test_open_failure_is_an_io_error(monkeypatch: pytest.MonkeyPatch) -> None:
    import pyvisa

    def refuse(*args: object) -> object:
        raise pyvisa.errors.VisaIOError(pyvisa.constants.StatusCode.error_resource_not_found)

    monkeypatch.setattr(pyvisa, "ResourceManager", refuse)
    with pytest.raises(ExecutionError) as err:
        VisaTransport.open("psu1", "TCPIP0::192.0.2.1::INSTR")
    assert err.value.code is ExecCode.DRIVER_IO_ERROR
    assert "cannot open" in err.value.message


# ---------------------------------------------------------------- templates without pyvisa-sim
class FakeTransport:
    def __init__(self, answers: dict[str, str] | None = None) -> None:
        self.log: list[str] = []
        self.answers = answers or {}
        self.closed = False

    def write(self, command: str, *, timeout: float) -> None:
        self.log.append(command)

    def query(self, command: str, *, timeout: float) -> str:
        self.log.append(command)
        return self.answers.get(command, "0")

    def close(self) -> None:
        self.closed = True


def multi_channel() -> DeviceProfile:
    data = generic().model_dump(by_alias=True)
    data.update(id="two_channel", channels=["ch1", "ch2"])
    data["scpi"].update(
        select_channel="INST:NSEL {index}",
        set_ocp="CURR:PROT {value:.3f}",
        get_ocp="CURR:PROT?",
        enable_ocp="CURR:PROT:STAT ON",
        get_ocp_enabled="CURR:PROT:STAT?",
        get_protection_tripped=None,
    )
    data["native_protection"].update(ocp=True)
    return DeviceProfile.model_validate(data)


def test_select_channel_precedes_every_channel_operation() -> None:
    io = FakeTransport({"CURR:PROT?": "2.200"})
    driver = ScpiPsu("psu2", multi_channel(), io, ["ch1", "ch2"])
    driver.set("ch2", 5.0, 0.5, timeout=TO)
    driver.output("ch1", True, timeout=TO)
    driver.set_protection("ch2", ovp=6.0, ocp=0.7, timeout=TO)
    assert driver.get_protection("ch2", timeout=TO).ocp == 2.2
    assert driver.capabilities.ocp
    assert driver.protection_tripped("ch2", timeout=TO) is None  # no trip query template
    assert io.log == [
        "INST:NSEL 2",
        "VOLT 5.0000",
        "CURR 0.5000",
        "INST:NSEL 1",
        "OUTP ON",
        "INST:NSEL 2",
        "VOLT:PROT 6.0000",
        "VOLT:PROT:STAT ON",
        "CURR:PROT 0.700",
        "CURR:PROT:STAT ON",
        "INST:NSEL 2",
        "VOLT:PROT?",
        "CURR:PROT?",
        "VOLT:PROT:STAT?",
        "CURR:PROT:STAT?",
    ]
    driver.close()
    assert io.closed


def test_profile_without_identity_or_ovp_templates() -> None:
    data = generic().model_dump(by_alias=True)
    data.update(identity=None)
    data["scpi"].update(set_ovp=None, get_ovp=None)
    data["native_protection"].update(ovp=False)
    driver = ScpiPsu("psu1", DeviceProfile.model_validate(data), FakeTransport(), ["ch1"])
    assert not driver.capabilities.identity and not driver.capabilities.ovp
    with pytest.raises(ExecutionError, match="identity is not supported"):
        driver.identity(timeout=TO)
    with pytest.raises(ExecutionError, match="OVP programming is not supported"):
        driver.set_protection("ch1", ovp=15.0, ocp=None, timeout=TO)
    p = driver.get_protection("ch1", timeout=TO)
    assert (p.ovp, p.ovp_enabled) == (None, None)


def test_profile_without_scpi_is_refused() -> None:
    sim_profile = load_profiles().get("sim_psu_30v5a")
    assert sim_profile is not None
    with pytest.raises(ValueError, match="no scpi templates"):
        ScpiPsu("psu1", sim_profile, FakeTransport(), ["ch1"])


@pytest.mark.parametrize(
    ("text", "value"),
    [("1", True), ("0", False), ("ON", True), ("off", False), (" 1.0\n", True), ("0.000", False)],
)
def test_parse_bool(text: str, value: bool) -> None:
    assert parse_bool(text) is value


def test_parse_bool_rejects_garbage() -> None:
    with pytest.raises(ValueError):
        parse_bool("maybe")


# ---------------------------------------------------------------- VISA error mapping
class FakeResource:
    def __init__(self, error: Exception) -> None:
        self.error = error
        self.timeout = 0

    def write(self, command: str) -> None:
        raise self.error

    def query(self, command: str) -> str:
        raise self.error

    def close(self) -> None:
        raise self.error


def visa_errors() -> list[tuple[Exception, ExecCode]]:
    import pyvisa

    timeout = pyvisa.errors.VisaIOError(pyvisa.constants.StatusCode.error_timeout)
    io_error = pyvisa.errors.VisaIOError(pyvisa.constants.StatusCode.error_connection_lost)
    other = pyvisa.errors.InvalidSession()
    return [
        (timeout, ExecCode.DRIVER_TIMEOUT),
        (io_error, ExecCode.DRIVER_IO_ERROR),
        (other, ExecCode.DRIVER_IO_ERROR),
    ]


@pytest.mark.parametrize(("error", "code"), visa_errors())
def test_visa_errors_map_to_driver_codes(error: Exception, code: ExecCode) -> None:
    driver = ScpiPsu("psu1", generic(), VisaTransport(FakeResource(error)), ["ch1"])
    for call in (
        lambda: driver.identity(timeout=TO),
        lambda: driver.output("ch1", True, timeout=TO),
        driver.close,
    ):
        with pytest.raises(ExecutionError) as err:
            call()
        assert err.value.code is code

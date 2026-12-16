"""Identity pinning and native protection helpers on sim + pyvisa-sim (DRV-7, DRV-8).

These are the driver-level halves of T-INV9-ovp-ok / T-INV9-ovp-mismatch; the executor wiring
(disable the device, audit, deny DEVICE_DISABLED) follows in Phase 5.
"""

from __future__ import annotations

import pytest

from benchwarden.config.bench import NativeProtection
from benchwarden.config.loader import load_profiles
from benchwarden.config.profile import NativeProtectionCaps
from benchwarden.drivers.base import Protection
from benchwarden.drivers.checks import (
    ProtectionTargets,
    check_identity,
    program_protection,
    protection_targets,
    verify_protection,
)

from .conftest import TO, Sim
from .test_scpi_psu import (
    NO_OVP_SWITCH,
    NORMAL,
    OVP_MISMATCH,
    OVP_STUCK_OFF,
    WRONG_IDN,
    open_psu,
)

SIM_CAPS = NativeProtectionCaps(
    ovp=True, ocp=True, readback_tolerance_v=0.01, readback_tolerance_a=0.01
)


def generic_caps() -> NativeProtectionCaps:
    profile = load_profiles().get("generic_scpi_psu")
    assert profile is not None
    return profile.native_protection


# ---------------------------------------------------------------- identity (DRV-7)
def test_identity_matches_the_pin(sim: Sim) -> None:
    result = check_identity(sim.psu, "BenchWarden,SimPSU", timeout=TO)
    assert (result.ok, result.identity, result.reason) == (
        True,
        "BenchWarden,SimPSU,SIM0001,0.1",
        None,
    )


def test_identity_mismatch_on_the_sim(sim: Sim) -> None:
    sim.world.set_fault("psu1", wrong_identity=True)
    result = check_identity(sim.psu, "BenchWarden,SimPSU", timeout=TO)
    assert not result.ok
    assert result.identity == "BenchWarden,OtherPSU,SIM9999,0.1"
    assert "does not match expect_identity" in (result.reason or "")


def test_identity_mismatch_on_pyvisa_sim(backend: str) -> None:
    driver, _ = open_psu(backend, WRONG_IDN)
    result = check_identity(driver, r"^ACME,PSU-3000", timeout=TO)
    assert not result.ok
    driver.close()
    driver, _ = open_psu(backend, NORMAL)
    assert check_identity(driver, r"^ACME,PSU-3000", timeout=TO).ok
    driver.close()


def test_identity_query_failure(sim: Sim) -> None:
    sim.world.set_fault("psu1", timeout=True)
    result = check_identity(sim.psu, "BenchWarden", timeout=TO)
    assert (result.ok, result.identity) == (False, None)
    assert "identity query failed" in (result.reason or "")


def test_no_pin_reports_the_identity(sim: Sim) -> None:
    result = check_identity(sim.psu, None, timeout=TO)
    assert result.ok and result.identity == "BenchWarden,SimPSU,SIM0001,0.1"


def test_device_without_identity_support(sim: Sim) -> None:
    result = check_identity(sim.relays, "anything", timeout=TO)
    assert not result.ok and "not supported" in (result.reason or "")


# ---------------------------------------------------------------- targets
def test_targets_are_policy_maximum_plus_margin() -> None:
    margins = NativeProtection(ovp_margin_v=0.5, ocp_margin_a=0.2)
    assert protection_targets(14.5, 3.0, margins, SIM_CAPS) == ProtectionTargets(15.0, 3.2)
    assert protection_targets(14.5, 3.0, margins, generic_caps()) == ProtectionTargets(15.0, None)
    assert protection_targets(None, None, margins, SIM_CAPS) == ProtectionTargets(None, None)


# ---------------------------------------------------------------- programming (DRV-8)
def test_program_and_verify_on_the_sim(sim: Sim) -> None:
    targets = ProtectionTargets(15.0, 3.2)
    result = program_protection(sim.psu, "ch1", targets, SIM_CAPS, timeout=TO)
    assert result.ok, result.reason
    assert sim.world.psu_truth("psu1", "ch1").ovp == 15.0
    assert verify_protection(sim.psu, "ch1", targets, SIM_CAPS, timeout=TO).ok


def test_ovp_read_back_mismatch_fails_on_the_sim(sim: Sim) -> None:
    sim.world.set_fault("psu1", ovp_readback_mismatch=0.5)
    result = program_protection(sim.psu, "ch1", ProtectionTargets(15.0, None), SIM_CAPS, timeout=TO)
    assert not result.ok
    assert result.reason == "OVP read back as 15.5 V, expected 15 V (tolerance 0.01 V)"
    assert result.readback is not None and result.readback.ovp == 15.5


def test_read_back_within_tolerance_passes(sim: Sim) -> None:
    sim.world.set_fault("psu1", ovp_readback_mismatch=0.005)
    assert program_protection(
        sim.psu, "ch1", ProtectionTargets(15.0, None), SIM_CAPS, timeout=TO
    ).ok


def test_ocp_mismatch(sim: Sim) -> None:
    targets = ProtectionTargets(15.0, 3.2)
    sim.psu.set_protection("ch1", ovp=15.0, ocp=4.0, timeout=TO)
    result = verify_protection(sim.psu, "ch1", targets, SIM_CAPS, timeout=TO)
    assert not result.ok and "OCP read back as 4 A" in (result.reason or "")


def test_program_and_verify_on_pyvisa_sim(backend: str) -> None:
    driver, rec = open_psu(backend, NORMAL)
    result = program_protection(
        driver, "ch1", ProtectionTargets(15.0, None), generic_caps(), timeout=TO
    )
    assert result.ok, result.reason
    assert rec.log == [
        "VOLT:PROT 15.0000",
        "VOLT:PROT:STAT ON",
        "VOLT:PROT?",
        "VOLT:PROT:STAT?",
    ]
    driver.close()


def test_a_correct_level_with_the_switch_off_fails_on_pyvisa_sim(backend: str) -> None:
    """T-INV9-ovp-off: the level reads back right, but the instrument's OVP is off."""
    driver, _ = open_psu(backend, OVP_STUCK_OFF)
    result = program_protection(
        driver, "ch1", ProtectionTargets(15.0, None), generic_caps(), timeout=TO
    )
    assert result.readback is not None and result.readback.ovp == 15.0
    assert not result.ok
    assert result.reason == "OVP is set to 15 V but switched off on the instrument"
    driver.close()


def test_an_instrument_without_the_switch_command_fails(backend: str) -> None:
    driver, _ = open_psu(backend, NO_OVP_SWITCH)
    result = program_protection(
        driver, "ch1", ProtectionTargets(15.0, None), generic_caps(), timeout=TO
    )
    assert not result.ok and "reading protection failed" in (result.reason or "")
    driver.close()


def test_the_switch_is_verified_on_the_sim(sim: Sim) -> None:
    sim.world.set_fault("psu1", protection_off=True)
    result = program_protection(sim.psu, "ch1", ProtectionTargets(15.0, 3.2), SIM_CAPS, timeout=TO)
    assert not result.ok and "OVP is set to 15 V but switched off" in (result.reason or "")
    sim.world.clear_faults()
    assert program_protection(sim.psu, "ch1", ProtectionTargets(15.0, 3.2), SIM_CAPS, timeout=TO).ok


def test_an_unreported_switch_is_not_taken_as_on(sim: Sim, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail closed: a driver that does not report the state has not verified it."""
    for readback, want in (
        (Protection(15.0, 3.2), "OVP"),
        (Protection(15.0, 3.2, ovp_enabled=True), "OCP"),
    ):
        monkeypatch.setattr(sim.psu, "get_protection", lambda ch, *, timeout, r=readback: r)
        result = verify_protection(
            sim.psu, "ch1", ProtectionTargets(15.0, 3.2), SIM_CAPS, timeout=TO
        )
        assert result.reason == f"whether {want} is switched on was not reported"


def test_ovp_mismatch_on_pyvisa_sim(backend: str) -> None:
    driver, _ = open_psu(backend, OVP_MISMATCH)
    result = program_protection(
        driver, "ch1", ProtectionTargets(15.0, None), generic_caps(), timeout=TO
    )
    assert not result.ok
    assert "OVP read back as 16 V, expected 15 V" in (result.reason or "")
    driver.close()


def test_programming_failure(sim: Sim) -> None:
    result = program_protection(sim.psu, "ch1", ProtectionTargets(99.0, None), SIM_CAPS, timeout=TO)
    assert not result.ok and "programming protection failed" in (result.reason or "")


def test_read_back_failure(sim: Sim) -> None:
    sim.psu.set_protection("ch1", ovp=15.0, ocp=None, timeout=TO)
    sim.world.set_fault("psu1", timeout=True)
    result = verify_protection(sim.psu, "ch1", ProtectionTargets(15.0, None), SIM_CAPS, timeout=TO)
    assert not result.ok and "reading protection failed" in (result.reason or "")


def test_missing_read_back(sim: Sim) -> None:
    sim.world.psus["psu1"].channels["ch1"].ocp = None
    result = verify_protection(sim.psu, "ch1", ProtectionTargets(None, 3.2), SIM_CAPS, timeout=TO)
    assert result.reason == "OCP read-back is missing (expected 3.2 A)"


def test_nothing_to_program(sim: Sim) -> None:
    result = program_protection(sim.psu, "ch1", ProtectionTargets(None, None), SIM_CAPS, timeout=TO)
    assert not result.ok and result.reason == "there is no protection level to program"


@pytest.mark.parametrize("unused", [None])
def test_verify_ignores_untargeted_levels(sim: Sim, unused: None) -> None:
    sim.psu.set_protection("ch1", ovp=15.0, ocp=None, timeout=TO)
    assert verify_protection(sim.psu, "ch1", ProtectionTargets(15.0, None), SIM_CAPS, timeout=TO).ok

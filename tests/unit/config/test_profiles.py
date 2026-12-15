"""Packaged device profiles (CFG-10): they load, carry the right verified flag, and the generic
profile uses only standard SCPI-99 commands (never invented vendor commands)."""

from __future__ import annotations

import re

from benchwarden.config.loader import load_profiles

# SCPI-99 command headers the generic profile may use (SOURce/OUTPut/MEASure subsystems,
# short forms). Anything else needs a model-specific profile with a programming-manual reference.
SCPI99_HEADERS = {
    "VOLT",
    "VOLT?",
    "CURR",
    "CURR?",
    "OUTP",
    "OUTP?",
    "MEAS:VOLT?",
    "MEAS:CURR?",
    "VOLT:PROT",
    "VOLT:PROT?",
    "VOLT:PROT:STAT",  # SCPI-99 vol. 2, 19.23.8.2
    "VOLT:PROT:STAT?",
    "VOLT:PROT:TRIP?",
    "*IDN?",
}


def test_packaged_profiles_load_with_their_verified_flags() -> None:
    profiles = load_profiles()
    sim = profiles.get("sim_psu_30v5a")
    generic = profiles.get("generic_scpi_psu")
    assert sim is not None and generic is not None
    assert sim.verified is True  # the simulator is the reference implementation
    assert sim.scpi is None
    assert generic.verified is False  # never tested on a specific instrument


def test_generic_profile_uses_only_scpi99_headers() -> None:
    generic = load_profiles().get("generic_scpi_psu")
    assert generic is not None and generic.scpi is not None and generic.identity is not None
    commands = [v for v in generic.scpi.model_dump().values() if v is not None]
    commands.append(generic.identity.query)
    headers = {re.split(r"\s", c, maxsplit=1)[0] for c in commands}
    assert headers <= SCPI99_HEADERS, headers - SCPI99_HEADERS

# ADR-0039: A protection level is not protection: verify that OVP/OCP is switched on

- **Status:** Accepted
- **Date:** 2026-12-15
- **Deciders:** project owner ("yes" to building the fix and the format change, 15 Dec 2026)

## Context

INV-9 promises that a supply's own OVP (and OCP) backs the policy limits. BenchWarden programmed
the level, read it back and called the protection verified. On many supplies the level and the
on/off state are separate. SCPI-99 has both (`VOLTage:PROTection[:LEVel]` and `:STATe`, vol. 2,
19.23.8) and puts the state at ON after `*RST`, but instruments differ: the RIGOL DP800 series
starts with OVP and OCP **off** (programming guide PGH03105-1110, p. 2-54, 2-58). Such a supply
accepted the level, read it back correctly and passed the check with its protection off. Found
while writing the DP832 profile; reproduced in simulation, not on an instrument. 0.1.0rc2
is affected, with `generic_scpi_psu` and any custom profile that only has the level.

## Decision

1. **Profile format.** New optional templates `enable_ovp`, `get_ovp_enabled`, `enable_ocp` and
   `get_ocp_enabled`, and the flags `native_protection.ovp_always_on` and `ocp_always_on`.
2. **A declared protection must say how it is switched on.** With `ovp: true`, a profile with SCPI
   templates needs both new templates or `ovp_always_on: true`. Neither, or both, is a load-time
   error. The same holds for OCP. Simulator profiles (`scpi: null`) are exempt: the simulator
   reports the state itself.
3. **Programming** sends the level first, then the switch.
4. **Verification** needs the right level *and* the state on. `Protection` carries `ovp_enabled`
   and `ocp_enabled`; `None` means "not reported" and fails the check (fail closed). The result is
   the existing one: the device is disabled, and an energized bench goes to its safe state.
5. **`generic_scpi_psu`** uses the standard `VOLT:PROT:STAT ON` and `VOLT:PROT:STAT?`.
6. **Simulator.** New fault knob `protection_off`: levels are kept, nothing trips, and the
   read-back says so (T-INV9-ovp-off).

## Consequences

- **Breaking, on purpose.** A custom profile with `ovp: true` and no switch no longer loads until
  its author checks the manual. A supply without `VOLT:PROT:STAT` is disabled when it is used with
  `generic_scpi_psu` and `mode: required`; it needs its own profile with `ovp_always_on: true`. A
  warning instead would have left the gap open on exactly the benches that have it.
- The format stays at `version: 1`: it may change before 1.0 with a changelog entry (POLICY_SPEC
  §10).
- `ovp_always_on` is the profile author's claim. BenchWarden cannot check it; the hardware protocol
  (TEST_PLAN §7) does.
- Each check costs up to four more short commands per channel.

## Alternatives

- **Hide the switch in `set_ovp`** as a compound command: nothing would read the state back, so the
  check would still pass when the switch did not take effect.
- **Declare no native protection** for such supplies: honest, but gives up the hardware backstop.

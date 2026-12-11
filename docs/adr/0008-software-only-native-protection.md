# ADR-0008: Software-only; hardware-backed limits via instrument-native OVP/OCP

- **Status:** Accepted
- **Date:** 2026-10-01
- **Deciders:** project owner (from the v0.1 specification, ARCHITECTURE §21)

## Context

Custom hardware (an envelope node or gateway) is out of scope for v0.1. A software-only guardrail
still needs a backstop for the cases where software can't act: the server process crashes, or the
host hangs.

## Decision

BenchWarden ships no hardware. For each PSU channel with `native_protection: required`, it does this
before the first actuation:
1. Program the instrument's own over-voltage protection to the policy maximum plus a margin, and
   over-current protection the same way where the profile supports it.
2. Read the settings back and verify them within the profile tolerance.
3. Re-verify after errors and periodically while energized.

If programming or verification fails, the device is disabled (INV-9).

## Consequences

- Limits are enforced by the instrument even when BenchWarden is not running.
- This depends on correct device profiles. Profiles stay `verified: false` until the hardware
  protocol (TEST_PLAN §7) has passed.
- BenchWarden remains an operational guardrail on top of the lab's hardwired safety chain. It is
  never marketed as a safety function.

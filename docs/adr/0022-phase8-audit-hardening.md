# ADR-0022: Hardening after the Phase 8 audit

- **Status:** Accepted
- **Date:** 2026-10-06
- **Deciders:** project owner ("start the hardening phase"; the open choice on a missing maximum
  follows the recommended option)

## Context

An independent audit of the release candidate against the Definition of Done and INV-1…INV-14
reproduced safety defects that the tests did not catch (STATUS known issues 47-51) and listed
lower-severity gaps. All four reproductions were confirmed before this phase.

## Decision

1. **Long reads never delay safe-state (finding 1, INV-8, NFR-PERF-3).** `can.read` and
   `serial.read` take a `cancelled` hook (`CanBus.receive`, `SerialPort.read`); the drivers check it
   at least every 50 ms (`CANCEL_POLL_S`) and raise `CANCELLED`. The executor ties it to the
   safety epoch of the command: once a pass fences that epoch, the read ends, the worker is free,
   and the pass's steps run within one poll. No new path reaches the drivers; the check is a
   predicate on the epoch, not a call into the device.
2. **Device checks run in the decision's epoch (finding 2, INV-7).** When the gate decides that a
   device's checks are due it returns the epoch of that decision (`_ChecksDue`); the checks are
   skipped if a pass began since, and their jobs carry that epoch, so a pass that begins while
   they are queued drops them. The monitor's re-verification uses the gate's (state, epoch)
   snapshot the same way.
3. **Protection follows the policy (finding 3, INV-9).** A verification records the policy hash it
   programmed for; any other current hash makes the device due again, so a reload re-programs
   OVP/OCP before the next energizing command and, while energized, from the monitor.
4. **Every allowed `psu.set` has a maximum (finding 4, INV-4/INV-9).** A missing
   `limits.voltage.max` or `limits.current_limit.max` on an allowed `psu.set` rule is a load error
   (POLICY_SPEC §9 rule 2), not a warning; the engine never falls back to the profile rating.
5. **Setpoints are read back (INV-4).** After `psu.set`, a PSU with read-back must report the
   requested setpoints within the profile's `readback_tolerance_v/_a`; otherwise `DEVICE_FAULT`
   (safe-state + latch). This catches an instrument that clamps and a profile template that
   rounds (`{value:.0f}`).
6. **The admin path is a deployment concern (finding 5, INV-5).** INV-5 is enforced at the MCP
   boundary. The README, HARDWARE.md §8 and THREAT_MODEL (T19) now say plainly that an agent with
   a shell as the server's OS user can reach the admin CLI, and recommend a dedicated service user
   plus Claude Code deny rules as an extra layer.
7. **I/O errors count toward a driver fault (finding 7, EXE-6).** `DRIVER_IO_ERROR` counts like a
   timeout toward the 3 consecutive failures; `DRIVER_PROTOCOL_ERROR` does not (an instrument
   answers a refused command with one).
8. **No batch files as actions (finding 8, INV-11).** `.bat`/`.cmd` in `allowed_executables` is a
   load error (rule 9), and an executable that resolves to one at run time is refused (PATHEXT).
9. **Capture audit fails closed (INV-2 note).** An audit failure on `capture_started`/
   `capture_stopped` triggers safe-state + latch at once and the capture raises.
10. **Tests and CI (findings 6, 9).** The chaos machine gains `small_run` (TEST_PLAN §4
    `start_small_run`/`abort_run`), treats read jobs as reads (INV-2 covers actuation) and flags any
    actuation inside a monitor or read job in every state. CI runs the benchmarks in their own job
    without coverage. The audit chain is still verified at teardown, not after every step
    (concurrent writers would make a per-step check flaky).
11. **Addendum after the second audit.**
    - **Agent-controlled patterns are matched with a time budget and without the GIL**
      (`benchwarden.patterns`, the `regex` module, Apache-2.0: a new runtime dependency). `re` held
      the GIL for a whole match, so `(a+)+$` on a few dozen bytes froze every thread for seconds,
      the lease watchdog and safe-state included. `serial.read`/`serial.expect` patterns and action
      string params now match with `concurrent=True` and 50 ms per match; a runaway pattern is a
      `DRIVER_PROTOCOL_ERROR` (not counted toward a driver fault).
    - **Reads also stop while a pass is running**, not only when one began after their decision:
      a read decided during SAFING carries the new epoch, so `cancelled()` also checks the state.
    - **A policy reload re-verifies at once** (`reverify_due` from the reload), so protection
      follows the new maxima even with the monitor disabled.
    - Packaging: `hatchling>=1.27` for list-form `license-files`.
12. **Residual risk documented (finding 10).** `session_release` without `safe_state` leaving an
    energized bench is listed in the README and THREAT_MODEL.

## Consequences

- A policy that relied on the rating as the only bound no longer loads; add the maxima.
- Every `psu.set` costs one read-back query on instruments that support it.
- The read-back and the policy-hash re-verification add instrument traffic but no new path past
  the executor.

# ADR-0016: Device workers, tickets, the simulator model, actions and doctor

- **Status:** Accepted
- **Date:** 2026-10-02
- **Deciders:** project owner (Phase 4 plan approval)

## Context

Phase 4 implements the drivers, device workers, simulator, action runner and `doctor`
(ARCHITECTURE §8.5, §8.6, §11; POLICY_SPEC §3–§4). The spec left these points open:

- **The INV-1 runtime guard.** Only the executor, safety and monitor may "construct" a worker
  ticket. Python cannot stop a module from constructing a class.
- **A hung driver call.** A worker thread blocked in a driver call can't be killed, and every
  later job, safe-state included, would queue behind it.
- **`expect_identity` on drivers that report no identity** (relays, CAN, serial).
- **Where `doctor` probes devices.** The CLI may not import `drivers` (import-linter), and that
  INV-1 contract must not be widened.
- **Details:** how simulated time advances, what the sim PSU does under load, the sim ECU's
  diagnostic protocol, how CAN frames reach both `receive()` and traces, and the action runner's
  output and kill rules.

## Decision

The owner accepted the plan's recommendations.

1. **Tickets are a capability.**
   - A `DeviceWorker` accepts a job only with a `Ticket` minted by its own `TicketIssuer`.
   - Tickets are single-use (a random nonce) and bound to one device and one priority.
   - The composition root gives the issuer to the executor, the safety runtime and the monitor
     only. Import-linter already restricts who imports `drivers`.
   - A hand-built, reused, altered or foreign ticket raises `TicketRejected` (INTERNAL_ERROR).
     This is T-INV1-ticket.
   - No caller-module inspection: it is fragile and can't be tested meaningfully.
2. **Hung calls make the worker *stuck*, not replaced.**
   - A supervisor thread fails the overrunning job with DRIVER_TIMEOUT.
   - Every queued and new job then fails at once with DEVICE_FAULT until the hung call returns.
     Safe-state therefore never waits on a stuck device and moves on to the next one.
   - When the call returns, its result is discarded and `needs_reverify` is set.
   - A replacement thread is not used, because two calls could then reach one instrument at once.
3. **Identity pins only where an identity exists.** `expect_identity` on a driver that can't
   report one is a load-time error. Only `sim.psu` and `scpi.psu` with an identity query in the
   profile report one (POLICY_SPEC §9, rule 11). Pins are matched with `re.search`.
4. **`doctor` lives in `services/bench.py`.** That module is the composition code the
   `drivers-choke-point` contract already allows.
   - It only connects, queries the identity and reads protection levels; nothing is actuated.
   - It skips device probes while `<data_dir>/run/server.json` names a live process.
   - The CLI imports only `services`. The contract is unchanged.
5. **Simulated time.**
   - `SimWorld.tick()` advances the ECU to `clock.monotonic()`. Tests use a FakeClock; the server
     uses `start()`, a 10 ms real-time ticker.
   - Sim *read windows* (CAN receive, serial read) are real time, so a fake world clock can never
     make them spin forever.
6. **Sim electrical model.**
   - Within the current limit the PSU delivers the set voltage. Above it, the PSU is in
     constant-current mode: current = limit, voltage scaled down (ohmic load).
   - OVP trips when the output is on and the setpoint is above the OVP level. OCP trips when the
     load demands more than the OCP level. A trip turns the output off and sets the flag; enabling
     the output clears the flag and re-checks.
   - Setpoints above the profile rating are refused like a real instrument (`-222`).
   - Protection levels default to 110 % of the rating until they are programmed.
7. **Sim ECU.**
   - Brown-out counts marginal power-ons: power-on below `brownout_below_v`, failing every Nth or
     with a seeded rate. A failed boot prints `BROWNOUT RESET` and stays silent at idle current.
   - `overcurrent` makes a running ECU demand 1.2 × the current limit.
   - Diagnostics are a documented minimal UDS subset:
     - `10 xx` → `50 xx`
     - `3E 00` → `7E 00`
     - `22 F1 89` → the firmware version as 3 bytes
     - anything else → `7F sid 11`, padded with `0xAA`
   - Fault knobs can be changed at runtime through `ecu.faults`.
8. **Sim fault knobs per device:** `hang`, `timeout`, `wrong_identity`, `ovp_readback_mismatch`
   (volts added to the OVP read-back) and `bus_error`, set with `SimWorld.set_fault()`.
9. **CAN.**
   - One reader thread per bus feeds a bounded, sequence-numbered queue and the active traces.
   - `receive()` returns only frames that arrive after it is called; it counts matches beyond
     `max_frames` and reports overflow drops.
   - Traces include transmitted frames, periodic ones through python-can's `modifier_callback`.
   - Traces are written to a file path; the caller registers the artifact.
10. **Actions.** The runner checks params again, after the policy engine.
    - File params are confined with `core.artifacts.confine()` and must stay regular files with an
      allowed extension after resolving.
    - An optional param that was not given drops its argv element.
    - argv[0] must be listed literally in `allowed_executables` and resolve to the same file. Bare
      names are resolved only through the child's own PATH.
    - Output is capped at 1 MiB to the sink, with a 2 KiB tail kept.
    - On timeout or cancel: SIGTERM to the process group, then SIGKILL after 2 s.
    - A refusal raises ACTION_FAILED before anything starts.
11. **SCPI.**
    - The driver talks to a `ScpiTransport` (write/query), so tests can record the exact command
      strings.
    - pyvisa-sim keeps one device per definition file, so each test uses a private copy of
      `tests/fixtures/visa/generic_psu.yaml`.
12. **Registry.** `build_drivers()` reports a failure per device and does not abort the bench, so
    P5 can disable a single device.
13. **New module:** `drivers/checks.py` (identity pinning and protection
    programming/verification helpers for the P5 executor).

## Consequences

- INV-1 has a runtime guard on top of the import contract, and P5 only has to hand the issuer to
  its three modules.
- A wedged instrument costs one timeout and then fails fast. P5 must re-verify a device whose
  worker reports `needs_reverify` before actuating it again.
- `doctor` works on the sim bench and on real benches, even while their devices are disconnected.
  It can't probe devices while the server holds them; P6 can query through the admin API instead.
- New dev dependency: `types-pyserial` (stubs for `mypy --strict`).
- ARCHITECTURE §4, §8.5, §11 and §13 and POLICY_SPEC §3.2 and §9 are updated in the same commit.

## Addendum (2026-10-02, after the Phase 4 report)

- **Protection headroom warning.** Rule 2 now warns at load time when OVP/OCP would be
  programmed above the profile rating. The target is the policy maximum (or the rating if there
  is none) plus the margin. Many instruments refuse such levels, and the device would then be
  disabled at its first actuation. The behaviour stays fail-closed; the warning surfaces it
  earlier.
- **Windows.**
  - `doctor` checks a server pid with `OpenProcess`/`GetExitCodeProcess`; `os.kill(pid, 0)` would
    send CTRL_C there.
  - The action runner sends CTRL_BREAK to the action's process group before `kill()`, so children
    are stopped too.
  - Both stay unverified until the Windows CI job runs.

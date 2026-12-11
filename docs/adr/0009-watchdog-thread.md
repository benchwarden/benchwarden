# ADR-0009: Lease watchdog in a dedicated OS thread

- **Status:** Accepted
- **Date:** 2026-10-01
- **Deciders:** project owner (from the v0.1 specification, ARCHITECTURE §21)

## Context

The MCP transport, admin API and plan runner share one asyncio event loop. A blocked loop must never
stop the bench from reaching its safe state when an agent disappears or a run deadline passes. That
can happen through a bug, a slow blocking call or a hung library.

## Decision

Lease expiry and run deadlines are checked by a plain `threading.Thread`. It ticks every 100 ms
against the injected monotonic clock and is independent of the event loop. On expiry it triggers
safe-state through the safety runtime, which dispatches to the device worker threads at priority 0.

## Consequences

- Safe-state starts within 1 s of lease expiry, even with the event loop blocked. SES-3 tests this
  by blocking the loop deliberately.
- The watchdog and the safety runtime must be thread-safe. Shared state is lock-protected, and
  device I/O happens only on the device worker threads.
- Tests use `FakeClock` where possible, and short real durations marked `slow` otherwise.

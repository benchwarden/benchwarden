# ADR-0002: One server process per bench; admin API always on localhost

- **Status:** Accepted
- **Date:** 2026-10-01
- **Deciders:** project owner (from the v0.1 specification, ARCHITECTURE §21)

## Context

A bench needs one authority over its devices, with a single safety state, control lock and audit
chain. Labs are conservative environments: deployment must be simple, with no external services.
Humans need the admin API (approvals, reset) even when the agent spawns the server over stdio.

## Decision

Each bench runs one `benchwarden serve` process. It owns that bench's drivers, the safety runtime,
the audit and the SQLite store. The admin API always starts and binds to `127.0.0.1`:
- In HTTP mode it shares the MCP port.
- In stdio mode it runs on its own port, written to `<data_dir>/run/server.json`.

Several benches on one PC use separate data dirs and ports.

## Consequences

- There is no distributed state and no cross-process locking of devices.
- The CLI can always reach the admin API, including in stdio mode.
- A process crash leaves instruments in their last state. Instrument-native OVP/OCP, safe-on-boot
  and supervisor restarts mitigate this (ARCHITECTURE §3), and it is documented as residual risk.
- Multi-bench control is out of scope for v0.1 (commercial Lab Console later).

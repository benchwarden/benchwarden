# ADR-0012: The latch persists across server restarts

- **Status:** Accepted
- **Date:** 2026-10-01
- **Deciders:** project owner

## Context

The spec didn't say whether `LATCHED` survives a server restart. `boot` is a non-latching trigger, so
as written, any restart would clear the latch silently. In stdio mode the agent spawns the server
process. An agent could therefore clear its own latch just by disconnecting and reconnecting, which
breaks the intent of INV-7 ("every actuation is denied until an admin reset").

## Decision

- Entering `LATCHED` or `SAFE_STATE_FAILED` persists a latch record (state, trigger, time, reason) in
  `state.db`. This happens before the state is reported as entered.
- On every start, safe-on-boot runs first, as before. If an un-reset latch record exists, the bench
  then enters the stored state (`LATCHED` or `SAFE_STATE_FAILED`) instead of `NORMAL`.
- Only an admin reset (`benchwarden reset [--force]`, admin API) clears the record. It is audited.
- If the latch record can't be read at boot (corrupt or unreadable store), the bench comes up
  `LATCHED`. This is fail-closed.

Spec changes are in ARCHITECTURE §3, §8.1 and §8.4, REQUIREMENTS EXE-3 and TEST_PLAN §3
(new test ID `T-INV7-restart`).

## Consequences

- This strengthens INV-7. No invariant is weakened.
- In the stdio E2E flow, the respawned server comes up `LATCHED` after a lease-expiry latch, and a
  human resets it through the admin API (which also runs in stdio mode). This matches DEMO scene 7.
- Deleting `state.db` by hand clears the latch. The local OS user is trusted (ARCHITECTURE §16), and
  the deletion leaves a visible gap in operational state. The audit chain still records the latch.
- Implemented in Phase 5, together with the safety state machine.

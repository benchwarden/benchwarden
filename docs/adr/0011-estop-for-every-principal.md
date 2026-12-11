# ADR-0011: `bench_safe_state` (e-stop) is allowed for every authenticated principal

- **Status:** Accepted
- **Date:** 2026-10-01
- **Deciders:** project owner

## Context

The spec disagreed on who may call the agent-facing e-stop `bench_safe_state`:
- MCP_INTERFACE §2.4 says every authenticated principal, observers included.
- POLICY_SPEC §6.2 listed it only under `operator`.

## Decision

Every authenticated principal may call `bench_safe_state`, including observers. POLICY_SPEC §6.2 now
lists it in the observer row.

## Consequences

- An observer who notices something wrong can always stop the bench. The e-stop only runs the
  declared, de-energizing safe-state sequence, so it can't be used to energize anything.
- The e-stop latches by default (trigger `manual_agent`), and only a human admin can reset it. An
  observer could therefore take the bench out of service until an admin resets it. That is accepted:
  stopping is always safe, and the call is audited with the principal and the reason.
- Role checks for every other actuation op are unchanged.

# ADR-0003: Own sessions and leases keyed by principal, not MCP transport sessions

- **Status:** Accepted
- **Date:** 2026-10-01
- **Deciders:** project owner (from the v0.1 specification, ARCHITECTURE §21)

## Context

Lease-based liveness ("no agent, no power") needs a stable session identity. MCP SDK v2 reports
`ctx.session_id = None` on stdio and on stateless Streamable HTTP, so transport sessions can't be
relied on.

## Decision

BenchWarden keeps its own sessions: one interactive session per authenticated principal. It is
created on the first tool call and renewed by every tool call and by `session_heartbeat`. The lease
TTL comes from `policy.session.lease_ttl`. Stdio EOF counts as immediate lease expiry.

## Consequences

- Lease, lock and audit behaviour is the same on every transport.
- Two clients using the same principal share one session. Distinct agents need distinct principals
  and tokens.
- Runs are not tied to sessions. They have their own deadline, so an agent can disconnect from an
  overnight run.

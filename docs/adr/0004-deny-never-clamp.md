# ADR-0004: Deny, never clamp

- **Status:** Accepted
- **Date:** 2026-10-01
- **Deciders:** project owner (from the v0.1 specification, ARCHITECTURE §21)

## Context

When a request is out of limits, a system can either adjust it to fit (clamp, round, substitute) or
reject it. Silent adjustment makes the agent's model of the bench diverge from reality. Example: the
agent believes 24 V is applied while 14.5 V is. That leads to wrong conclusions and unsafe follow-up
actions.

## Decision

Out-of-limit requests are always rejected (`LIMIT_EXCEEDED`, `STEP_EXCEEDED`, …). The reason
carries the rule id, the limit and the requested value. A driver receives exactly the validated
requested values, or nothing. This is invariant INV-4.

## Consequences

- Agents get explicit, explainable denials and can correct themselves.
- Property tests check that out-of-range requests leave the simulated device unchanged, and that
  in-range requests reach it unmodified.
- Callers that want "nearest allowed value" behaviour must compute it themselves and submit a new,
  checked request.

# ADR-0005: Plans are executed deterministically by the runtime; the LLM authors and triages

- **Status:** Accepted
- **Date:** 2026-10-01
- **Deciders:** project owner (from the v0.1 specification, ARCHITECTURE §21)

## Context

Overnight runs take hours, with step timing in milliseconds to seconds. An LLM looping all night
would be slow, costly, non-deterministic and fragile (disconnects, hallucinations). Running it
inside BenchWarden is a non-goal.

## Decision

Agents write declarative YAML plans and triage the results. The runtime:
1. statically expands each plan (matrix × repeat; no expressions or loops)
2. preflights it against the policy
3. gets plan-level approval where required
4. executes it deterministically
5. classifies the failures
6. writes reports

Every step still goes through the executor at run time (INV-12).

## Consequences

- Runs are reproducible and auditable, and they continue after the agent disconnects.
- The plan language is deliberately limited. More complex logic belongs in actions or in the DUT.
- Triage quality depends on structured, bounded reports and failure signatures, which become part
  of the product.

# ADR-0032: Release track first; the MCP-server phases are paused

- **Status:** Accepted; decision 1 (the release track as the main line) superseded by ADR-0036 on 2026-11-27
- **Date:** 2026-11-23
- **Deciders:** project owner (product decision of 22 Nov 2026, `RELEASE_TRACK_RUN.md` (private run brief); plan
  approved with "go" on 23 Nov 2026)

## Context

BenchWarden so far is a guardrail runtime and MCP server for AI agents on lab benches (P0 to P8),
the board validator (ADR-0027 to ADR-0031) and the free Trace Triage tool (ADR-0020, ADR-0024).
None of it is public or paid. The owner's market work points at a smaller, sharper first product
that a CAN validation or firmware engineer can buy without a lab integration: **the release
trace diff**. Two traces of the same test (one passing, one failing) and the DBCs go in; what
changed, the first point where the runs diverge, the likely cause (labelled as likely, with its
evidence) and a report come out. Free browser tools bring the traffic.

## Decision

1. **The release track is the work until v0.1 of the diff ships** (target 20 Dec 2026). Its
   milestones M0 to M6 are tracked in `docs/STATUS.md`; the specs are `docs/ENGINE_SPEC.md` and
   `docs/RELEASE_DIFF_SPEC.md`.
2. **The MCP-server and bench phases are paused, not removed.** The code, tests, invariants and
   docs stay in the repository and in the quality gate. They come back later as
   "BenchWarden Bench". No bench code is changed by the release track.
3. **One engine.** The new package `benchwarden.engine` follows parse, decode, validate,
   compare, export. It is pure data processing: it never imports `core`, `drivers`, `services`,
   `mcp_server`, `admin`, `cli`, `config`, `demo`, `serve` or `board` (import-linter contract
   `engine-is-pure`). The CLI command `benchwarden diff` is a thin adapter over it.
4. **v0.1 scope:** engine core, three checks (cycle time, error frames, signal range), the
   release diff with an HTML report and the CLI, a free trace converter page and a landing page.
   **Out of scope now:** the AI explanation layer, a DBC linter, PDF reports, ARXML and LDF,
   accounts, a billing backend and MCP changes.
5. **Invariants.** INV-1 to INV-14 are unchanged. Their tests are not weakened, skipped,
   xfail-ed or re-baselined. The MCP tool snapshot does not change.

## Consequences

- `scripts/check.py` keeps running every bench test, so a regression in the paused code is
  still caught.
- The bench release blockers (12-hour soak, timed quickstart, CI matrix) stay open and listed
  in STATUS; the third soak run's Hypothesis `FlakyStrategyDefinition` failure (13 Nov 2026) is
  a harness problem left for the Bench track.
- The public wording rule holds for the new product: never "safety function" or "certified".
  A guess is never shown as a fact: the likely cause is labelled and lists its evidence, and
  unclear inputs give an "undetermined" result.

## Alternatives

- **Keep building the bench runtime first.** Rejected by the owner: it needs a lab integration
  before anyone can pay, and the evidence from conversations points at trace analysis.
- **Ship Trace Triage (single failing trace) as the paid product.** It answers "why did this run
  fail" without a baseline; the diff answers "what changed since it last passed", which is the
  question release and regression work asks. Triage stays free.
- **A separate repository for the engine.** Rejected: the readers and the DBC parser already
  live here (ADR-0020, ADR-0024), and one package keeps one set of test vectors.

# ADR-0006: JSONL hash chain for audit + SQLite for operational state

- **Status:** Accepted
- **Date:** 2026-10-01
- **Deciders:** project owner (from the v0.1 specification, ARCHITECTURE §21)

## Context

BenchWarden needs two kinds of storage:
- a tamper-evident, append-only record of every decision and action, readable without special tools
- queryable operational state: sessions, approvals, runs and tokens

Lab PCs should not need a database server.

## Decision

- **Audit:** daily UTF-8 JSONL files. Each record is hash-chained:
  `sha256(prev_hash + canonical_json(record))`, with a genesis record, a monotonic `seq` and chain
  continuity across files. Actuation records are fsynced before dispatch (write-ahead).
  `benchwarden audit verify` recomputes the chain.
- **Operational state:** SQLite (stdlib `sqlite3`, WAL) in `<data_dir>/state.db`.

## Consequences

- Zero infrastructure. The audit can be grepped, diffed and verified offline.
- A hash chain is tamper-evident, not tamper-proof: someone with write access could rewrite the
  whole chain. External anchoring and signed checkpoints are a later extension (`AuditSink`).
- The two stores are separate, so reports cross-reference them through audit `seq` ranges.

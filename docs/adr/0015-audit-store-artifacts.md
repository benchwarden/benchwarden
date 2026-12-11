# ADR-0015: Audit records, writer failure modes, the state store and artifact roots

- **Status:** Accepted
- **Date:** 2026-10-02
- **Deciders:** project owner (Phase 3 plan approval)

## Context

Phase 3 implements the audit log (ARCHITECTURE §9), the SQLite store and the artifact store
(§14). The spec left these points open:

- **Record shape.** The kinds in §9 have sub-events ("approval (requested/approved/...)",
  "safe_state (triggered/step/...)"), and genesis carries the bench name, version and creation
  time. No field named in §9 holds either.
- **Hash format.** Config hashes use `sha256:<hex>`, but the genesis `prev_hash` is `"0"*64`,
  which is plain hex.
- **Damage the writer meets.** §9 does not say what happens to:
  - a torn last line after a crash
  - a second process writing the same log
  - a wall clock that steps back across midnight
  - a writer that saw an I/O error and is called again
- **Artifact reach.** MCP_INTERFACE §2.6 confined `artifact_read` "to the data dir". The data
  dir holds `secrets/admin.token` and `state.db`, so an agent could have read the admin token.
- **Tail deletion.** Records cut off the end of the newest file leave no trace in a hash chain.

## Decision

The owner accepted the plan's recommendations.

1. **Record fields.**
   - Every record carries all of: `seq, ts, kind, event, principal, session_id, run_id, command,
     decision, result, approval_id, bench_hash, policy_hash, details, prev_hash, hash`. Absent
     fields are `null`.
   - `event` is the sub-kind, e.g. `requested` or `triggered`. `details` holds kind-specific
     data; genesis puts `bench`, `benchwarden_version` and `created_at` there.
   - `ts` is UTC ISO 8601 with microseconds and a `Z` suffix.
2. **Hashes.**
   - `hash` and `prev_hash` are plain 64-character lowercase hex.
   - Genesis is `seq 0`, with `prev_hash` = `"0"*64`.
   - Artifact `sha256` is also plain hex.
   - `request_hash`, `policy_hash` and `bench_hash` keep the `sha256:` prefix of CFG-7.
3. **Durability.**
   - A `decision` or `result` record whose command is not a known read or plan-only op is
     written and fsynced before `append` returns. Unknown ops count as actuation. So does any
     record appended with `sync=True` (genesis, safe-state, torn-tail notices).
   - Other records are buffered and flushed (with fsync) at 100 pending records or 1 s.
   - A flush writes the pending records in order, so a write-ahead record also persists every
     buffered record before it.
4. **Day files.** The file is chosen by the UTC date of `ts`, but never moves back to an older
   file. After a wall-clock step backwards, records keep going to the newest file. `ts` is
   therefore not guaranteed to be monotonic; `seq` is.
5. **Single writer.** An exclusive lock on `audit/writer.lock` (flock / msvcrt) refuses a second
   writer with `AuditUnavailable`. `append` takes an optional `lock_timeout`, so safe-state
   callers are never blocked behind a hung fsync.
6. **Fail closed.**
   - Any I/O error raises `AuditUnavailable`. The writer then stays broken and refuses every
     later record until it is reopened, because the chain in memory may no longer match the disk.
   - A record that is not JSON-serializable (NaN, unknown types) raises `ValueError`. It uses no
     seq.
7. **Torn tail.**
   - On open, bytes after the last newline of the newest file are cut off. A `system` record
     `torn_tail_discarded` with their length and sha256 is appended (fsynced).
   - That record was never acknowledged. Because of write-ahead, no actuation depended on it.
   - A last *complete* record that is unreadable or doesn't match its hash refuses to open: the
     chain head is unknown.
8. **Redaction (AUD-6).**
   - A key is secret if one of its words is `token`, `password`, `passwords`, `passwd`,
     `secret`, `secrets` or `authorization`. Words come from splitting on non-alphanumerics and
     camelCase. So `api_token`, `apiToken`, `X-Auth-Token` and `Authorization` are secret, but
     `tokens_per_s` is not.
   - The value is replaced with `[REDACTED]`.
   - Values registered with `add_secret` (issued tokens, from P6) are scrubbed from every string
     and key.
   - `request_hash` stays the caller's, computed over the real params, so approvals still bind.
9. **`verify`.**
   - Issue kinds are `modified`, `chain_broken`, `missing`, `duplicate`, `reordered`,
     `unreadable`, `bad_genesis` and `no_records`, each with seq, file and line.
   - Chain links are checked by seq (s against s − 1, within a 4096-record window). A seq problem
     is reported instead of the link problems it causes.
   - `--from` anchors on the last good record before the range.
   - Exit 0 means intact; exit 1 means broken or no records.
10. **Tail deletion is a documented limitation.** Records cut from the end of the newest file
    are not detected. External anchoring stays the `AuditSink` extension (ADR-0006).
11. **State store.**
    - SQLite in WAL mode with `synchronous=FULL` and `foreign_keys=ON`. The file is created 0600
      on POSIX.
    - The schema version lives in `PRAGMA user_version`, and each migration runs with its version
      bump in one transaction. A newer schema is refused.
    - One connection is guarded by an RLock.
    - Plans are immutable (a trigger). Approvals change status only by compare-and-set.
    - The P5 latch table (ADR-0012) arrives as migration 2.
12. **Artifact roots.**
    - Artifact paths are data-dir relative and must start with `runs/` or the new `captures/`
      (interactive captures, e.g. `can_read save_artifact`).
    - Each path is confined to its own root's real path. Lexical rules: no NUL, backslash, colon,
      absolute path, or empty/`.`/`..` segment. Then the resolved path must stay inside the root.
    - A symlink inside the root is allowed; one that leads out of it is rejected.
    - Writes are atomic and never replace an existing artifact.
    - Reads are bounded (≤ 32 KiB) and only of regular files.
13. **Ids.** `IdFactory` makes `<prefix>_<8 hex>` ids for `ses`, `apr`, `run`, `act` and `tok`.
    A collision is caught by the store's primary key, and a new id is drawn.

## Consequences

- `artifact_read` can never reach `secrets/`, `state.db`, `audit/` or `run/`, even through a
  symlink. This strengthens INV-11 and INV-14.
- A power cut can no longer make the log fail verification forever. The torn record is cut, and
  the cut is itself on the chain.
- After an I/O error the server must be restarted (once the disk is fixed) before it can actuate
  again. P5 turns `AuditUnavailable` into deny + safe-state + latch (INV-2).
- ARCHITECTURE §5, §9, §13, §14 and §16 and MCP_INTERFACE §2.6 and §4 are updated in the same
  commit.

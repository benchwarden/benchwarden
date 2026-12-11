# ADR-0018: MCP server, transports, authentication, tokens and the admin API

- **Status:** Accepted
- **Date:** 2026-10-03
- **Deciders:** project owner (Phase 6 plan approval: "accept your recommendations")

## Context

Phase 6 puts the bench behind MCP (stdio and Streamable HTTP), adds bearer tokens, the admin
API and its CLI (MCP_INTERFACE; ARCHITECTURE §3, §12, §13; MCP-*, SEC-1/2/4, APR-2/5/6/7,
SES-1/5/7, CFG-8, CLI-1/6, NFR-OBS-1). The installed MCP SDK (`mcp` 2.2.0) and the spec left
these points open:

- How tools stay thin (MCP-6) when each tool's `data` has its own shape.
- The SDK quietly coerces tool arguments (`"5"` or `true` for a number).
- The SDK's own auth hook needs an OAuth issuer (OAuth is v0.2).
- STATUS item 10: who may create tokens, and whether `token create` works offline; stateful or
  stateless Streamable HTTP.
- Token storage: SEC-1 asks for salted hashes, the P3 store helper was unsalted.
- What `policy_check` returns in the envelope, and where `bench_status` shows that a powered
  bench has no lock holder (ADR-0017 D4).
- Where `serve` lives: the INV-5 import contract forbids `mcp_server` from reaching
  `services.admin`, so it can't assemble the admin API.
- A long tool call (a 30 s `action_run`) outlived a short lease: the agent sends nothing while it
  waits for our answer, so its lease expired mid-call.

## Decision

The owner accepted the plan's recommendations (defaults 1–4); the rest are details found while
implementing.

1. **Tokens** are `bwt_<id>_<secret>`: `<id>` is the 8-hex part of the record id `tok_<id>`,
   `<secret>` 256 random bits (base64url), shown once. `state.db` stores `sha256$<salt>$<hex>`
   in the existing `token_hash` column (no migration); verification looks the record up by id and
   compares in constant time. Every issued value is registered with the audit scrubber; records
   carry the token id under `id` (keys containing "token" are redacted, AUD-6).
2. **401 / 403 on `/mcp`.** A missing, malformed, unknown or revoked token, or one whose
   principal is no longer in the policy, gets 401 with `WWW-Authenticate: Bearer`. A valid token
   of an `admin`-role principal gets 403: admin tokens are for the admin API only.
3. **`audit_tail scope=all`** is open to every principal; records are redacted.
4. **Policy reload** is allowed any time (also during a run or safe-state) and audited first
   (`policy_change` with old and new hash). An invalid policy is rejected and the running one
   kept; a changed `bench.yaml` is refused (restart instead). Rate buckets carry over by key.
5. **Token creation** (STATUS item 10): through the admin API by a human admin while a server
   runs; without a server, `benchwarden token create --policy` writes directly to the data
   directory (the local OS user is trusted, ARCHITECTURE §16). Either way it is audited.
6. **Stateless Streamable HTTP with JSON responses.** BenchWarden's sessions are keyed by
   principal (ADR-0003); the SDK reports no session id on stdio or the 2026 protocol anyway.
7. **Our own ASGI bearer middleware** instead of the SDK's token verifier (which requires an
   OAuth issuer). It runs before the MCP app and puts the principal into the request state and a
   context variable (for resources).
8. **Strict tool parameters.** Every number, integer and boolean parameter is strict: a string
   or a bool for a number is refused, never converted (ADR-0004). The SDK still decodes a JSON
   string for a list or object parameter (structure, not a value).
9. **Thin adapters, typed data.** `services/agent.py` (`AgentService`) shapes each tool's `data`
   (MCP_INTERFACE §2) and renews the caller's lease; the tool functions in `mcp_server/tools/`
   only resolve the principal, run one service call in a worker thread
   (`anyio.to_thread.run_sync(..., abandon_on_cancel=True)`; the epoch fence stops an abandoned
   command from acting after a safe-state) and build the envelope. Output schemas are the
   envelope with a per-tool `data` model (documented fields, extra keys allowed).
10. **`policy_check`** returns `ok: true`, `decision: null` (the tool touches no device) and the
    verdict in `data {decision, reasons, would_need_approval}`, plus the `check` record's
    `audit_seq`. **`bench_status`** gains `data.warnings[]` (e.g. `energized_without_holder`).
11. **Output bounding:** if the serialized envelope exceeds `max_tool_output_bytes`, the largest
    list or string in `data` (one level deep) is halved until it fits (lists keep their first
    items, `device_text` keeps its last characters), and `truncated` is set.
12. **`serve` lives in `benchwarden/serve.py`** (process composition: MCP + admin API +
    transports), outside `mcp_server`. uvicorn's signal capture is disabled (it would re-raise
    SIGTERM and kill the process before the shutdown safe-state); BenchWarden stops uvicorn and
    then runs the shutdown sequence. In stdio mode the admin API listens on 127.0.0.1:7341 or
    the next free port (20 tries).
13. **The banner** (with the disclaimer, CLI-6) is written as JSON lines on stderr, so stderr
    stays machine-readable (NFR-OBS-1).
14. **A call in progress keeps its lease.** `SessionManager.begin_call/end_call`: a session with
    a call in progress can't expire; when the call ends the lease runs again from then. Calls are
    bounded by their own timeouts (`wait_s` ≤ 60, device timeouts); stdio EOF still expires the
    lease at once.
15. **Captures:** `can_read save_artifact` writes an ASC trace (python-can `ASCWriter`) to
    `captures/<principal>/<bus>-<utc>.asc`; `can_trace_summary` reads ASC and BLF.
16. **Webhook notifier:** standard library (`urllib`) on a background thread with a bounded
    queue and a 5 s timeout; failures are logged and dropped, never blocking safety.
17. **Admin UI:** a static page; its data calls use the admin token the human pastes into it,
    kept in the tab's session storage only, never in a URL. CSP `frame-ancestors 'none'`.

## Consequences

- MCP-2 and MCP-7 stay partial until Phase 7 adds the 8 run tools, the run resources and the
  plan prompts. `output_artifact` of `action_run` / `action_status` is `null` until actions save
  their full output as an artifact (P7).
- The contract snapshot `tests/contract/snapshots/tools.json` pins names, descriptions,
  annotations and schemas.
- MCP_INTERFACE §1, §2.1, §2.3, §6 and ARCHITECTURE §3, §4, §8.3, §12, §13 and §14 are updated
  in the same commit.

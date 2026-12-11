# ADR-0024: Fixes from the pre-tools audit

- **Status:** Accepted
- **Date:** 2026-10-08
- **Deciders:** project owner ("fix these issues right now", after the audit report); the
  design choices below follow the audit's fix directions

## Context

Before building the public browser tools (reach and SEO), a four-track audit ran: safety and
correctness, security, free-tools readiness of `benchwarden.analysis`, and public readiness.
Each track reproduced its findings with scripts. This ADR records how they were fixed. Owner
decisions about going public (history, prompts, PRD content, name check, contacts) are out of
scope and stay in STATUS.

## Decision

### Safety

1. **Shutdown goes to the safe state first.** `BenchRuntime.shutdown` now:
   1. closes the executor to new commands;
   2. tells the run to stop with the new stop reason `shutdown`;
   3. triggers the `shutdown` safe-state pass;
   4. only then waits (≤ 20 s) for the run thread.

   A `shutdown` stop kills the running action and skips the teardown, like `safe_state`. The
   run ends `aborted` with error code `shutdown`. Previously the run was joined first, so a
   flash in progress kept the PSU on for 42 s, past systemd's `TimeoutStopSec=30`.
2. **A stop ends a running action.** `SubmitContext.cancelled` is polled while `action.run`
   waits. When it is true, `Actions.cancel(action_id)` kills that action. The runner passes its
   stop event, so `run_abort` no longer waits out a long action.
3. **Audit I/O has a deadline.** File writes, fsyncs and day-file switches run on a daemon
   thread; a caller waits at most `io_timeout_s` (5 s). This is real time, because it bounds a
   real disk.
   - On a timeout the writer turns broken, which is the same path as any write error:
     `AuditUnavailable`, then deny, safe-state and latch.
   - A hung fsync can therefore no longer hold the executor gate while a busy session's lease
     never expires.
   - Residual risk: the safe-state steps do not wait for the disk, so the outputs go off at
     once. The latch is persisted afterwards, and that write can't be bounded the same way
     (SQLite plus the marker file). On a hung disk the state stays `SAFING` until the disk
     answers. `SAFING` refuses every actuation, and new triggers wait for the safety mutex
     meanwhile.
4. **Every run has a deadline.** Without one from the call or the plan, `runs.max_duration`
   applies (POLICY_SPEC §8 already said so; the code did not).
5. **The run-end safe-state always runs**, also after a forced deadline pass. A teardown that
   outlived that pass may have actuated again (INV-6).
6. **Pending approvals are capped** at 16 live ones per principal
   (`MAX_PENDING_PER_PRINCIPAL`). Requests that need approval use no rate token, so before this
   an agent could create them without limit, and the webhook calls with them. Past the cap the
   request is an audited `RATE_LIMITED` deny with rule `runtime.approvals.max_pending`.

### Security

7. **Bounded tool input and output.** Every MCP tool argument has a cap:
   - ids 128 characters, paths 1024, durations 64, cursors 2048;
   - `can_read.ids` at most 256 entries;
   - free-form `params` objects at most 32 keys, depth 4 and 16 KiB.

   Request bodies are limited to 1 MiB (413). `envelope.bound()` now also cuts reasons, so the
   result always fits `max_tool_output_bytes`.
8. **Untrusted text on the terminal and in CSV.** CLI output escapes control characters, DEL,
   U+2028/2029 and bidi overrides in data that came from agents, devices or the audit.
   `audit export --format csv` prefixes cells that start with `= + - @`, a tab or a CR with `'`.
   JSON output stays exact.
9. **Option injection.** A `string` action param whose value starts with `-` is refused
   (`INVALID_PARAMS`) unless the param declares `allow_leading_dash: true`. Validation warns
   when an int/float param used as an argv element allows negative values. T-INV11-injection
   still requires every value to reach the child as one argv element, and now also requires the
   default refusal.
10. **Host allow-list on every listener** (DNS rebinding). The allow-list is the same as MCP
    transport security and covers `/admin` too. A bad Host gets 421 `INVALID_HOST`.
11. **Non-finite numbers** are refused at the tool boundary and by the param validator. A NaN
    that still reaches a command is an audited `INVALID_PARAMS` deny, not a crash.
12. **Owner-only files (POSIX):** the data directory, `audit/`, `run/`, `secrets/` and the
    artifact roots are 0700. Audit files and `run/server.json` are 0600.
13. **Admin API responses** carry `Cache-Control: no-store` and `X-Content-Type-Options:
    nosniff`.

### `benchwarden.analysis` for the browser tools

14. **Standard library only.** The package now has its own bounded readers for Vector ASC and
    BLF and its own bounded DBC parser and decoder, replacing python-can's readers and
    cantools. This removes three problems:
    - a 256-byte BLF that hung the reader forever;
    - BLF decompression bombs;
    - an 88-byte DBC that hung cantools.

    It also keeps the LGPL python-can out of any browser bundle. An import-linter contract
    forbids `can` and `cantools` in the package, and a test checks that importing it loads only
    stdlib modules. A differential test checks the DBC decoder against cantools (byte orders,
    signs, 1-64 bits, floats, multiplexing, FD). The server keeps python-can for live buses.
15. **Explicit limits and cancel.** A `Limits` value bounds input bytes, frames, objects,
    decompressed bytes, per-id entries and findings; outputs carry `omitted` counts. A
    `progress` callback can cancel (`AnalysisCancelled`), so a Web Worker can show progress and
    stop. Every parse problem is a `TraceFormatError` or `DbcError`, and non-empty input without
    frames is an error, not "0 frames, no problems". Output never contains NaN or Infinity.
16. **Corrected analysis.**
    - Statistics are keyed by (channel, id, id type), and bus load is per channel.
    - Missing vs late: a gap of ≥ 1.5 cycles is irregular. The missing count rounds the gap
      (merged with a short next gap) to whole cycles; 0 missing means late. The summary's gaps
      use the same rule.
    - `checksum_stuck` needs `ceil(30/bits)` consecutive changed payloads (≤ 2^-30 false alarms).
    - Bus load divides by the span plus one mean interval, and remote frames carry no data bits.
    - Counter and checksum names match whole words.
17. **Versioned output.** Every output carries `schema_version: 1`; the package has
    `__version__`. JSON Schemas are in `schemas/analysis/`, the reference page
    `docs/reference/analysis.md` is generated, and `can_trace_summary` declares `schema_version`,
    `truncated` and `omitted`.
18. **Browser artefact.** `scripts/build_analysis_wheel.py` builds a reproducible
    `benchwarden_analysis-<version>-py3-none-any.whl` with only `benchwarden/__init__.py` and
    `benchwarden/analysis/`, plus LICENSE and NOTICE. `scripts/pyodide_check.mjs` runs the golden
    and hostile corpora under Pyodide 314.0.7 from that local wheel, with no network for the
    wheel; the nightly workflow runs it.

## Consequences

- MCP tool schemas gained `maxLength`, `maxItems` and `maxProperties` (snapshot regenerated,
  MCP_INTERFACE updated). Agents sending oversized ids now get `INVALID_PARAMS`.
- The bench format gained `allow_leading_dash` (schema regenerated). A bench whose string param
  legitimately takes values starting with `-` must opt in.
- Analysis results changed where they were wrong: channel-keyed ids, bus-load values, the summary's
  gaps. Error frames are normalised to id 0 without data, classic DLC 9-15 means 8 bytes,
  `timestamps relative` ASC files follow Vector's meaning (relative to the previous event), and
  overlapping DBC signals are accepted. Measured on a 1M-frame ASC: triage 19 s / 491 MB → 8 s /
  111 MB on CPython, 11 s under Pyodide. Importing the package went from 232 modules to 65.
- The `dbc` extra still installs cantools, though nothing imports it any more; dropping it is a
  packaging decision left for later.
- Known, not fixed here: a long normal job on real hardware (device checks, monitor reads with
  6 s budgets) can still delay a safe-state step (audit finding 7, hardware only). The lease
  watchdog does not expire a session whose call is busy; with bounded audit I/O and device
  timeouts no call path is known to block without limit.

# ADR-0019: Overnight runs, captures, plan approvals and reports

- **Status:** Accepted
- **Date:** 2026-10-05
- **Deciders:** project owner (Phase 7 plan approval: "accept your recommendations and proceed")

## Context

Phase 7 builds plan validation, the runner, captures, plan approvals, reports and the run tools
(ARCHITECTURE §10; POLICY_SPEC §8; RUN-1…RUN-14, RPT-1…RPT-4, APR-4, MCP-2, MCP-7, INV-12,
DRV-13). These points were open or underspecified:

- How captures reach the device without breaking the single choke point (INV-1).
- Where captures of a retried case go; what happens to runs left over after a restart.
- What a step denied at execution time does to the run.
- What "nights/weekends used" in `benchwarden stats` measures.
- Whether `run.start` must meet the control-lock gate, and how a run gets the lock.
- How a plan approval is stored (the `approvals` table requires `request_hash` NULL for
  `kind='plan'`).
- The windows of observation steps; the meaning of `limit_violations_reaching_hardware`; the
  `path` encoding of the artifact resource.

## Decision

The owner accepted recommendations 1–5; the rest are details found while implementing.

1. **Captures go through the executor.** `Executor.start_trace`/`stop_trace` start and stop a
   CAN trace on the bus worker with a NORMAL ticket and write `system` audit records
   `capture_started` / `capture_stopped`; an audit failure fails the capture and the run,
   closed. `Executor.sample(device, channel)` reads V/I for the PSU CSV; samples are not
   audited one by one (the CSV and its sha256 are the record). A capture
   is allowed only if `can.read` on that bus (or `psu.measure` on that channel) is allowed: in
   preflight (`capture/can/<bus>` refs) and again by `capture_allowed` when each case starts.
   Captures are passive: they never send a frame or change an output.
2. **Captures are per attempt:**
   `runs/<id>/artifacts/<case-slug>/attempt-<n>/{<bus>.asc,<bus>.blf,<psu>.<ch>.csv}`. A flaky
   case keeps the trace of its failing attempt next to the passing one.
3. **Restart.** After safe-on-boot, runs in `running` or `queued` become `error`/`daemon_restart`.
   Runs in `pending_approval` keep waiting; when approved they are preflighted again.
4. **Runtime denials (INV-12).** A step denied when it runs is a step error with
   classification `policy_denied`. `recover` and `retry` apply as for any error; then
   `on_infrastructure_error` (the stricter of plan and policy) decides whether the run stops
   (`error`/`case_error`) or continues. No human is asked mid-run (RUN-14).
5. **Stats.** `benchwarden stats [--week]` reports run hours, unattended hours, the run hours
   inside each policy time window (one-minute resolution, the policy's time zone), runs by status,
   runs completed and denials by reason code. It reads the store and the audit log directly and
   works without a server.
6. **`run.start` meets the control lock** (ARCHITECTURE §7: "`run.start` itself still meets all
   of them"). Another holder makes it `LOCKED_BY_OTHER`, both at `run_start` and when a plan
   approval is decided. The starter's own session lock passes to the run (`LOCK transferred`);
   `RunService.start` uses the starter's live session when no session id is given. A queued run
   whose lock is taken before it starts waits for it (polling, interrupted by stop/abort).
7. **Plan approvals** use `kind='plan'`, `request_hash` NULL and store the binding
   `sha256(canonical{plan_hash, unattended, deadline})` in the `plan_hash` column. An identical
   pending request is reused. Expiry after `approvals.plan_ttl` rejects the run
   (`APPROVAL_EXPIRED`), checked by the watchdog. On approval the plan is preflighted against the
   current policy and `run.start` is decided with the approval, which is consumed (`used`).
8. **Tool texts.** `run_start` and `run_abort` are annotated as actuating (ACT) but do not carry
   the "retry with approval_id" sentence: they take no `approval_id`. MCP_INTERFACE §3 says so.
9. **Observation steps.** The window starts at the step start. `can.expect`/`can.expect_absent`
   are one `can.read` over the window (receive only sees frames after the call starts); latency
   is the first match's timestamp minus the step start. `serial.expect` is one `serial.read`
   (≤ 64 KiB) matched with the regex. Preflight checks them as reads.
10. **Interruptions and crashes.** A runner that raises ends the run `error`/`INTERNAL_ERROR`;
    the final safe-state and the lock release still run (fail closed). A safe-state pass from
    any other trigger ends the run `error`/`safe_state`; its teardown is skipped. Abort and
    deadline run the teardown, bounded to 60 s; the watchdog forces the safe-state if the
    runner is still stuck 10 s after that. Abort and the scheduler's start decide under one lock
    with status-conditional updates, so an abort of a queued run is never overwritten by
    `running`.
11. **Reports.** JSON is canonical (sorted keys); Markdown escapes `|` and newlines in table
    cells; HTML is autoescaped. `limit_violations_reaching_hardware` = executed commands of the
    run without an allow decision before them + `monitor_violation` safe-states in the run's
    audit range; it must be 0. `approvals` counts distinct approvals, the plan approval included.
    The files are written before the run's final status is stored, so a client that sees the
    run final can read its report. `benchwarden report <id>` asks a running server to regenerate the files (admin API
    `POST /admin/runs/{id}/report`), else writes them directly to the data dir.
12. **Resource paths.** `benchwarden://runs/{run_id}/artifacts/{path}` takes `path` URL-encoded
    (`/` as `%2F`), relative to the run's `artifacts/`, capped at 1 MiB.
13. **DBC decoding** (DRV-13) is optional: with the `dbc` extra and `dbc:` on the CAN device,
    `can_read` frames the DBC knows get `decoded {message, signals}`; failures leave the raw
    frame.

## Consequences

- Every capture start/stop is in the audit and in the report's evidence; the CSV is not
  per-sample audited, which keeps the audit small on long runs.
- A run cannot be queued behind another session's lock; the agent must release (or let the
  run take over its own lock). This is stricter than a free queue and matches §7.
- Approving a plan hours later can still fail if the policy tightened or someone holds the lock;
  the run is then `rejected` with that reason.

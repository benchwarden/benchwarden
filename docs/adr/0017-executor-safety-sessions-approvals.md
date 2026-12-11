# ADR-0017: Executor, safety runtime, sessions and approvals

- **Status:** Accepted
- **Date:** 2026-10-02
- **Deciders:** project owner (Phase 5 plan approval)

## Context

Phase 5 implements the command pipeline (ARCHITECTURE §6) and the safety runtime (§8):
`core/executor.py`, `core/safety.py`, `core/sessions.py`, `core/approvals.py`, `core/monitor.py`,
`services/bench.py` (BenchRuntime) and `services/admin.py`. The spec left these points open:

- How safe-state stops normal jobs that are already queued or about to be enqueued, without a
  lock shared by the executor and the safety runtime (a lock the executor could hold while a
  driver call hangs).
- How two concurrent commands see each other's effect on interlocks before either has completed.
- Whether the admin runtime mode (`observe` / `assisted` / `autonomous`) survives a restart.
- What to do when an agent repeats a command that already has a pending approval.
- What to report when the result record can't be written *after* the device has acted.
- When native protection is re-verified, and how the monitor runs.
- How INV-2 ("audited before actuation") applies to protection programming, which is itself an
  actuation of the instrument.

## Decision

The owner accepted the six plan recommendations; items 7–11 are details found while implementing.

1. **Epoch fence on tickets.**
   - Every `Ticket` carries the issuer epoch it was minted in. `SafetyGate.begin()` moves the
     bench to `SAFING` and bumps the epoch (`issuer.fence()`) in one atomic step.
   - A worker dequeuing a NORMAL job whose ticket epoch is older than the current epoch cancels
     it (`CANCELLED`, "superseded by safe-state") without touching the device.
   - The executor reads `(state, epoch)` as one snapshot, so a command that passed the gates
     before safe-state started can never actuate after it.
   - A fenced cancellation leaves the command's keys unknown (addendum A1; the first version kept
     the reserved value as known, finding 7).
2. **The admin mode is persisted** in the `runtime` table of `state.db` (migration 2) and
   restored at start. A mode change is audited (`MODE_CHANGE`, fsynced) before it applies.
3. **An identical pending approval is reused.** `ApprovalService.request` returns the existing
   pending approval for the same request hash and requester instead of creating a new one, so
   retries don't flood the admin queue.
4. **A failed result record reports the truth, then latches.** If the device acted but the
   result record can't be written, the caller gets the real outcome (the device *did* change) and
   safe-state is triggered with `audit_unavailable` (always latches).
5. **Re-verification is lazy plus periodic.** A device is verified before its first actuation,
   again before the next actuation after a driver error or a worker `needs_reverify`, and every
   `reverify_interval` while energized. The interval check runs before the next actuation and
   from the monitor (`Executor.reverify_due()`), so an idle energized bench is still checked.
6. **The monitor is a plain thread** (like the watchdog) at `monitor.interval`. Its reads are
   not audited one by one; violations and their safe-state are.
7. **Reserved state** *(superseded by addendum A1: pending keys are unknown)*. On allow, the
   executor applied the command's projected state before dispatch, under the gate lock.
8. **Device checks are audited first.** Before identity pinning and protection programming the
   executor writes an fsynced `system` record `device_check_started`, then `device_verified` or
   `device_disabled`. This is the authorizing record for the protection writes (INV-2).
9. **Actuation without a session or run is denied** (`NOT_ALLOWED`): the control lock needs a
   holder. `run.start` and `wait` are refused by `Executor.submit` until Phase 7 adds the runner.
10. **Lock records.** `LOCK` audit records are written for `acquired` (first actuation),
    `released` (session release, lease expiry) and `force_released` (admin).
11. **Admin reset re-enables check-disabled devices.** They are verified again before their next
    actuation. Devices whose driver could not be built stay disabled until a restart.

## Consequences

- Safe-state never waits on the executor: it fences, then submits priority-0 jobs. The executor
  never holds a lock across a driver call.
- The chaos machine (`tests/property/test_chaos.py`, TEST_PLAN §4) checks INV-1/2/7/8/9/10/13 on
  random rule sequences at service level, some of them sent concurrently (addendum A9).
- ARCHITECTURE §6, §8.1, §8.3, §8.6 and §8.7 are updated in the same commit.

## Addendum (2026-10-03): fixes after the Phase 5 safety review

A fresh-context review of the Phase 5 diff against INV-1…INV-14 and ARCHITECTURE §6–§8 found
1 critical, 5 high and several medium problems, each reproduced on the simulator. The owner
accepted these resolutions (decisions D1–D4) and the fixes A1–A10.

- **D1 / A1 – Pending keys are unknown (INV-10; replaces decision 7).** Reserving the projected
  state as *known* let a later command build on a command that had not run (K4 closed while a
  queued `psu.output off` was still pending; K2 closed on top of a K1 close that then failed).
  Now the keys an allowed command changes are marked `unknown` and counted as pending until it
  completes. Other commands are evaluated as if they were unknown: interlocks and `max_step`
  deny `UNKNOWN_STATE`, de-energizing commands stay allowed. On success the projected and
  read-back values become known (keys still pending elsewhere stay unknown); if a safe-state
  pass began after dispatch, the pass owns the state. A failed or fenced command leaves its
  keys unknown. The alternative, one actuation in flight per bench, was rejected: a long
  `action.run` would block every other command.
- **D2 / A2 – A disabled device can still be switched off (INV-9, INV-6).** The engine's
  disabled-device gate lets a valid de-energizing command through (POLICY_SPEC §7). A check
  that disables a device while the bench may be energized triggers safe-state (`driver_fault`,
  latching). The monitor keeps watching disabled devices.
- **D3 / A3 – A second copy of the latch (INV-7).** The latch is also written to a fsynced
  marker file `<data_dir>/latch.json`. Boot enters the most severe of store, file and pass
  result; an unreadable copy latches. If neither copy can be written, the bench enters
  `SAFE_STATE_FAILED` with a critical log. Reset clears both and restores both if its audit
  fails.
- **D4 – Releasing a powered bench stays allowed.** `session_release(safe_state=false)` or an
  admin force-release on an energized bench is a deliberate human or agent choice. The result
  and `bench_status` carry the warning `energized_without_holder`, and the monitor keeps
  watching.
- **A4 – Device checks inside the pipeline (INV-9).** The prediction before the gate lock is
  gone. Under the lock, an allowed actuation that is not de-energizing whose checks are due
  makes the executor leave the lock, run the checks and decide again (at most three rounds,
  then `DEVICE_DISABLED`). A check cancelled by safe-state leaves the device unverified, not
  disabled (`device_check_cancelled`). Re-verification from the monitor runs only in `NORMAL`.
- **A5 – Only a live session takes the lock (INV-13, INV-6).** The executor takes the control
  lock through `SessionManager.acquire_lock`, atomic with session release and lease expiry. A
  session that has ended gets `NOT_ALLOWED`.
- **A6 – Nothing waits on the audit in safety paths (INV-8, SES-3).** Safe-state records go to a
  queue written by their own thread; `SafeStateHandle.wait` also waits for them within its
  timeout. The session table's mutex is never held across audit or store I/O, and the watchdog
  triggers safe-state before it writes the expiry records.
- **A7 – `action.run` never blocks the actions worker (INV-8, NFR-PERF-3).** The job only starts
  the action; the executor waits in 100 ms polls, so `action.cancel_all` runs within one poll.
- **A8 – Fail closed on approval bookkeeping (INV-2, AUD-5).** An audit failure while marking an
  approval used gives the lock back and triggers safe-state + latch; store failures around
  approvals deny `APPROVAL_INVALID`. A failing background audit flush triggers safe-state +
  latch. Unexpected driver errors count toward the fault threshold, monitor read failures too.
  The mode is saved before it applies; an admin force-release is audited before it happens.
- **A9 – A stronger chaos machine.** Jobs are authorized at enqueue by request hash; physical
  calls are tied to the job that made them; transitions are checked as they happen (a
  forbidden combination may be transient); OVP must be programmed whenever the output is on;
  some commands are sent concurrently with monitor reads. Run against the pre-fix code, it
  finds a protection write while `SAFE_STATE_FAILED`.
- **A10 – `mcp_server` may not import `services.admin`** (new import-linter contract, INV-5).

ARCHITECTURE §3, §4, §6, §7, §8.1–§8.4, §8.6, §8.7 and §14 and POLICY_SPEC §7 are updated in
the same commit.

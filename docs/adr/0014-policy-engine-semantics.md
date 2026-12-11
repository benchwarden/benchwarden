# ADR-0014: Policy engine semantics

- **Status:** Accepted
- **Date:** 2026-10-02
- **Deciders:** project owner (Phase 2 plan approval)

## Context

Phase 2 implements the pure policy engine (ARCHITECTURE §7, POLICY_SPEC §5–§7). The spec left
some points open or stated them in two ways:

- whether an admin principal may use device operations
- what `runs.windows` gates: POLICY_SPEC §6 says "where runs may start", ARCHITECTURE §7 step 10
  says "unattended runs", and the §7.3 autonomous row could be read as "outside the window, plan
  approval instead of deny"
- which `rule_id` a reason gets when no policy rule caused it (latch, lock, unknown device, op
  schema). POL-14 asks for a `rule_id` on every reason.
- how `energized()` learns that an action with `energizes: true` is running: POLICY_SPEC §5 only
  had `actions.running`
- many smaller details: gates for reads, payload-rule overrides, window boundaries in DST gaps,
  what preflight skips

## Decision

The owner settled the first four questions; the rest are the engine's documented behaviour.

1. **Roles.**
   - Observers and admins may run read ops.
   - Only operators may actuate or start runs. Admins act through the admin API (separation of
     duties).
   - An undeclared principal is denied (`ROLE_FORBIDS`, `principals.<name>`).
   - The role always comes from the current policy, so a demotion takes effect at the next
     command.
2. **`runs.windows`** gates the start of **unattended** runs only (`OUTSIDE_TIME_WINDOW`,
   `runs.windows`).
   - It is not re-checked per step. `cap_deadline_to_window_end` exists because a run may outlive
     its window.
   - Attended runs ignore `runs.windows`.
   - Per-op `windows` apply to every command, interactive or run.
3. **`rule_id` prefixes** for reasons without a policy rule:
   - `runtime.latched`, `runtime.safe_state_failed`, `runtime.safing`, `runtime.booting`
   - `runtime.device_disabled.<dev>`, `runtime.control_lock`, `runtime.approval`,
     `runtime.state`
   - `bench.devices.<dev>[.channels.<ch>|.relays.<r>]` and
     `bench.actions.<name>[.params.<p>]` for entities on the bench
   - `catalogue.<op>[.<param>]` for the op catalogue and parameter schemas

   Policy reasons keep ADR-0010 paths. A list index is a path segment
   (`devices.can0.can.send.payload_rules.0`).
4. **New derived state key `actions.energizing`** (int): running actions whose declared action
   has `energizes: true`. `energized()` uses it instead of `actions.running`.
5. **Gates and lock.**
   - `LATCHED`, `SAFE_STATE_FAILED` (code `LATCHED`), `SAFING` and `BOOTING` (code
     `SAFING_IN_PROGRESS`) block actuation only. Reads pass (INV-7).
   - A disabled device also blocks reads unless the bench sets `allow_reads_when_disabled`.
   - A free control lock passes (the executor acquires it). A lock held by anyone other than
     the requester gives `LOCKED_BY_OTHER`. Reads ignore the lock.
   - Unknown ops count as actuation for every gate.
6. **Rule lookup and params.**
   - Device not on the bench, or a simulated world device → `UNKNOWN_DEVICE`.
   - Op not in the catalogue, wrong device type, or an action not declared on the bench →
     `UNKNOWN_OPERATION`.
   - No policy entry, no rule, `allow: false`, or a safe-state-only or plan-only op →
     `NOT_ALLOWED`.
   - Channel, relay and action checks run right after parameter validation, because they need
     the parsed params.
   - CAN frame sanity is `INVALID_PARAMS`: a standard id above 0x7FF, `brs` without `fd`, more
     than 8 classic bytes, an invalid FD length. So is `serial.write` data above 4 KiB of UTF-8
     (SEC-4).
   - A rule whose type does not match its op fails closed.
7. **Limits and max_step.**
   - Inclusive bounds; every violated bound is reported.
   - `max_step` applies to increases and decreases. It is checked against the output state
     *before* the command, with float slack of 1e-9 × max(1, step) for the comparison only.
   - Unknown output or setpoint → `UNKNOWN_STATE`; so is an unknown `periodic_tasks` count for
     `max_tasks`.
   - `can.read` and `serial.read` durations are bounded by `limits.max_read_duration`.
8. **Payload rules.**
   - Checked only after ids, flags and DLC pass; first match by id and data prefix.
   - `allow: false` → `NOT_ALLOWED`.
   - A matching rule's `approval` replaces the base rule's approval, in either direction.
   - `allow: true` cannot widen the base rule or its `ids`.
9. **Interlocks.**
   - Every interlock is evaluated on the projected state, for energizing and neutral actuation.
     Reads, `run.start` and de-energizing commands skip the step.
   - Every violated interlock is reported.
   - `unknown_keys` lists only keys whose state is unknown. A type mismatch is also
     `UNKNOWN_STATE`, with a "wrong type" message.
   - If the command cannot be projected onto the state, the result is `UNKNOWN_STATE`
     (`runtime.state`).
   - A neutral command (e.g. `can.send`) is denied while an interlock involving it is unknown.
     That is the conservative, literal reading of §6.3.
10. **Approvals.**
    - Sources: the rule, a relay/action sub-rule and a matching payload rule.
    - A supplied approval that is invalid gives `APPROVAL_INVALID`, even when no approval was
      needed.
    - Inside a run, `plan_approved` covers its steps.
    - `run.start` needs approval in assisted mode (`mode`), with `runs.approval: always`, or when
      preflight reports steps that need approval (their rule ids).
11. **Rate limits.**
    - Buckets start full and refill continuously. Float slack of 1e-9 applies to "one token
      left".
    - The engine returns the new bucket only for an `allow` in execute mode.
12. **Time windows.**
    - Half-open `[from, to)`.
    - A boundary in a DST gap moves to the first time that exists after the gap. An ambiguous
      boundary uses its first occurrence (`fold=0`).
    - `24:00` is the next day at 00:00. Windows without a time zone are never active (fail
      closed).
13. **Eval modes.**
    - `check` takes no rate-limit token.
    - `preflight` also skips the runtime gates, the control lock and rate limits, and evaluates
      windows at `context.at` (the planned start). `run.start` itself still meets all of them.
    - `evaluated_at` is always the clock's time.
14. **Action file params are checked by spelling only in the engine:** relative, no `..`, inside
    `allowed_dirs`, allowed extension. `must_exist`, symlinks and realpath confinement need the
    filesystem: plan load time and the P4 action runner check them (SEC-3, T-INV11-traversal).
15. **State and `energized()`.**
    - Runtime counters (`<can>.periodic_tasks`, `actions.*`) start at a known 0; device keys
      start unknown.
    - `project(action.run)` gives the state *while* the action runs.
    - `energized()` counts unknown as energized; `bench.energized` is three-valued for
      interlocks.
16. **Engine shape.**
    - Signature: `evaluate(command, state, policy, principal, context, clock, rate_state)`.
    - `policy` is a `CompiledPolicy`: the policy plus the bench facts it needs, with lookups
      pre-built.
    - It returns an `Evaluation`: the §7.2 `Decision`, the bucket update, `would_need_approval`
      and the energizing class.
    - New modules: `core/policy/context.py`, `compiled.py` and `rules.py`.
17. **`benchwarden policy check`** evaluates offline in check mode against the safe-state
    projection.
    - Exit 0 = allow; exit 3 = deny or approval required (the output says which).
    - Flags: `--bench`, `--policy`, `--op`, `--device`, `--channel`, `--params`, `--principal`
      (default `stdio-agent`), `--mode`, `--unattended-run`, `--at`, `--json`.

## Consequences

- Every denial names a locator, even when no policy rule caused it, so NFR-USE-2 holds for
  runtime and catalogue reasons too.
- A forbid interlock that becomes true by moving *toward* safe can still be reached through
  exempt de-energizing commands. Example: "K1 open while the output is on", where opening K1 is
  de-energizing. This follows from "safe-state is never blocked". POL-6 is therefore stated, and
  property-tested, for interlocks whose conditions describe the energized direction. A separate
  per-step property covers arbitrary interlocks. Such interlocks get no load-time warning
  (owner decision).
- An unknown value in any interlock blocks neutral commands too, until a read-back or a
  de-energizing command makes the state known again. That is conservative but can surprise. The
  denial names the unknown keys.
- POLICY_SPEC §5–§7, ARCHITECTURE §4, §7, §13 and §15 and MCP_INTERFACE §1.1 are updated in the
  same commit.

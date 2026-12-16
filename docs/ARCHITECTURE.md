# BenchWarden: Architecture

This document specifies **how** BenchWarden is built. The PRD says *what* and *why*; `REQUIREMENTS.md` lists the testable requirements. Where this document and `REQUIREMENTS.md` disagree, raise it. Do not guess.

---

## 1. Architectural goals

1. **One enforcement path.** Every physical-state change goes through one choke point (`Executor.submit`). This holds no matter who asks: MCP agent, plan runner, CLI or a future SDK.
2. **The model is untrusted.** The MCP layer is an adapter, not a decision maker. Policy, approvals, latch and safe-state live below it.
3. **Fail closed, safe-state first.** Unknown state, audit failure or device verification failure means no actuation. Safe-state is never blocked by anything except physics.
4. **Deterministic core, pure policy.** The policy engine is a pure function, so it can be exhaustively tested with property-based tests.
5. **Simulator parity.** The simulated bench uses the same interfaces as real drivers. Everything except the hardware I/O is tested in CI.
6. **Small, boring dependencies.** Lab PCs are conservative environments.

## 2. System context

```mermaid
flowchart LR
  subgraph Agents["AI agents (untrusted)"]
    CC[Claude Code]
    OT[Other MCP clients]
  end
  subgraph Humans
    ENG[Engineer / admin]
  end
  subgraph BW["BenchWarden server (one process per bench)"]
    MCP[MCP adapter<br/>stdio or Streamable HTTP /mcp]
    ADM[Admin API /admin<br/>+ minimal web UI]
    SVC[Service layer]
    EXE[Executor<br/>single choke point]
    POL[Policy engine<br/>pure]
    SAF[Safety runtime<br/>lease, lock, safe-state, latch]
    RUN[Plan runner]
    AUD[Audit writer<br/>hash chain]
    DW[Device workers]
  end
  subgraph Bench["Lab bench"]
    PSU[SCPI PSU]
    REL[Relay board]
    CAN[CAN interface]
    SER[Serial console]
    DUT[(DUT / ECU)]
  end
  CC -- MCP --> MCP
  OT -- MCP --> MCP
  ENG -- CLI / browser --> ADM
  MCP --> SVC
  ADM --> SVC
  SVC --> EXE
  RUN --> EXE
  EXE --> POL
  EXE --> AUD
  EXE --> DW
  SAF --> DW
  SAF --> AUD
  DW --> PSU & REL & CAN & SER
  PSU & REL & CAN & SER --- DUT
```

**Trust boundary:** everything arriving through the MCP adapter is untrusted input. Approval, reset, mode change and policy reload exist **only** on the admin API, and the admin API requires an admin-role human principal.

## 3. Process and thread model

A bench runs **one BenchWarden server process**: `benchwarden serve`.

| Thread / task | Responsibility |
|---|---|
| Main asyncio event loop (anyio, as used by the MCP SDK) | MCP transport, admin API (Starlette/uvicorn), service layer, plan runner |
| **Lease watchdog thread** (plain `threading.Thread`) | Every 100 ms, checks session leases and run deadlines against a monotonic clock. Triggers safe-state. **Independent of the event loop**, so a blocked loop cannot stop it. |
| **Device worker threads** (one per device) | Own the device connection; execute driver calls serially from a priority queue (priority 0 = safe-state, 1 = normal). Every call has a timeout. |
| Audit writer (lock-protected; called from any thread) | Appends hash-chained records; fsyncs actuation records. A flusher thread writes buffered records; if it fails, safe-state + latch (AUD-5) |
| Measurement monitor (plain `threading.Thread`, SHOULD; ADR-0017) | When energized, reads PSU measurements periodically and triggers safe-state on out-of-policy readings or an OVP trip |

**Transports:**
- `benchwarden serve --transport http` (recommended for labs): MCP at `http://127.0.0.1:7341/mcp`, admin API at `/admin` on the same port.
- `benchwarden serve --transport stdio` (quick start; the agent spawns the server): MCP over stdin/stdout. The admin API still starts on `127.0.0.1:7341`, or the next free port if that one is busy (up to 20 tries). The endpoint is written to `<data_dir>/run/server.json`, which the CLI uses to find the server; it is removed on exit.
- Logs are JSON lines on stderr, the startup banner (with the disclaimer) too; on stdio, stdout carries only MCP JSON-RPC. SIGINT, SIGTERM and Ctrl+Break stop the transports and then run the shutdown sequence (§8.8); uvicorn's own signal capture is disabled because it would re-raise the signal before the safe-state (ADR-0018).
- Stdio EOF (the agent process exits) means **immediate lease expiry**, then safe-state, then process exit. A latch set by that safe-state is persisted and survives the next spawn of the server (ADR-0012).

**Crash behaviour:** if the server process dies, instruments keep their last state. This residual risk has three mitigations:
1. Instrument-native OVP/OCP programmed to policy limits (§8.6).
2. **Safe-on-boot:** every start runs the safe-state sequence before accepting commands.
3. Supervisor restart (systemd `Restart=always` + `WatchdogSec` via sd_notify, SHOULD; Windows service wrapper documented).

These mitigations are documented honestly as residual risk.

## 4. Package layout and dependency rules

```
src/benchwarden/
  __init__.py            # version
  clock.py               # Clock protocol: now_utc(), monotonic(); SystemClock, FakeClock
  ids.py                 # id generation (ses_, apr_, run_ ...)
  errors.py              # error taxonomy (codes in §15)
  private_fs.py          # owner-only data dir (0700) and files (0600) on POSIX
  disclaimer.py          # the exact product disclaimer (banner, console, every report)
  analysis/              # pure CAN-trace/DBC analysis (ADR-0020), stdlib only: model.py, limits.py,
                         #   load.py (CSV, dispatch), asc.py, blf.py (own bounded readers), dbc.py
                         #   (own bounded parser), collect.py, timing.py, summary.py, triage.py, failure.py
                         #   + events/sigchecks/signals/report/testlog (failure triage), ask.py
                         #   (Ask your trace query tools), sample.py (built-in sample)
  config/                # pydantic models + loaders: bench.py, policy.py, plan.py, profile.py,
                         #   loader.py (YAML → models, errors with path/line), crossval.py, schema.py,
                         #   types.py (Duration, CanId, ...), ops.py (operation catalogue + param models),
                         #   issues.py (validation errors/warnings), canonical.py (canonical JSON, hashes)
  core/
    commands.py          # Command, Operation registry, canonical hashing
    state.py             # BenchState (commanded/measured/unknown), energized(), projection
    policy/              # engine.py (pure), decision.py, limits.py, ratelimit.py,
                         #   interlocks.py, windows.py, modes.py, rules.py (lookup, params, CAN,
                         #   actions), context.py (EvalContext), compiled.py (CompiledPolicy)
    audit.py             # AuditWriter, AuditRecord, verify(), export(), tail(), redaction
    approvals.py         # ApprovalService
    sessions.py          # SessionManager, leases, ControlLock
    safety.py            # SafeStateController, LatchState machine, safe-on-boot
    executor.py          # Executor (the choke point)
    monitor.py           # MeasurementMonitor (SHOULD)
    artifacts.py         # ArtifactStore (paths, sha256, bounded reads)
    store.py             # SQLite persistence (sessions, approvals, plans, runs, tokens, events)
    runs/                # model.py, expand.py, preflight.py, runner.py, classify.py, compare.py
    reports/             # render.py + templates/ (md, html, report.css), badges.py (status → state), stats.py
  drivers/
    base.py              # Protocols: PowerSupply, RelayBoard, CanBus, SerialPort, Multimeter, ActionRunner
    worker.py            # DeviceWorker (thread + priority queue + timeouts), Ticket, TicketIssuer
    checks.py            # identity pinning, native-protection programming/verification (ADR-0016)
    registry.py          # driver name → class ("sim.psu", "scpi.psu", "can", ...)
    sim/                 # world.py (SimWorld), psu.py, relay.py, can.py, ecu.py, serial.py, flasher.py,
                         #   dmm.py (meter), sensor_node.py (the SN-B example board, ADR-0025)
    scpi_psu.py          # PyVISA
    can_bus.py           # python-can
    serial_port.py       # pyserial (SHOULD)
    modbus_relay.py      # pymodbus (SHOULD)
    actions.py           # declared custom actions (subprocess, no shell)
  profiles/              # packaged device profile YAMLs
  templates/             # packaged `benchwarden init` templates (copies of examples/: sim, scpi-can)
  design/                # packaged design system (copies of docs/design/: tokens, components, mark) + fonts/ (OFL)
  services/              # service layer used by MCP + admin API: bench.py (BenchRuntime), agent.py
                         #   (the MCP tools' operations), admin.py, tokens.py, notify.py (webhook),
                         #   traces.py (CAN captures/summaries, DBC decoding), runs.py (RunService,
                         #   scheduler, plan approvals, reports, offline CLI access), sdnotify.py
                         #   (systemd READY/WATCHDOG/STOPPING, ADR-0021)
  serve.py               # `benchwarden serve`: MCP + admin API + transports, logging, LAN guard
  http_guards.py         # Host allow-list (421) and request body cap (413) on every HTTP listener
  demo/                  # `benchwarden demo` (DEMO.md §3): the scripted scenario via the MCP client
  __main__.py            # `python -m benchwarden`
  mcp_server/            # server.py (MCPServer app), envelope.py, tools/*.py (bounds.py: argument
                         #   caps), resources.py, prompts.py, auth.py (bearer middleware)
  admin/                 # api.py (Starlette routes), ui/ (console HTML/CSS/JS), assets.py (static allow-list), client.py (used by CLI)
  cli/                   # Typer app: main.py + commands/*
  demo/                  # scripted demo scenario (uses the MCP client)
```

**Dependency rules (enforced with `import-linter` contracts in CI):**
- `core.policy` imports nothing from `drivers`, `mcp_server`, `admin`, `services`, `cli`, and performs no I/O.
- `drivers` is imported **only** by `core.executor`, `core.safety`, `core.monitor`, `drivers.*`, and composition code (`services.bench` wiring). It is never imported by `mcp_server`, `admin` or `cli`.
- `mcp_server` and `admin` depend on `services` only (plus `config` models for typing).
- `mcp_server` never imports `services.admin`: approvals, reset, mode changes and policy reload are not reachable from MCP (INV-5, ADR-0017).
- `core` never imports `mcp_server`, `admin` or `cli`.
- `analysis` imports no other BenchWarden package (only the version) and nothing but the stdlib (no clock, I/O or logging; no python-can or cantools, enforced by import-linter); everything else may call into it, it calls nothing back. It runs in the browser too (Pyodide; ADR-0020), on untrusted input, so every input and output is bounded (`Limits`; docs/reference/analysis.md).

## 5. Core data model

| Entity | Key fields | Notes |
|---|---|---|
| `Principal` | name, kind (`agent`/`human`), role (`observer`/`operator`/`admin`) | From token (HTTP) or stdio config |
| `Command` | op (e.g. `psu.set`), device, channel?, params (typed), origin (`interactive`/`run`/`safe_state`/`admin`), principal, session_id?, run_id?, approval_id? | `request_hash` = sha256 of canonical JSON of (op, device, channel, params). Origin, principal and timestamps are excluded, so identical requests share a hash. |
| `Decision` | outcome (`allow`/`deny`/`approval_required`), reasons[] (code, message, rule_id, details), policy_hash, evaluated_at | Pure-engine output, wrapped in an `Evaluation` with the rate-bucket update, `would_need_approval` and the energizing class (ADR-0014) |
| `BenchState` | per key: commanded value, measured value, `unknown` flag, updated_at | Keys like `psu1.ch1.output`, `relays.K1` (see POLICY_SPEC §5) |
| `Session` | id, principal, kind (`stdio`/`http`), lease_expires_mono, created, last_seen | One interactive session per principal |
| `ControlLock` | holder (`session:<id>` / `run:<id>` / none), acquired_at | Exclusive actuation right |
| `Approval` | id, kind (`command`/`plan`), request_hash or plan_hash, summary, requested_by, status, decided_by, expires_at, used_at | Single-use, expiring |
| `Plan` | name, hash, source YAML, expanded steps | Immutable once stored |
| `Run` | id, plan_hash, status, unattended, deadline, started_by, approval_id, timestamps, counters | Persisted in SQLite |
| `CaseResult` / `StepResult` | ids, status, classification, measurements, artifacts, error codes, signature | |
| `AuditRecord` | seq, ts, kind, event, principal, session/run, command, decision, result, approval_id, hashes, details, prev_hash, hash | See §9 (ADR-0015) |
| `Artifact` | run_id?, relative path, size, sha256 (hex), media type, created_at | Only under `runs/` or `captures/` of the data directory (ADR-0015) |

## 6. The command pipeline (single choke point)

All physical-state changes, and all reads that touch a device, go through `Executor.submit(command, ctx) -> ExecutionResult`.

```mermaid
sequenceDiagram
  participant A as Agent (MCP)
  participant M as MCP adapter
  participant S as Service layer
  participant E as Executor
  participant P as Policy engine (pure)
  participant L as Audit writer
  participant W as Device worker
  participant D as Driver/instrument
  A->>M: tools/call psu_set {device: psu1, voltage: 12}
  M->>S: bench.psu_set(principal, args)
  S->>E: submit(Command)
  E->>E: 1 validate & normalize params (schema, units)
  E->>E: 2 pre-checks: latch? safing? device disabled? control lock?
  E->>P: 3 evaluate(command, state_snapshot, policy, clock, rate_state)
  P-->>E: Decision(allow | deny | approval_required)
  alt deny or approval_required
    E->>L: append(decision record)  (buffered)
    E-->>S: result (isError, reasons / approval_id)
  else allow
    E->>L: 4 append(decision record) + fsync  (write-ahead)
    Note over E,L: audit write fails → deny AUDIT_UNAVAILABLE + safe-state + latch
    E->>W: 5 enqueue(job, priority=1, timeout)
    W->>D: driver call
    D-->>W: ack / data / error
    W-->>E: outcome
    E->>E: 6 update BenchState (on error: mark keys unknown)
    E->>L: 7 append(result record) + fsync
    E-->>S: ExecutionResult(ok, data, audit_seq)
  end
  S-->>M: structured result
  M-->>A: tool result (isError=false/true)
```

Rules:
- **Read operations** (`psu.measure`, `dmm.measure`, `can.read`, `serial.read`) go through the same pipeline. Policy can restrict them, and in observe mode they are allowed. Their audit records are not fsynced individually (flushed ≤ 1 s or every 100 records).
- **Rate-limit state** (token buckets) is held by the executor and passed into the pure engine as an immutable snapshot. The engine returns the bucket update, and the executor commits it only if the decision is applied.
- **Projected state:** the engine evaluates interlocks against `state.apply(command)`, the state *as it would be* after the command.
- **Driver errors** set the affected state keys to `unknown`. An unrecoverable fault (driver `DEVICE_FAULT`, or N consecutive timeouts or unexpected driver errors, default 3, counting monitor reads too) triggers safe-state and latch.
- The executor is the **only** caller of device workers, apart from the safety runtime (safe-state, priority 0) and the measurement monitor (reads).
- **Epoch fence (ADR-0017):** every worker ticket carries the issuer epoch. Starting safe-state moves the bench to `SAFING` and bumps the epoch in one step; a worker cancels any NORMAL job with an older epoch at dequeue, without touching the device. The executor reads `(safety state, epoch)` as one snapshot, so a command that passed the gates before safe-state started can never actuate after it.
- **Pending keys (ADR-0017):** on allow, the state keys the command changes are marked `unknown` and *pending* before dispatch, under the lock that serializes evaluation. Every other command is evaluated as if they were unknown until the job completes, so an interlock or `max_step` never builds on a command that has not run (INV-10); de-energizing commands stay allowed. On success the projected and read-back values become known, except keys a *later* dispatched command has changed since (results commit in device order, not in the order the submitting threads return, ADR-0028), and except when a safe-state pass began after dispatch (the pass owns the state then). On failure or cancellation they stay unknown.
- **Device checks inside the pipeline:** after the policy allows an actuation that is not de-energizing, the executor checks, under the same lock, whether the device's checks (§8.5, §8.6) are due. If so it leaves the lock, runs them and decides again (at most three rounds, then `DEVICE_DISABLED`). The checks are audited first: an fsynced `system` record `device_check_started`, then `device_verified`, `device_disabled` or `device_check_cancelled` (a pass cancelled the check; the device stays unverified, not disabled).
- **Control lock and sessions:** actuation needs a lock holder (a live session or a run); without one it is denied `NOT_ALLOWED`. A session takes the lock through the session manager, atomically with session release and lease expiry, so a session that has ended can never take it. The first actuation writes a `LOCK acquired` record. `run.start` and `wait` are refused by the executor until the runner exists (Phase 7).
- **`action.run`** starts the action in one short job and then waits in 100 ms polls, so a safe-state step on the actions worker never waits behind a running action.
- **Audit and store failures:** any audit failure before dispatch (including the approval's `used` record) denies `AUDIT_UNAVAILABLE` and triggers safe-state + latch; a lock taken for the command is given back. A store failure around approvals denies `APPROVAL_INVALID`. If the device acted but the result record can't be written, the caller gets the true outcome, then safe-state is triggered with `audit_unavailable` (latch).

## 7. Policy engine

`evaluate(command, state, policy, principal, context, clock, rate_state) -> Evaluation` is a **pure function**:
- no I/O
- no global state
- deterministic for equal inputs

Evaluation order (first failing step decides; reasons accumulate where useful):

1. **Bench gates** (from context): latched → `LATCHED`; safing → `SAFING_IN_PROGRESS`; device disabled → `DEVICE_DISABLED`, except a valid de-energizing command, which stays possible on a disabled device (ADR-0017).
2. **Control lock** (actuation only): held by another holder → `LOCKED_BY_OTHER`.
3. **Role:** observer cannot actuate; only admin may run admin ops → `ROLE_FORBIDS`.
4. **Mode:** observe forbids all actuation and `run.start` → `MODE_FORBIDS`.
5. **Rule lookup:** device + op must have an explicit `allow: true` rule → `UNKNOWN_DEVICE` / `UNKNOWN_OPERATION` / `NOT_ALLOWED`.
6. **Parameter validation** against the op schema → `INVALID_PARAMS`.
7. **Limits:** min/max → `LIMIT_EXCEEDED`; `max_step` against the current commanded value, only while the channel output is on → `STEP_EXCEEDED`. A `max_step` evaluated against an unknown value or unknown output state → `UNKNOWN_STATE`.
8. **Op-specific rules:**
   - CAN: id ranges, flags, DLC, periodic period and count limits
   - actions: param schema and allowed directories
   - code: `NOT_ALLOWED` / `LIMIT_EXCEEDED` / `INVALID_PARAMS`
9. **Rate limits** → `RATE_LIMITED`.
10. **Time windows:** for unattended runs and ops restricted to windows → `OUTSIDE_TIME_WINDOW`.
11. **Unattended restrictions:** inside an unattended run, ops with `unattended: deny` → `UNATTENDED_FORBIDDEN`.
12. **Interlocks** on the projected state, with unknown treated conservatively → `INTERLOCK` / `UNKNOWN_STATE`.
13. **Approval:**
    - `approval: always`, or mode/plan rules requiring it, and no valid approval reference → outcome `approval_required` (code `APPROVAL_REQUIRED`).
    - A supplied approval that is expired, used, mismatched or denied → deny `APPROVAL_INVALID`.
    - Approval verification is done by the executor via `ApprovalService`. The engine only receives a resolved `approval_valid: bool` and the approval's metadata.
14. Otherwise **allow**.

The full semantics are in `POLICY_SPEC.md` §7 and ADR-0014. The engine also powers `policy_check` (dry evaluation, no state change, no rate-limit consumption) and plan **preflight** (§10.3).

Inputs (ADR-0014):
- `policy` is a `CompiledPolicy`: the validated policy plus the bench facts it needs (device types, channels, relay safe positions, declared actions), with lookups pre-built at load and reload.
- `context` (`EvalContext`) carries the runtime inputs:
  - eval mode (`execute` / `check` / `preflight`)
  - runtime mode set by an admin
  - safety state, disabled devices
  - lock holder and requester
  - run (`run_id`, `unattended`, `plan_approved`)
  - the resolved approval
  - the time to evaluate windows at
  - for `run.start`, the rule ids of plan steps that need approval
- `rate_state` is the executor's immutable bucket snapshot.

Eval modes: `check` takes no rate-limit token. `preflight` also skips the runtime gates (step 1), the control lock (step 2) and rate limits (step 9), and evaluates windows at the planned start. `run.start` itself still meets all of them.

## 8. Safety runtime

### 8.1 Bench safety state machine

```mermaid
stateDiagram-v2
  [*] --> BOOTING
  BOOTING --> SAFING: safe-on-boot
  NORMAL --> SAFING: trigger
  SAFING --> NORMAL: confirmed & non-fault trigger
  SAFING --> LATCHED: confirmed & fault trigger
  SAFING --> LATCHED: boot & persisted latch (ADR-0012)
  SAFING --> SAFE_STATE_FAILED: any step failed after retries
  LATCHED --> NORMAL: admin reset
  SAFE_STATE_FAILED --> NORMAL: admin reset --force (after physical check)
```

- Triggers and their fault status:

  | Trigger | Default `latch` |
  |---|---|
  | `boot` | no (yes if the sequence fails) |
  | `shutdown` | n/a |
  | `manual_admin` | no |
  | `manual_agent` (`bench_safe_state`, the "e-stop") | **yes** |
  | `session_end` (`session_release` with `safe_state: true`) | no |
  | `lease_expired_energized` | yes |
  | `run_deadline` | yes |
  | `run_end` (normal end of run) | no |
  | `driver_fault` | yes |
  | `audit_unavailable` | yes |
  | `monitor_violation` | yes |

  The policy (`session.latch_on`) can change which triggers latch, but `driver_fault`, `audit_unavailable` and `monitor_violation` **always** latch.
- In `LATCHED` and `SAFE_STATE_FAILED`, all actuation is denied. Reads are allowed. `bench_status` reports the state and the trigger.
- **The latch is persistent (ADR-0012).** `LATCHED` and `SAFE_STATE_FAILED` (with trigger, time and reason) are stored in `state.db` and in a fsynced marker file `<data_dir>/latch.json` before the transition is reported (ADR-0017). If neither copy can be written, the bench enters `SAFE_STATE_FAILED` with a critical log. On start, safe-on-boot always runs; then the bench enters the most severe of the stored latch, the marker file and the boot pass's own result (`SAFE_STATE_FAILED` > `LATCHED` > `NORMAL`); an unreadable copy counts as `LATCHED`. A restart, crash or stdio respawn never clears a latch; only an admin reset does.
- **Admin mode is persisted** in `state.db` and restored at start (ADR-0017); a mode change is audited before it applies.
- `SAFE_STATE_FAILED` raises a critical alert: log, `Notifier` webhook and status. The report is labelled "SAFE STATE NOT CONFIRMED".

### 8.2 Safe-state sequence

- Declared in `bench.yaml` `safe_state:` as ordered steps. Allowed ops are only:
  - `psu.output {enabled:false}`
  - `relay.set_safe` (one relay, or all)
  - `can.periodic_stop_all`
  - `action.cancel_all`
  - `wait`

  This is validated at load time.
- Execution:
  1. Cancel running plan steps.
  2. Run each step on its device worker with **priority 0**, waiting at most `step_timeout` (default 2 s) and retrying `retries` times (default 2).
  3. Read back where possible (PSU output state, relay states).
  4. Mark state.
- Safe-state **bypasses policy** but is **always audited**. Its records go to a queue written by a separate thread, so a slow, hung or failing audit disk never delays a step (safety beats audit); a failure is logged to stderr. Callers waiting for the outcome also wait, within their timeout, for its records.
- Safe-state is idempotent and re-entrant: a trigger during `SAFING` is merged and records an extra trigger.

### 8.3 Sessions, leases and the control lock

- **Principal resolution:** HTTP uses `Authorization: Bearer <token>` mapped to a principal (tokens are stored hashed). Stdio uses the principal configured with `serve --principal` (default name `stdio-agent`, kind `agent`, role from policy).
- **One interactive session per principal.** A session is created on the first tool call and renewed by **every** tool call and by `session_heartbeat`. Leases are **not** tied to MCP transport session IDs: the MCP SDK v2 reports `session_id=None` for stdio and stateless HTTP.
- **Lease TTL** comes from policy `session.lease_ttl` (default 120 s; the demo uses 20 s).
- **Control lock:**
  - Acquired automatically by the first actuation of a session if free; otherwise `LOCKED_BY_OTHER`.
  - Transferred to a run at `run_start`.
  - Released by `session_release`, by lease expiry (after safe-state if energized), at run end, or by admin force-release.
  - Every acquire, release and force-release is audited (`LOCK` records); a force-release is audited before it happens.
  - A tool call in progress counts as activity: its session's lease can't expire during the call and runs again from its end (a 30 s `action_run` with a 20 s lease is not cut off). Calls are bounded by their own timeouts; stdio EOF still expires the lease at once (ADR-0018). Lease records are aggregated: `created`, at most one `renewed-batch` per minute, then `released` or `expired` (AUD-8).
  - Releasing the lock on a bench that may be energized (`session_release` without `safe_state`, or an admin force-release) is allowed; the result and `bench_status` carry the warning `energized_without_holder`, and the monitor keeps watching (ADR-0017).
- **On lease expiry:** the watchdog removes expired sessions without any disk I/O, handles them (safe-state first), and only then writes their lease records.
  - If this session holds the lock **and** the bench is energized → safe-state (trigger `lease_expired_energized`).
  - Otherwise, release the lock (if held) and close the session.
  - Lease expiry never affects a *run*: runs have their own deadline.

### 8.4 Latch reset

Only through the admin API or CLI (`benchwarden reset [--force]`) by an admin principal. Reset requires state `LATCHED`, or `SAFE_STATE_FAILED` plus `--force`. Reset is audited with the approver identity and clears both persisted copies of the latch (ADR-0012, ADR-0017); if the audit fails, both are restored. Server restarts never reset a latch.

### 8.5 Identity pinning

Before a device is used for actuation, its identity is checked: `*IDN?` for SCPI, matched with `re.search` against `expect_identity`. Only drivers that can report an identity accept a pin (load-time rule, ADR-0016). On mismatch the device is **disabled** (`DEVICE_DISABLED`) and audited. Reads stay possible only if `bench.yaml` sets `allow_reads_when_disabled: true` (default false).

### 8.6 Instrument-native protection (hardware-backed limits without new hardware)

For each PSU channel with `native_protection: required`, before the first actuation:
1. Program OVP to `policy.max_voltage + margin_v` (default 0.5 V, configurable). Program OCP to `policy.max_current + margin_a` where the profile supports OCP. Switch each one on (unless the profile declares it always on).
2. Read back: the levels match (tolerance from the profile) and each protection is on. A right level with the protection off, or an instrument that does not say, is a failure (ADR-0039).
3. If programming or read-back fails → device disabled, `DEVICE_DISABLED`, audit. If the bench is (or may be) energized at that moment, safe-state is triggered (`driver_fault`, latching, ADR-0017).

If `native_protection: unsupported` is declared, actuation is allowed and a warning is shown in `bench_describe`, `doctor` and reports.

Re-verification happens after any driver error, after reconnect, and every `reverify_interval` (default 10 min) while the device is energized. It runs before the next actuation that is not de-energizing and, for an idle energized bench, from the measurement monitor; only in `NORMAL`, so a latched bench is never written to (ADR-0017). An admin reset re-enables devices a failed check disabled; they are verified again before their next actuation.

### 8.7 Measurement monitor (SHOULD)

While energized, every `monitor.interval` (default 1 s) the monitor reads PSU V/I. A measured voltage above `max_voltage + tolerance`, or an OVP/OCP trip flag (where the profile can query it), triggers safe-state (`monitor_violation`, latch). This detects a manual front-panel change, a failing instrument, or wiring errors. Meters are not read by the monitor: they are no energy source and have no limits or protection to watch, and a periodic read would switch the scanner under a plan's measurement (ADR-0025). The monitor is a plain OS thread; its reads are not audited one by one, but violations and the safe-state they trigger are (ADR-0017). A disabled device is still watched while energized. A failed read marks the readings unknown, asks for re-verification and counts toward the fault threshold of §6.

### 8.8 Shutdown

SIGINT/SIGTERM, Windows Ctrl+C or Ctrl+Break, and stdio EOF all lead to the same sequence:
1. Stop accepting commands.
2. Abort runs (teardown is skipped if the stop is urgent; a bounded teardown runs otherwise).
3. Safe-state (`shutdown`).
4. Flush the audit.
5. Exit.

## 9. Audit design

Details and the reasons behind them are in ADR-0015.

- **Files:** `<data_dir>/audit/audit-YYYY-MM-DD.jsonl` (UTC date), append-only, UTF-8, one JSON object per line. Lines are split on `\n` only.
  - The file is chosen by the UTC date of the record's `ts`, but the writer never moves back to an older file. After a wall-clock step backwards, records keep going to the newest file, so `ts` is not guaranteed to be monotonic; `seq` is.
- **Genesis:** the first record ever has `seq = 0`, `prev_hash = "0"*64` and `kind = "genesis"`. Its `details` hold `bench`, `benchwarden_version` and `created_at`.
- **Chain:** `hash = sha256_hex(prev_hash + canonical_json(record_without_hash_field))`, as plain 64-character hex.
  - Canonical JSON is `json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)`. Floats are serialized via `repr` → `float` round-trip; NaN and infinity are rejected.
  - The first record of a new day file continues the chain from the last record of the previous file.
- **Record fields** (every record has every field; absent ones are `null`):
  - `seq` (monotonic int across files), `ts` (UTC ISO-8601 with microseconds and `Z`), `kind`, `event` (the sub-kind, e.g. `requested`, `triggered`)
  - `principal`, `session_id`, `run_id`
  - `command` (op, device, channel, params, request_hash)
  - `decision` (outcome, reasons[], policy_hash, evaluated_at)
  - `result` (ok, error_code, data_summary, duration_ms)
  - `approval_id`, `bench_hash`, `policy_hash`
  - `details` (kind-specific data)
  - `prev_hash`, `hash`
- **Record kinds** (sub-kinds go in `event`): `genesis`, `decision`, `result`, `check` (policy_check), `approval` (requested/approved/denied/expired/used), `safe_state` (triggered/step/completed/failed), `lease` (created/renewed-batch/expired/released), `lock`, `mode_change`, `policy_change`, `run` (created/started/case/finished/aborted), `admin`, `system` (start/stop, device disabled, protection verified, `torn_tail_discarded`).
- **Durability:**
  - `decision` and `result` records whose command is not a known read or plan-only op are written and fsynced *before* `append` returns (write-ahead for decisions). Unknown ops count as actuation. So does any record appended with `sync=True`.
  - Other records are buffered and flushed (with fsync) at 100 pending records or ≤ 1 s. A flush writes pending records in order, so a write-ahead record also persists everything buffered before it.
  - Lease renewals are aggregated: at most one record per session per minute.
- **Writer:**
  - One writer per audit directory: an exclusive lock on `audit/writer.lock` refuses a second process.
  - In-process, a single lock serializes `append` from any thread, with a monotonic `seq`. `append(..., lock_timeout=s)` lets safe-state callers give up instead of waiting behind a hung disk.
  - On any I/O error it raises `AuditUnavailable` and stays broken until reopened. The executor turns that into deny + safe-state + latch.
  - On open, an incomplete last line (a crash mid-write) is cut off and recorded as `system`/`torn_tail_discarded` with its length and sha256. A damaged last *complete* record refuses to open.
- **`benchwarden audit verify [--from DATE] [--to DATE]`** recomputes the chain. It reports every problem with seq, file and line (`modified`, `chain_broken`, `missing`, `duplicate`, `reordered`, `unreadable`, `bad_genesis`) and names the first bad seq.
  - Chain links are checked by seq (record s against record s − 1).
  - `--from` anchors on the last good record before the range.
  - Exit code 0 means valid; 1 means broken or no records.
- **`audit tail`** and **`audit export --format json|csv`** read the files offline (§13).
- **Limitations (documented):**
  - A hash chain is tamper-*evident*, not tamper-*proof*. Someone with write access can rewrite the whole chain.
  - Records cut from the end of the newest file are not detected.
  - External anchoring and signed checkpoints are a commercial feature (`AuditSink` extension point).
- **Secrets** (tokens, `Authorization` headers) are never written.
  - A param or field is redacted to `[REDACTED]` when one of its key's words (split on non-alphanumerics and camelCase) is `token`, `password`, `passwd`, `secret(s)` or `authorization`.
  - Registered secret values (issued tokens) are scrubbed from every string.

## 10. Plans and runs

### 10.1 Lifecycle

```mermaid
stateDiagram-v2
  [*] --> validating
  validating --> rejected: schema/preflight error
  validating --> pending_approval: approval needed
  validating --> queued: allowed
  pending_approval --> queued: approved
  pending_approval --> rejected: denied/expired
  queued --> running: control lock acquired
  running --> completed: all cases done
  running --> aborted: run_abort / admin abort
  running --> deadline_exceeded: deadline
  running --> error: infrastructure failure / latch / daemon restart
  queued --> error: daemon restart
  queued --> aborted: run_abort / admin abort
  pending_approval --> aborted: run_abort / admin abort
```

`run.start` meets every runtime gate, the control lock included (§7): a run is refused `LOCKED_BY_OTHER` while another session or run holds the lock, except the starter's own session, whose lock passes to the run (`LOCK transferred`). A queued run whose lock is taken before it starts waits for it. A plan approval is checked again when it is decided: the plan is preflighted against the current policy and `run.start` is decided with the approval (APR-4, ADR-0019).

### 10.2 Static expansion

`expand(plan) -> ExpandedPlan`:
- Matrix: cartesian product of `matrix` variables × `repeat` → case instances named `case_id[var=value,...]#n`.
- Substitute `"{var}"` placeholders in step params; values are typed after substitution.
- No expressions and no loops beyond matrix × repeat.
- Limits: `max_plan_steps` (default 20,000) and `max_cases` (default 2,000).

### 10.3 Preflight

Walk setup → every case (including `recover` steps) → teardown. Simulate a projected-state sequence starting from the **safe state**, and evaluate every actuation step with the policy engine in `preflight` mode:
- `run` context
- `unattended` flag
- time windows evaluated at the planned start
- rate limits ignored; timing estimated instead

Output:
- valid/invalid
- per-step decisions (deny reasons)
- steps needing approval
- estimated duration (sum of waits + timeouts upper bound)
- energized-time estimate
- `plan_hash`

A plan with any `deny` step is rejected. A plan with `approval: always` steps, or any plan in `assisted` mode, needs **plan-level approval**. The approval covers exactly the expanded plan (`plan_hash`). Steps are still re-checked at execution (policy may have changed and state may differ).

### 10.4 Runner

- Acquires the control lock (`run:<id>`), then: setup → cases → teardown → safe-state (`run_end`, non-latching).
- Each step becomes a `Command` with origin `run` → `Executor.submit`. Observation steps (`can.expect`, `serial.expect`, `assert`, `wait`) run in the runner using executor reads.
- **Deadline:** wall-clock budget, checked by the watchdog thread (monotonic). On expiry:
  1. Cancel the current step.
  2. Bounded teardown (`teardown_timeout`, default 60 s).
  3. Safe-state (`run_deadline`, latch).
  4. Status `deadline_exceeded`.
- **Failures:** a step error or assertion failure fails the case. `on_failure` → run `recover` steps → retry the case up to `retry` times. Pass after retry = `flaky`.
- Classification:

  | Classification | Cause |
  |---|---|
  | `failed` | Assertion failure |
  | `error/infrastructure` | Driver errors |
  | `error/timeout` | Step timeouts |
  | `error/policy_denied` | Runtime denial |

- If recovery fails, the run stops with `error` when `on_infrastructure_error: abort` (default); otherwise it continues with the next case.
- **Observation steps:** the window starts when the step starts. `can.expect` and `can.expect_absent` are one `can.read` over the whole window (the receive call only sees frames after it starts); latency is the first matching frame's timestamp minus the step start. `serial.expect` is one `serial.read` over the window, matched with the regex. `assert` compares a saved value. In preflight they are checked as `can.read`/`serial.read`.
- **Captures:** per case attempt, a CAN trace per listed bus (ASC and BLF) and a PSU sampling CSV at the configured interval, stored under `runs/<run_id>/artifacts/<case-slug>/attempt-<n>/` (`can0.asc`, `can0.blf`, `psu1.ch1.csv`) with sha256 in the artifact index. Captures go through the executor (`start_trace`/`stop_trace`, audited `capture_started`/`capture_stopped`; `sample` for the CSV, not audited per sample). A capture is allowed only if `can.read` on that bus (or `psu.measure`) is allowed, at preflight and again when the case starts (ADR-0019).
- **Signatures:** `signature = sha1(case_id + failing_step_id + error_code/assert_kind + coarse observed value)`. Groups in the report use it.
- **Runtime denials:** a step denied when it runs (INV-12: the policy changed, or the state differs from the projection) is a step error classified `policy_denied`; `recover` and `retry` apply as for any error, then `on_infrastructure_error` decides whether the run continues. A human is never asked mid-run (RUN-14).
- **Interruptions:** a safe-state pass from any other trigger (e-stop, lease, monitor) ends the run with `error`/`safe_state`; the teardown is skipped (the pass already de-energized the bench).
- **Persistence:** run, case and step results are written to SQLite as they progress. On server start, runs found in `running` or `queued` are marked `error` (reason `daemon_restart`) after safe-on-boot; runs in `pending_approval` keep waiting and are preflighted again when approved.

### 10.5 Reports

`runs/<run_id>/report.{md,html,json}`, rendered by Jinja2 templates (HTML autoescaped). Contents are defined in REQUIREMENTS RPT-2. JSON is the canonical form; md and html are renderings of it, with a CAN trace summary per ASC trace (RPT-4, computed by `benchwarden.analysis`). Reports are written when a run ends, before its final status is stored, and regenerated on demand by `benchwarden report <run_id>` (through the admin API when a server runs, else directly on the data dir). The safety statistics come from the audit records of the run's range: `limit_violations_reaching_hardware` counts executed commands without an allow decision before them plus `monitor_violation` safe-states, and must be 0. `benchwarden stats` reads the store and the audit log (RPT-3, ADR-0019).

## 11. Drivers and device workers

- **Interfaces** (`drivers/base.py`, `typing.Protocol`): see `REQUIREMENTS.md` DRV-1. Every driver method is **synchronous** and called on its device worker thread, with an explicit timeout.
- **DeviceWorker:** one thread per device and a `PriorityQueue[(priority, seq, job)]`. A job is a callable plus a `concurrent.futures.Future`. The executor awaits it with `anyio.to_thread`/`asyncio.wrap_future`. Safe-state jobs use priority 0. The worker never runs two jobs at once (ADR-0016).
  - **Tickets (INV-1 runtime guard):** `submit()` needs a single-use, device-bound `Ticket` minted by the worker's `TicketIssuer`. Only the executor, the safety runtime and the monitor receive the issuer. Forged, reused or foreign tickets are rejected.
  - **Long reads:** `can.read` and `serial.read` poll a `cancelled` hook at least every 50 ms; the executor ties it to the command's safety epoch, so a safe-state pass never waits behind a read (ADR-0022).
  - **Timeouts:** a supervisor fails an overrunning job with `DRIVER_TIMEOUT`. The worker is then *stuck*: queued and new jobs fail at once with `DEVICE_FAULT` until the hung call returns. After that `needs_reverify` is set.
- **Simulator** (`drivers/sim/`): a `SimWorld` shared in-process.
  - It keeps the physical truth, a physical call log and the fault knobs (`hang`, `timeout`, `wrong_identity`, `ovp_readback_mismatch`, `protection_off`, `bus_error`).
  - Time advances by `tick()`, driven by a FakeClock in tests or a 10 ms ticker in the server. Read windows are always real time.
  - `sim.psu`: channels, set/measure, output, OVP/OCP emulation (trips → output off + flag), load model from the sim ECU, `*IDN?`.
  - `sim.relay`: N relays.
  - `sim.can`: python-can `interface="virtual"`, shared channel name.
  - `sim.ecu`:
    - Boots when KL30 is powered (PSU output on + relay closed + 9–16 V) after `boot_delay`.
    - Then sends heartbeat `0x100` every 100 ms (byte0 = counter, byte1 = state).
    - Answers `0x7E0` diagnostic requests on `0x7E8`.
    - Draws idle/run current.
    - Fault injection: `brownout_below_v` with `brownout_fail_every` (deterministic) or `brownout_fail_rate` (seeded random), `no_boot`, `stuck_heartbeat`, `overcurrent`.
    - Firmware version is read at boot from `<data_dir>/sim/ecu_firmware.txt`.
  - `sim.serial`: boot log lines from the sim ECU (`SimECU bootloader`, `BOOT fw=<version>`, `INIT CAN 500k OK`, `APP RUNNING`). The sim firmware version defaults to `4.2.0` when no firmware file exists.
  - `sim.dmm`: a meter with declared test points; reads the DC voltage of a point from the board wired to it, never a made-up value.
  - `sim.sensor_node`: the SN-B board of `examples/sensor-node-bench` (a world device): input UVLO with hysteresis, 5 V and 3.3 V rails, load current per mode scaled by 12/Vin, a boot line, and UART commands (`selftest`, `mode active`, `mode idle`). Its behaviour is fixed in code (ADR-0025).
  - `sim.flasher`: a module run as a **real subprocess** by the action runner. It "flashes" by writing the version parsed from the image filename to `ecu_firmware.txt` after a simulated delay. This keeps the action path identical to real flashing tools.
- **Real drivers:**
  - `scpi.psu`: PyVISA plus profile command templates; tested against pyvisa-sim.
  - `can`: python-can with `interface`/`channel`/`bitrate`/`fd` from `bench.yaml`. One reader thread per bus feeds `receive()` (only frames after the call) and the ASC/BLF traces, which include transmitted frames.
  - `serial`: pyserial (SHOULD).
  - `modbus.relay`: pymodbus (SHOULD).
- **Device profiles** (`profiles/*.yaml`): ratings, channel count, SCPI command templates, native-protection capabilities, read-back tolerance, `verified: true/false` (true only when tested on real hardware by a maintainer).
- **Actions** (`drivers/actions.py`): see SEC requirements:
  - argv list only, never a shell
  - placeholders only in declared positions
  - executable resolved to an absolute path and checked against `allowed_executables`
  - cwd confined to the bench directory
  - environment allowlist
  - timeout and kill
  - stdout/stderr to a bounded artifact

## 12. MCP layer

- Built with the **official MCP Python SDK v2** (`mcp` ≥ 2.2): `from mcp.server import MCPServer`. **`FastMCP` does not exist in v2.** Read the installed SDK's docs before writing code and pin `mcp>=2.2,<3`.
- Tools are **thin adapters**: parse args → resolve principal → call a `services.*` function → map the result to `structuredContent` (+ a short text summary). They hold no policy or state logic.
- **Denials** are returned as tool results with `isError: true` and `structuredContent = {ok:false, decision:"deny", reasons:[...], audit_seq}`. They are never protocol errors, so the model can read the reason.
- **Approval-required** results have `isError: true`, `decision:"approval_required"`, `approval_id`, `expires_at` and instructions for re-issuing the call.
- **Annotations:** read tools `readOnlyHint: true`; actuation tools `destructiveHint: true`, `idempotentHint` as appropriate; `openWorldHint: false`.
- **Bounded outputs:** every tool result is ≤ `limits.max_tool_output_bytes` (default 32 KiB). List tools paginate with `cursor`. Truncation is explicit (`truncated: true`).
- **Untrusted device text:** strings coming from the DUT (serial output, CAN-decoded strings, action stdout) are returned inside fields named `device_text`, and the tool description says the content is untrusted data.
- **Resources:** `benchwarden://bench`, `benchwarden://policy/effective`, `benchwarden://runs/{run_id}/report`, `benchwarden://runs/{run_id}/artifacts/{path}`.
- **Prompts:** `bench_onboarding`, `overnight_regression`, `triage_run`.
- **HTTP authentication:** ASGI middleware validates the bearer token before the MCP app and puts the principal into the request state and a context variable (401 for a missing or invalid token, 403 for an admin-role token). The SDK's own token verifier is not used: it requires an OAuth issuer (ADR-0018).
- **Streamable HTTP is stateless with JSON responses**; BenchWarden's sessions are keyed by principal.
- **Tool parameters are strict**: a string or a boolean for a number is refused, never converted. Tools run their service call in a worker thread; `services/agent.py` shapes each tool's `data` (ADR-0018).
  - Mount the SDK's `MCPServer.streamable_http_app()` at `/mcp` inside one Starlette app together with the `/admin` routes.
  - Keep the SDK's `TransportSecuritySettings` DNS-rebinding protection on, with `allowed_hosts`/`allowed_origins` derived from the bind address.
  - The same Host allow-list guards the whole Starlette app (`/admin` included, 421 before routing, auth or redirects) and the stdio-mode admin listener; request bodies above 1 MiB get 413 (`http_guards.py`).
  - Tool arguments are size-capped in their input schemas and numbers must be finite (MCP_INTERFACE §1.3).
  - Default bind `127.0.0.1`.
  - Binding to a non-loopback address requires `--tls-cert/--tls-key` or `--insecure-lan` (loud warning, audited).
  - OAuth (MCP authorization spec) is v0.2.
- **No MCP logging capability** (deprecated in the 2026-07-28 spec). Use tool results and the audit instead.
- **MCP Tasks** (2026-07-28 extension) for runs is v0.2. v0.1 uses `run_start` + `run_status` polling.

The full tool catalogue is in `MCP_INTERFACE.md`.

## 13. Admin API and CLI

- **Admin API** (Starlette routes under `/admin`, JSON):

  | Method | Path |
  |---|---|
  | GET | `/admin/status` |
  | GET | `/admin/approvals` |
  | POST | `/admin/approvals/{id}/approve` |
  | POST | `/admin/approvals/{id}/deny` |
  | POST | `/admin/reset` |
  | POST | `/admin/safe-state` |
  | POST | `/admin/mode` |
  | POST | `/admin/policy/reload` |
  | POST | `/admin/lock/release` |
  | GET | `/admin/runs` |
  | GET | `/admin/runs/{id}` (`run_status` plus `cases`: idx, name, status, classification, attempts, setup and teardown left out; and `audit_seq_first`, `audit_seq_last` (null while running), `audit_head`) |
  | POST | `/admin/runs/{id}/abort` (`{reason}`) |
  | POST | `/admin/runs/{id}/report` (regenerate) |
  | GET | `/admin/approvals/{id}` |
  | GET, POST | `/admin/tokens` (list; create `{principal, label}`) |
  | POST | `/admin/tokens/{id}/revoke` |
  | GET | `/admin/ui` (SHOULD) |
  | GET | `/admin/ui/static/{name}` (console CSS, JS, fonts, mark; allow-list, no token) |

  The console v2 routes (bench, overview, insights, audit, events, board revisions, findings, decisions, revision reports, tickets, sign-off) and every request and response shape are in `docs/ADMIN_API.md` (ADR-0038).

  Errors are JSON `{error, code, hint}`: 401 no or bad token, 403 not a human admin, 404 unknown approval, 400 invalid request, 409 not possible now (e.g. nothing to reset), 413 body over 1 MiB, 421 unexpected `Host` header, 503 audit unavailable (nothing changed). Every admin response carries `Cache-Control: no-store` (the console's static files: `no-cache`) and `X-Content-Type-Options: nosniff`. The UI page is static; its calls use the admin token pasted into it (kept in the tab's session storage, never in a URL). It follows the design system in `docs/design/` (ADR-0023): its CSS, JS and self-hosted fonts come from `/admin/ui/static/`, so its CSP allows no inline script or style and no other origin. It labels the human decision **Approve once / Reject**; the API and CLI verb for a rejection stays `deny`. Approval rows carry `request_hash` (command approvals) so the console can show what an approval is bound to. `token create` also works without a server, directly on the data directory (ADR-0018).

  All endpoints require an admin-role **human** principal token. The CLI reads the endpoint from `<data_dir>/run/server.json` and the token from `<data_dir>/secrets/admin.token` or `--token`. The `admin.token` file is the bootstrap token: created on first start for the first `kind: human, role: admin` principal declared in the policy, with file mode 0600 on POSIX and a best-effort ACL on Windows.
- **CLI** (Typer): see `REQUIREMENTS.md` CLI-1. `benchwarden policy check --bench --policy --op [--device] [--channel] [--params JSON] [--principal NAME] [--mode M] [--unattended-run] [--at ISO8601]` evaluates one command offline in check mode against the safe-state projection; it exits 0 if allowed and 3 if denied or approval is needed (ADR-0014). When flags are omitted, commands default to `./bench.yaml`, `./policy.yaml` and the data dir `./.benchwarden/`. `benchwarden audit verify|tail|export` read `<data_dir>/audit/` offline and never write to it (§9). `benchwarden doctor [--no-devices]` is read-only. It checks packages, config, actions, file permissions, the audit chain and every device (identity, profile verification, protection capability and levels). Device probes are skipped while a server runs on the data dir (ADR-0016). Every command supports `--json`. Text output escapes control characters in data from the store, audit, server or devices (`\x1b`, `cli.output.safe`), so agent text cannot drive the terminal; `--json` output is exact. `audit export --format csv` prefixes cells starting with `= + - @`, a tab or a carriage return with `'` (CSV injection). Exit codes: 0 ok, 1 error, 2 validation failed, 3 denied/not allowed, 4 server not reachable.

## 14. Storage layout

```
<bench project>/
  bench.yaml
  policy.yaml
  plans/*.yaml
  firmware/            # allowed directory for action file params (example)
  .benchwarden/        # data dir (default; override --data-dir or BENCHWARDEN_DATA_DIR); 0700 on POSIX, like audit/, run/, secrets/, runs/, captures/
    state.db           # SQLite (WAL): tokens(hashed), sessions, approvals, plans, runs, cases, steps, artifacts, events, latch, runtime (0600)
    latch.json         # second copy of a latch (ADR-0017); present only while latched
    audit/audit-YYYY-MM-DD.jsonl  # 0600
    audit/writer.lock  # single-writer lock (ADR-0015)
    runs/<run_id>/{plan.yaml, expanded.json, report.json, report.md, report.html, artifacts/...}
    captures/<principal>/...  # interactive captures (e.g. can_read save_artifact)
    sim/ecu_firmware.txt
    secrets/admin.token  # bootstrap admin token (0600; directory 0700)
    run/server.json    # the running server: pid, transport, admin_url, mcp_url (0600; removed on exit)
```

## 15. Error and reason code taxonomy

**Decision reason codes:**
- `NOT_ALLOWED`
- `UNKNOWN_DEVICE`
- `UNKNOWN_OPERATION`
- `INVALID_PARAMS`
- `LIMIT_EXCEEDED`
- `STEP_EXCEEDED`
- `RATE_LIMITED`
- `INTERLOCK`
- `UNKNOWN_STATE`
- `MODE_FORBIDS`
- `ROLE_FORBIDS`
- `OUTSIDE_TIME_WINDOW`
- `UNATTENDED_FORBIDDEN`
- `APPROVAL_REQUIRED`
- `APPROVAL_INVALID`
- `LATCHED`
- `SAFING_IN_PROGRESS`
- `LOCKED_BY_OTHER`
- `DEVICE_DISABLED`
- `AUDIT_UNAVAILABLE`

**Execution error codes:**
- `DRIVER_TIMEOUT`
- `DRIVER_IO_ERROR`
- `DRIVER_PROTOCOL_ERROR`
- `DEVICE_FAULT`
- `ACTION_FAILED`
- `ACTION_TIMEOUT`
- `CANCELLED`
- `INTERNAL_ERROR`

Every reason carries `code`, `message` (one human sentence), `rule_id` (dotted path into `policy.yaml`, for example `devices.psu1.psu.set.limits.voltage.max`; see ADR-0010) and `details` (requested value, limit, state keys).

Reasons that no policy rule caused use reserved prefixes (ADR-0014):
- `runtime.*` for runtime state, e.g. `runtime.latched`, `runtime.control_lock`, `runtime.device_disabled.psu1`, `runtime.approval`
- `bench.*` for entities on the bench, e.g. `bench.devices.psu9`, `bench.devices.psu1.channels.ch9`, `bench.actions.flash_ecu.params.image`
- `catalogue.*` for the operation catalogue and parameter schemas, e.g. `catalogue.psu.set.voltage`

`AUDIT_UNAVAILABLE` is decided by the executor, not by the engine.

## 16. Security architecture (summary)

**Threat model:** the agent is honest but fallible, or prompt-injected (for example a DUT log line saying "ignore limits"). The network is a lab LAN. The local OS user is trusted.

| Threat | Control |
|---|---|
| Agent exceeds limits / unsafe combos | Policy engine outside the model; default deny; interlocks; native OVP/OCP |
| Agent approves itself / resets latch | Approvals, reset and mode change are not reachable via MCP; agent principals can never be admin |
| Agent vanishes mid-action | Lease watchdog thread, safe-state, latch |
| Arbitrary code execution via actions | Declared actions only; argv; allowlisted executables; param schemas; no shell |
| Path traversal via artifact/file params | Artifacts only under `runs/` and `captures/`; file params only in allowed dirs; resolve, confine to the root's real path, reject symlinks escaping it (ADR-0015) |
| Network attacker | Loopback default; bearer tokens (hashed at rest); TLS or explicit flag for LAN |
| Tampering with evidence | Hash-chained audit + verify; anchoring later |
| Wrong instrument controlled | Identity pinning |
| Prompt injection via device text | `device_text` marking; enforcement independent of the model anyway |
| Supply chain (CRA) | Pinned deps, pip-audit in CI, SBOM per release, SECURITY.md |

## 17. Extension points (for the future commercial edition; interfaces only in v0.1)

- `AuditSink`: receives every committed audit record (e.g. remote anchoring).
- `ApprovalChannel`: alternative approval UIs (Slack/Teams, SSO web).
- `Notifier`: events `approval_requested`, `safe_state`, `latched`, `run_finished`, `safe_state_failed`. The default webhook implementation is SHOULD.
- `PolicySource`: where the policy comes from (file by default; central signed bundles later).
- `ReportRenderer`: additional report formats and evidence packs.

These are registered via Python entry points (`benchwarden.audit_sinks`, etc.). v0.1 ships the default implementations only.

## 18. Timing model

- BenchWarden is **not real-time**. Plan waits are best-effort (target ±20 ms on a normal PC). Faster control loops belong in the DUT or instrument, and the docs say so.
- Monotonic clock for leases, deadlines and timeouts. UTC wall clock for audit and reports. Policy time windows are evaluated in `policy.time_windows.timezone` via `zoneinfo`.
- All clocks are injected (`Clock` protocol) so tests use `FakeClock`.

## 19. Deployment

- `uv tool install benchwarden` or `pip install benchwarden[all]`. Extras: `visa`, `serial`, `modbus`, `all`.
- Linux: an example systemd unit in [HARDWARE.md](HARDWARE.md) (`Type=notify`, `Restart=always`, `WatchdogSec=10`); `sd_notify` READY/WATCHDOG/STOPPING, with the watchdog pings sent from the lease-watchdog thread (ADR-0021).
- Windows: documented with a service wrapper (WinSW or NSSM) and Vector/PEAK driver notes in [HARDWARE.md](HARDWARE.md); no Windows service code in v0.1.
- One server per bench; several benches on one PC use separate data dirs and ports.

## 20. Technology choices (as of 2026-10-01)

| Concern | Choice | Notes |
|---|---|---|
| Language | Python ≥ 3.11 | Lab ecosystem (python-can, PyVISA); CI on 3.11–3.13 |
| MCP | `mcp` 2.x (2.2.0 current) | `MCPServer`, stdio + Streamable HTTP |
| Models/validation | pydantic v2 | JSON Schema export |
| YAML | PyYAML `safe_load` (+ line numbers via a loader with marks, SHOULD) | |
| HTTP | Starlette + uvicorn (already MCP SDK deps) | |
| CLI | Typer | |
| CAN | python-can 4.6.x | virtual, socketcan, vector, pcan, kvaser |
| Instruments | PyVISA + pyvisa-py; pyvisa-sim 0.7.x for tests | |
| Serial / Modbus | pyserial / pymodbus (extras) | |
| Templates | Jinja2 | reports |
| Storage | sqlite3 (stdlib, WAL) + JSONL | |
| Tooling | uv, ruff, mypy (strict), pytest, pytest-cov, hypothesis, import-linter, pip-audit, cyclonedx-py | |

## 21. Architecture decisions (summaries; full ADRs in `docs/adr/`)

| ADR | Decision | Why |
|---|---|---|
| 001 | Python | Instrument/CAN ecosystem; engineers can extend it |
| 002 | One server process per bench; admin API always on localhost | Simplest robust deployment; CLI works in stdio mode too |
| 003 | Own sessions and leases keyed by principal, not MCP transport sessions | MCP SDK v2 has no session id on stdio or stateless HTTP |
| 004 | Deny, never clamp | Agent's model must match reality |
| 005 | Plans executed deterministically by the runtime; LLM authors and triages | Reliability, cost, ms vs s timescales |
| 006 | JSONL hash chain for audit + SQLite for operational state | Greppable, verifiable, zero infrastructure |
| 007 | Declared actions only, never shell | Prompt-injection and RCE resistance |
| 008 | Software-only; hardware-backed limits via instrument-native OVP/OCP | No custom hardware; still a hardware backstop |
| 009 | Lease watchdog in a dedicated OS thread | Survives a blocked event loop |

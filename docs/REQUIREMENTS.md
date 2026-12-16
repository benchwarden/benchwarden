# BenchWarden: Requirements Specification (v0.1.0)

**How to read this document**
- **Priority:**
  - **MUST**: v0.1.0 release blocker.
  - **SHOULD**: in v0.1.0 if time allows; otherwise v0.2 with a CHANGELOG note.
  - **COULD**: later.
- **Phase:** the build phase (P0–P8, in the maintainers' build log) in which the requirement is implemented.
- **Verification** is described per area. Every MUST has at least one automated test. Its test ID is listed in `TEST_PLAN.md` and tracked in the maintainers' build log.
- Normative details live in `POLICY_SPEC.md` (formats, semantics), `MCP_INTERFACE.md` (agent API) and `ARCHITECTURE.md` (design). Requirements reference them instead of repeating them.

---

## 1. Safety invariants (highest priority; never weakened)

These invariants are the product. Each one has dedicated tests (unit + property-based + integration) that **must never be deleted, skipped or weakened**. Any change to an invariant needs an ADR and explicit approval from the project owner.

| ID | Invariant | Verification |
|---|---|---|
| **INV-1** | **Single choke point.** No driver method that changes physical state is invoked except through `Executor.submit` (normal ops) or `SafeStateController` (safe-state ops). | import-linter contract; runtime guard (device workers only accept jobs carrying an internal ticket that only the executor/safety modules can create); property test comparing simulator call log with audit `allow` records |
| **INV-2** | **Write-ahead audit.** Every actuation driver call is preceded by a durably written (fsynced) `allow` decision record with the same `request_hash`. If the audit write fails, the command is denied (`AUDIT_UNAVAILABLE`) and safe-state + latch follow. | Failing-audit fault injection; ordering assertions on sim call log vs audit |
| **INV-3** | **Default deny.** A command is allowed only if an explicit rule allows that device + op (+ channel/relay/action/id) and every check passes. Unknown device, op, channel, relay, action or CAN id → deny. | Property tests over random commands and policies |
| **INV-4** | **Deny, never clamp.** A driver receives exactly the validated requested values, or nothing. No code path rounds, clips or substitutes values to fit limits. | Property test: out-of-range → deny and sim device unchanged; in-range → device value equals the requested value (within instrument resolution) |
| **INV-5** | **Approval integrity.** No MCP tool can approve, deny, reset a latch, change mode or reload policy. Approvals come only from human admin principals who are not the requester. They are single-use, bound to the exact request or plan hash, expire, and are re-evaluated against current policy and state at use. | Contract test on the tool list; unit + integration tests for each rule |
| **INV-6** | **Safe-state triggers.** Safe-state is executed on: boot, shutdown/stdio EOF, lease expiry while the session holds the control lock and the bench is energized, run deadline, unrecoverable driver fault, audit unavailable, monitor violation (if enabled), manual admin, manual agent, session end with `safe_state:true`, and normal run end. | Integration tests per trigger with timing assertions |
| **INV-7** | **Latch.** After a latching trigger, every actuation is denied (`LATCHED`) until an admin reset. Reads remain available. | Integration tests |
| **INV-8** | **Safe-state is privileged and constrained.** Safe-state steps bypass policy and are never blocked by audit failure. They preempt queued device jobs (priority 0) and contain only de-energizing ops validated at load time. | Config validation tests; fault-injection tests (audit down, queue full) |
| **INV-9** | **Limits within ratings and hardware-backed.** Policy limits never exceed profile ratings (load error). For PSU channels with `native_protection: required`, OVP (and OCP if supported) are programmed, switched on and read back (level and on/off state, ADR-0039) before the first actuation, and re-verified after errors. On failure the device is disabled. | Config tests; sim and pyvisa-sim tests including read-back mismatch and protection switched off |
| **INV-10** | **Unknown is unsafe.** Unknown state values make interlock and `max_step` checks fail (deny with `UNKNOWN_STATE`), except for de-energizing commands. | Unit + property tests |
| **INV-11** | **No agent-controlled execution.** No shell is ever invoked. Only declared actions run, as argv lists with typed, validated params. File params are confined to allowed directories; artifact paths are confined to the data dir. | Security tests: injection strings, traversal (`../`, absolute paths, symlinks) |
| **INV-12** | **Plans are bounded and re-checked.** Plans are statically expanded and fully preflighted before start. Every step is still submitted through the executor (INV-1) at execution time. | Unit + integration tests (policy changed between preflight and execution → step denied) |
| **INV-13** | **Exclusive control.** At most one control-lock holder exists. Actuation from any other session or run is denied (`LOCKED_BY_OTHER`). | Concurrency tests with two principals |
| **INV-14** | **No secrets leak.** Tokens and secrets never appear in audit records, logs, tool outputs, reports or error messages. | Tests grepping all outputs in an e2e run for token values |

---

## 2. Functional requirements

### 2.1 Configuration (CFG)

| ID | Pri | Requirement | Acceptance criteria | Phase |
|---|---|---|---|---|
| CFG-1 | MUST | Load `Bench`, `DeviceProfile`, `Policy` and `Plan` YAML documents into pydantic v2 models per `POLICY_SPEC.md`; unknown fields rejected; `kind`/`version` checked | Valid examples load; each invalid fixture fails with the expected error | P1 |
| CFG-2 | MUST | Validation errors report file, YAML path and a fix hint | Error message snapshot tests for ≥ 10 common mistakes | P1 |
| CFG-3 | MUST | Cross-validation rules of `POLICY_SPEC.md` §9 | One failing fixture per rule | P1 |
| CFG-4 | MUST | Duration parser (`250ms`, `2s`, `1h30m`), CAN id normalisation (hex int/string), CAN data parsing (hex string/list, `??` wildcards in patterns) | Unit tests incl. invalid inputs | P1 |
| CFG-5 | MUST | JSON Schema export of all four kinds into `schemas/`; CI fails if the committed schemas are stale | `benchwarden schema export --check` exit code | P1 |
| CFG-6 | SHOULD | Line/column numbers in validation errors | Snapshot tests show `file:line:col` | P1 |
| CFG-7 | MUST | Canonical document hashes (sha256 of canonical JSON after defaults) | Same content with different formatting → same hash | P1 |
| CFG-8 | MUST | Policy reload via admin API: validate → atomic swap → audit `policy_change` (old/new hash); invalid policy is rejected and the old one is kept | Integration test | P6 |
| CFG-9 | MUST | YAML 1.1 boolean pitfall warning (unquoted `on/off/yes/no` in string-typed positions) | Unit test | P1 |
| CFG-10 | MUST | Packaged device profiles `sim_psu_30v5a` and `generic_scpi_psu` (seeds in `examples/profiles/`), plus `rigol_dp832` (unverified). Model-specific profiles are added only with a programming-manual reference and stay `verified: false` until the hardware protocol (TEST_PLAN §7) passes. Never invent vendor commands. | Profiles load; `verified` flag shown in `bench_describe` | P4 |

### 2.2 Policy engine (POL)

| ID | Pri | Requirement | Acceptance criteria | Phase |
|---|---|---|---|---|
| POL-1 | MUST | Pure function `evaluate(...) -> Decision`: no I/O, no globals, deterministic | Same inputs → equal outputs (property test); module imports checked | P2 |
| POL-2 | MUST | Evaluation order and reason codes per ARCHITECTURE §7 / §15 | Table-driven tests: one case per step and code | P2 |
| POL-3 | MUST | Inclusive min/max limits; out of range → `LIMIT_EXCEEDED` with `requested` and the limit in details; never clamped (INV-4) | Property tests | P2 |
| POL-4 | MUST | `max_step` enforced only while the channel output is on; unknown value or unknown output → `UNKNOWN_STATE` | Unit tests incl. output-off case | P2 |
| POL-5 | MUST | Token-bucket rate limits per (principal, device, op) with injectable clock; check/preflight do not consume | Fake-clock tests incl. refill | P2 |
| POL-6 | MUST | Interlocks `forbid`/`require` with three-valued logic on the projected state; de-energizing commands exempt | Truth-table tests; property: no allowed command sequence reaches a state violating a `forbid` interlock | P2 |
| POL-7 | MUST | Modes `observe`/`assisted`/`autonomous` per POLICY_SPEC §7.3 | Property: observe never allows actuation or `run.start` | P2 |
| POL-8 | MUST | `approval: always` → `approval_required` unless a valid approval is supplied; `APPROVAL_INVALID` for bad references | Unit tests | P2 |
| POL-9 | MUST | Time windows with timezone, midnight wrap, `24:00`, DST rules per POLICY_SPEC §6.4 | Fake-clock tests incl. DST transitions (Europe/Berlin) | P2 |
| POL-10 | MUST | CAN rules: id ranges, extended/fd flags, `max_dlc`, `payload_rules` (first match by id + data prefix), periodic `min_period_ms`, `max_tasks` | Unit tests | P2 |
| POL-11 | MUST | Action rules: per-action allow/approval/unattended; param validation per declared action schema | Unit tests | P2 |
| POL-12 | MUST | Roles per POLICY_SPEC §6.2; agent principals can never be admin | Unit tests | P2 |
| POL-13 | MUST | Unattended restrictions (`unattended: deny`) inside unattended runs | Unit tests | P2 |
| POL-14 | MUST | Each reason has `code`, one-sentence `message`, `rule_id` (dotted path into policy.yaml) and `details` | Snapshot tests of messages | P2 |
| POL-15 | MUST | Engine also supports `check` mode (for `policy_check`) and `preflight` mode (for plans) without side effects | Unit tests | P2 |
| POL-16 | SHOULD | Mutation testing on the policy package (mutmut) with ≥ 85% killed mutants | CI job (non-blocking) | P8 |

### 2.3 Audit (AUD)

| ID | Pri | Requirement | Acceptance criteria | Phase |
|---|---|---|---|---|
| AUD-1 | MUST | Append-only JSONL, hash-chained per ARCHITECTURE §9 (genesis, canonical JSON, sha256, monotonic `seq`, daily files with chain continuity) | Unit tests incl. day rollover with fake clock | P3 |
| AUD-2 | MUST | Write-ahead semantics for actuation (fsync before dispatch) and result records after; reads buffered (flush ≤ 1 s / 100 records) | Ordering tests; fsync is called (mock) | P3/P5 |
| AUD-3 | MUST | All record kinds of ARCHITECTURE §9 produced by the respective components | E2E test collects kinds | P5–P7 |
| AUD-4 | MUST | `benchwarden audit verify` detects modification, deletion, insertion and reordering; reports the first bad `seq`; exit code 0/1 | Tamper tests | P3 |
| AUD-5 | MUST | Writer failure raises `AuditUnavailable` (handled per INV-2) | Fault-injection test | P3/P5 |
| AUD-6 | MUST | Redaction of secret-like params (`token`, `password`, `secret`, `authorization`) | Unit test (INV-14) | P3 |
| AUD-7 | SHOULD | `benchwarden audit export --from --to --run --format json\|csv` | CLI test | P6 |
| AUD-8 | MUST | Lease renewals aggregated (≤ 1 record per session per minute) to bound audit size | Unit test | P5 |

### 2.4 Bench state model (STA)

| ID | Pri | Requirement | Acceptance criteria | Phase |
|---|---|---|---|---|
| STA-1 | MUST | `BenchState` with keys per POLICY_SPEC §5; each value has commanded/measured value, `unknown` flag and timestamp | Unit tests | P2 |
| STA-2 | MUST | `project(command)` returns the hypothetical next state without mutation | Unit tests | P2 |
| STA-3 | MUST | `energized()` per the PRD glossary definition | Unit tests | P2 |
| STA-4 | MUST | Driver errors mark the affected keys unknown; successful read-back clears unknown | Integration tests | P5 |

### 2.5 Drivers and simulator (DRV)

| ID | Pri | Requirement | Acceptance criteria | Phase |
|---|---|---|---|---|
| DRV-1 | MUST | Protocols `PowerSupply`, `RelayBoard`, `CanBus`, `SerialPort`, `ActionRunner` (sync methods with explicit timeouts) plus a capabilities declaration | Type-checked; all drivers conform (mypy) | P4 |
| DRV-2 | MUST | `DeviceWorker`: one thread per device, priority queue (0 safe-state, 1 normal), serial execution, per-job timeout, safe-state preemption of queued jobs | Concurrency tests; a hung job is bounded by its timeout | P4 |
| DRV-3 | MUST | Simulator per ARCHITECTURE §11: `sim.psu` (OVP/OCP emulation, load from ECU, `*IDN?`, read-back), `sim.relay`, `sim.can` (python-can virtual), `sim.ecu` (boot, heartbeat, diag, currents, seeded faults, firmware file), `sim.serial` (boot log), `sim.flasher` (real subprocess) | Behaviour tests per feature with fake clock where possible | P4 |
| DRV-4 | MUST | Simulator fault injection knobs controllable from tests: hang, timeout, wrong identity, OVP read-back mismatch, ECU no-boot/brown-out, CAN bus error | Each knob covered by a test | P4 |
| DRV-5 | MUST | `scpi.psu` driver (PyVISA) driven by profile templates incl. channel selection, read-back, OVP/OCP programming and trip query | Tests against pyvisa-sim definitions in `tests/fixtures/visa/` | P4 |
| DRV-6 | MUST | `can` driver (python-can 4.6.x): send, periodic (with auto-stop), receive with filters and bounded duration, trace writing (ASC MUST, BLF SHOULD) | Tests on the `virtual` interface | P4 |
| DRV-7 | MUST | Identity pinning (ARCHITECTURE §8.5) | Mismatch test → device disabled | P4/P5 |
| DRV-8 | MUST | Native protection programming and verification (ARCHITECTURE §8.6) | Sim + pyvisa-sim tests incl. failures | P4/P5 |
| DRV-9 | MUST | Driver error taxonomy mapping (`DRIVER_TIMEOUT`, `DRIVER_IO_ERROR`, `DRIVER_PROTOCOL_ERROR`, `DEVICE_FAULT`) | Unit tests | P4 |
| DRV-10 | MUST | Declared action runner (INV-11): argv only, placeholders as whole elements, executable allowlist, cwd confinement, env allowlist, timeout + kill, bounded output artifact | Security tests | P4 |
| DRV-11 | SHOULD | `serial` driver (pyserial) | Loopback test with a pyserial `loop://` URL | P4 |
| DRV-12 | SHOULD | `modbus.relay` driver (pymodbus) | Test against a pymodbus simulator/server in-process | P4 |
| DRV-13 | SHOULD | DBC decoding for `can.read` (BenchWarden's own bounded DBC parser in `benchwarden.analysis`, ADR-0024; checked against cantools in tests) | Unit test with a tiny DBC | P7 |
| DRV-14 | SHOULD | Multimeter: device type `dmm` with declared test points, `Multimeter` protocol, `sim.dmm`, `dmm.measure` through the executor with point-level policy rules, plan saves (`<id>.value`) and the `dmm_measure` tool; the simulated SN-B board `sim.sensor_node` (ADR-0025) | Unit, integration (reference plan on the simulator) and contract tests | post-P8 |
| DRV-15 | SHOULD | Emulated firmware on the simulated board (ADR-0029): `sim.sensor_node` `firmware:` wiring starts an ESP32 emulator (Espressif QEMU, esp-emu) running a real flash image with the board's power and kills it with it; the firmware's UART0 is relayed to the bench's console; argv list only, PATH-only environment, output to `emulator.log`; a missing emulator or image leaves the board silent, never raises; `validate` checks the image, `doctor` the executable | `tests/unit/drivers/test_sim_firmware.py` (stand-in emulator), `tests/e2e/test_board.py` (`emulator` marker, real QEMU) | post-P8 |

### 2.6 Executor and safety runtime (EXE)

| ID | Pri | Requirement | Acceptance criteria | Phase |
|---|---|---|---|---|
| EXE-1 | MUST | `Executor.submit` implements the pipeline of ARCHITECTURE §6 (validate → gates → policy → approval handling → WAL audit → dispatch → state update → result audit) | Integration tests per branch | P5 |
| EXE-2 | MUST | `SafeStateController`: ordered steps, per-step timeout and retries, read-back confirmation, priority-0 dispatch, cancels running plan steps, idempotent/re-entrant | Integration tests incl. failing step | P5 |
| EXE-3 | MUST | Safety state machine and latch semantics (ARCHITECTURE §8.1) incl. `SAFE_STATE_FAILED`, admin reset (`--force`) and latch persistence across restarts (ADR-0012) | State-machine tests; restart test: latched → restart → still `LATCHED` after safe-on-boot | P5 |
| EXE-4 | MUST | Safe-on-boot before accepting any command; failure → latched | Test: sim PSU starts with output on → after startup output off | P5 |
| EXE-5 | MUST | Graceful shutdown on SIGINT/SIGTERM/Ctrl+C/stdio EOF → safe-state → audit flush → exit | Subprocess test (POSIX; Windows CI best-effort) | P5/P6 |
| EXE-6 | MUST | Unrecoverable fault detection: `DEVICE_FAULT` or N consecutive timeouts or I/O errors (default 3; ADR-0022) → safe-state + latch | Fault-injection test | P5 |
| EXE-7 | SHOULD | Measurement monitor (ARCHITECTURE §8.7) | Test: sim PSU front-panel change to 20 V → safe-state + latch | P5 |
| EXE-8 | SHOULD | systemd `sd_notify` READY/WATCHDOG support (no-op when not under systemd) | Unit test with a mocked notify socket | P8 |
| EXE-9 | MUST | Admin operations: reset, manual safe-state, mode change, force lock release, abort any run, each audited with the admin principal | Integration tests | P5/P6 |

### 2.7 Sessions, leases and control lock (SES)

| ID | Pri | Requirement | Acceptance criteria | Phase |
|---|---|---|---|---|
| SES-1 | MUST | Principal resolution: stdio from `--principal`; HTTP from bearer token; unknown/invalid → rejected | Tests | P5/P6 |
| SES-2 | MUST | One interactive session per principal; created on first call; renewed by every tool call and `session_heartbeat` | Unit tests with fake clock | P5 |
| SES-3 | MUST | Lease watchdog in a dedicated OS thread, 100 ms tick, monotonic clock; detection ≤ 1 s after TTL even if the event loop is blocked | Test blocks the loop deliberately and asserts safe-state still starts | P5 |
| SES-4 | MUST | Lease expiry behaviour per ARCHITECTURE §8.3 (safe-state only if lock holder and energized; release lock; close session) | Integration tests for both branches | P5 |
| SES-5 | MUST | Stdio EOF = immediate lease expiry | Subprocess test | P6 |
| SES-6 | MUST | Control lock: auto-acquire on first actuation, exclusive (INV-13), transfer to run, release on `session_release`, lease expiry, run end, admin force | Concurrency tests | P5 |
| SES-7 | MUST | `session_release(safe_state)` → non-latching safe-state when requested | Test | P6 |

### 2.8 Approvals (APR)

| ID | Pri | Requirement | Acceptance criteria | Phase |
|---|---|---|---|---|
| APR-1 | MUST | Approval objects (ARCHITECTURE §5) persisted in SQLite; ids `apr_` + 8 hex; human-readable summary (what, which device, key params, requester, plan step count for plans) | Unit tests | P5 |
| APR-2 | MUST | Approve/deny only via admin API by a human admin who is not the requester (INV-5) | Tests incl. attempted self-approval | P5/P6 |
| APR-3 | MUST | Command approvals: bound to request hash and principal, single-use (marked used before dispatch), TTL `approvals.command_ttl`, re-evaluated at use | Tests for each failure mode → `APPROVAL_INVALID` | P5 |
| APR-4 | MUST | Plan approvals: bound to plan hash + unattended + deadline; pending run auto-starts after approval and re-preflight; expires to `rejected` after `plan_ttl` | Integration test | P7 |
| APR-5 | MUST | CLI `approvals list/show/approve/deny [--note]` | CLI tests | P6 |
| APR-6 | SHOULD | Webhook `Notifier` (JSON POST) for `approval_requested`, `safe_state`, `latched`, `safe_state_failed`, `run_finished`; URL in `bench.yaml` `notifications.webhook_url`; failures never block safety | Test with a local HTTP server | P6 |
| APR-7 | SHOULD | Minimal web UI at `/admin/ui` (pending approvals with approve/deny, status, latch reset) protected by the admin token | Starlette TestClient test | P6 |

### 2.9 MCP server (MCP)

| ID | Pri | Requirement | Acceptance criteria | Phase |
|---|---|---|---|---|
| MCP-1 | MUST | Built on `mcp>=2.2,<3` with `MCPServer`; stdio and Streamable HTTP transports | Both transports pass the e2e suite | P6 |
| MCP-2 | MUST | All 32 tools of `MCP_INTERFACE.md` with exact names, params, defaults and output fields | Contract snapshot test | P6/P7 |
| MCP-3 | MUST | Tool annotations per MCP_INTERFACE §1.3 | Contract test | P6 |
| MCP-4 | MUST | Result envelope; denials and approval-required as `isError: true` tool results with structured reasons; text line formats per §1.2 | Tests | P6 |
| MCP-5 | MUST | Output bounding (`max_tool_output_bytes`), pagination cursors, explicit `truncated` | Tests with large CAN reads and artifacts | P6 |
| MCP-6 | MUST | Thin adapters: tool functions only call `services.*` (enforced by import-linter: `mcp_server` cannot import `core.executor`, `drivers`) | Contract | P6 |
| MCP-7 | MUST | Resources and prompts per MCP_INTERFACE §4–5 | Tests via the MCP client | P6/P7 |
| MCP-8 | MUST | HTTP security: bearer auth middleware before MCP; admin tokens rejected on `/mcp`; default bind 127.0.0.1; non-loopback bind requires TLS cert/key or `--insecure-lan` (warning + audit) | Tests | P6 |
| MCP-9 | MUST | `device_text` marking for untrusted text; descriptions per MCP_INTERFACE §3 | Contract test checks descriptions contain required sentences | P6 |
| MCP-10 | COULD | MCP Tasks extension for runs | — | v0.2 |
| MCP-11 | MUST | E2E tests use the SDK `Client` against stdio and HTTP servers to drive the simulator bench | CI | P6 |

### 2.10 Plans and runs (RUN)

| ID | Pri | Requirement | Acceptance criteria | Phase |
|---|---|---|---|---|
| RUN-1 | MUST | Plan parsing/validation per POLICY_SPEC §8; `plan_validate` output per MCP_INTERFACE | Unit tests | P7 |
| RUN-2 | MUST | Static expansion (matrix × repeat), placeholder substitution, size limits | Unit tests | P7 |
| RUN-3 | MUST | Preflight with projected-state walk from the safe state; per-step decisions; approvals needed; estimated duration | Unit + integration tests | P7 |
| RUN-4 | MUST | Runner: control-lock acquisition, setup → cases → teardown → safe-state (`run_end`); every step via executor; per-step timeouts | Integration tests | P7 |
| RUN-5 | MUST | Deadline enforcement by the watchdog thread; bounded teardown; latch; status `deadline_exceeded` | Fake-clock/integration test | P7 |
| RUN-6 | MUST | `on_failure` retry + recover; `flaky` classification; `on_infrastructure_error` abort/continue | Tests using sim brown-out faults | P7 |
| RUN-7 | MUST | Observation steps: `wait`, `psu.measure` (`save_as`), `can.expect`, `can.expect_absent`, `serial.expect`, `assert` | Unit + sim tests | P7 |
| RUN-8 | MUST | Captures: CAN trace per case instance (ASC MUST, BLF SHOULD) and PSU sampling CSV; artifacts with sha256 | Integration test checks files and hashes | P7 |
| RUN-9 | MUST | Deterministic classification and failure signatures (ARCHITECTURE §10.4) | Unit tests | P7 |
| RUN-10 | MUST | Persistence of runs/cases/steps in SQLite; runs found `running` at startup → `error` (`daemon_restart`) after safe-on-boot | Restart test | P7 |
| RUN-11 | MUST | Time-window check at start; optional `cap_deadline_to_window_end` | Fake-clock tests | P7 |
| RUN-12 | MUST | `run_status` progress and ETA; `run_list`; `run_abort` with ownership rule | Tests | P7 |
| RUN-13 | SHOULD | `run_compare` (new/fixed/still failing/new flaky, DUT metadata diff) | Unit tests | P7 |
| RUN-14 | MUST | Unattended runs never wait for human input mid-run; anything needing approval must be covered by the plan approval, otherwise preflight rejects | Test | P7 |

### 2.11 Reports and stats (RPT)

| ID | Pri | Requirement | Acceptance criteria | Phase |
|---|---|---|---|---|
| RPT-1 | MUST | Report JSON (canonical) + Markdown + HTML (Jinja2) in the run directory; regenerate with `benchwarden report <run_id>` | Golden-file tests (normalised timestamps) | P7 |
| RPT-2 | MUST | Report contents: header (bench, plan, DUT metadata, start/end, duration, status); counts; per-case table; failure groups with evidence; artifacts with sha256; timeline of safety events; **safety statistics** (actions requested/allowed/denied by code, approvals, safe-states, limit violations reaching hardware = must be 0); config/policy hashes; audit seq range + chain head hash | Golden test | P7 |
| RPT-3 | SHOULD | `benchwarden stats [--week]`: run hours, unattended hours, nights/weekends used, runs completed, denials by code | Unit tests on fixture DB | P7 |
| RPT-4 | MUST | CAN trace summary (`can_trace_summary`) per MCP_INTERFACE | Unit tests on generated traces | P7 |

### 2.12 CLI (CLI)

| ID | Pri | Requirement | Acceptance criteria | Phase |
|---|---|---|---|---|
| CLI-1 | MUST | Commands: `init`, `validate`, `schema export`, `serve`, `demo`, `status`, `doctor`, `approvals {list,show,approve,deny}`, `reset [--force]`, `safe-state`, `mode set`, `policy {check,reload}` (`policy check` works offline against the safe-state projection), `lock release`, `token {create,list,revoke}`, `audit {verify,export,tail}`, `runs {list,show,abort}`, `report`, `stats`. Global options `--data-dir`, `--json`, `--token` | CLI tests (Typer `CliRunner`) | P1–P8 |
| CLI-2 | MUST | `benchwarden init <dir> --template sim\|scpi-can` scaffolds bench.yaml, policy.yaml (**mode: observe** by default for non-sim templates), `plans/`, `firmware/`, `.gitignore` (data dir) | Test: init → validate passes | P1 |
| CLI-3 | MUST | `benchwarden doctor`: Python/deps/extras, driver availability, device reachability, identity, native-protection capability, file permissions; **read-only** (no actuation) | Test on sim bench | P4/P6 |
| CLI-4 | MUST | `benchwarden demo`: starts an HTTP server on a temp data dir with the sim bench, runs the scripted scenario of `DEMO.md` via the MCP client, auto-approves through the admin API as a demo human admin, prints the report path. No LLM required. | E2E test in CI | P8 |
| CLI-5 | MUST | Exit codes per ARCHITECTURE §13; `--json` output for every command | Tests | P1–P8 |
| CLI-6 | MUST | Startup banner and README carry the regulatory disclaimer (PRD §15) | Test checks banner text | P6 |

### 2.13 Security (SEC)

| ID | Pri | Requirement | Acceptance criteria | Phase |
|---|---|---|---|---|
| SEC-1 | MUST | Tokens: 256-bit random, shown once at creation, stored as salted sha256 (or scrypt) in `state.db`; revocable | Unit tests | P6 |
| SEC-2 | MUST | Secrets files (`admin.token`) with mode 0600 on POSIX; Windows best-effort ACL + documentation | Test (POSIX) | P6 |
| SEC-3 | MUST | Path confinement for artifacts, plan files and action file params (resolve, reject escapes and symlinks pointing outside) | Security tests | P4/P6/P7 |
| SEC-4 | MUST | Input size limits: plan YAML ≤ 256 KiB; regex ≤ 200 chars; CAN data ≤ 64 bytes; serial write ≤ 4 KiB | Tests | P6/P7 |
| SEC-5 | MUST | No telemetry or network calls except configured instruments and webhooks | Code review checklist + test that the sim e2e makes no external connections | P8 |
| SEC-6 | MUST | CI: `pip-audit` (fail on known vulns with fix available), CycloneDX SBOM generated for releases | CI config | P0/P8 |
| SEC-7 | MUST | `SECURITY.md` with a vulnerability disclosure process (CRA-ready) | File exists | P0 |
| SEC-8 | MUST | Threat model document `docs/THREAT_MODEL.md` (expanding ARCHITECTURE §16) | Doc review | P8 |

### 2.14 Documentation (DOC)

| ID | Pri | Requirement | Acceptance criteria | Phase |
|---|---|---|---|---|
| DOC-1 | MUST | README: positioning, 5-minute quickstart (demo + Claude Code via `claude mcp add`), safety model, limitations, disclaimer | Quickstart executed verbatim in CI (except the Claude Code step) | P8 |
| DOC-2 | MUST | References: bench/policy/plan (from schemas + POLICY_SPEC), MCP tool reference generated from the tool registry, CLI reference | Generated docs are up to date (CI check) | P8 |
| DOC-3 | MUST | `LICENSE` (Apache-2.0), `NOTICE`, `CHANGELOG.md`, `CONTRIBUTING.md` (DCO sign-off), `CODE_OF_CONDUCT.md`, `SECURITY.md` | Files exist | P0 |
| DOC-4 | MUST | ADRs in `docs/adr/` for ARCHITECTURE §21 decisions + any new significant decision | Files exist | P0–P8 |
| DOC-5 | MUST | The maintainers' build log (`docs/STATUS.md`, internal) kept current: phase checklist + requirement status (MUST/SHOULD done/pending) + known issues | Updated each phase | P0–P8 |
| DOC-6 | SHOULD | Hardware guide: connecting a real SCPI PSU and SocketCAN/Vector/PEAK interface; writing a device profile; systemd/Windows service | Doc review | P8 |

---

## 3. Non-functional requirements

| ID | Pri | Requirement | Acceptance criteria |
|---|---|---|---|
| NFR-PERF-1 | MUST | Policy decision p99 ≤ 5 ms (pure evaluation, typical lab PC) | Benchmark test over 10k random commands (CI uses a relaxed threshold ×3) |
| NFR-PERF-2 | MUST | Executor overhead for actuation (excluding the driver) p99 ≤ 25 ms incl. fsync on SSD | Benchmark test (informational on CI) |
| NFR-PERF-3 | MUST | Lease expiry → safe-state start ≤ 1 s; sim bench safe-state complete ≤ 2 s | Integration timing tests |
| NFR-PERF-4 | SHOULD | Plan wait accuracy ±20 ms (best-effort, documented as non-real-time) | Measurement test (informational) |
| NFR-REL-1 | MUST | 12-hour simulator soak with random agent actions and fault injection: zero invariant violations, RSS growth < 50 MB | Manual/nightly job; result recorded in the build log before release |
| NFR-REL-2 | MUST | Server crash/kill → restart → safe-on-boot → in-flight runs marked `error` | Integration test |
| NFR-PORT-1 | MUST | Linux (Ubuntu 22.04/24.04) and Windows 10/11; Python 3.11–3.13; macOS for development (sim only) | CI matrix ubuntu + windows × 3.11/3.12/3.13 |
| NFR-USE-1 | MUST | New user: `pip install` → first denied command in Claude Code on the sim bench ≤ 5 minutes following README | Manual test recorded in the build log |
| NFR-USE-2 | MUST | Every denial is understandable without reading code: code + one-sentence message + rule_id + requested/limit values | Snapshot tests |
| NFR-MAINT-1 | MUST | `ruff check`, `ruff format --check`, `mypy --strict src/` clean | CI |
| NFR-MAINT-2 | MUST | Coverage: overall ≥ 85% line; `core/policy`, `core/executor.py`, `core/safety.py`, `core/audit.py`, `core/sessions.py`, `core/approvals.py` ≥ 95% branch | CI gates |
| NFR-MAINT-3 | MUST | import-linter contracts (ARCHITECTURE §4) pass | CI |
| NFR-COMP-1 | MUST | Apache-2.0; all dependencies license-compatible (no GPL in core) | `pip-licenses` check in CI |
| NFR-LLM-1 | MUST | Tool descriptions ≤ 600 chars; outputs structured, bounded and deterministic in field order | Contract tests |
| NFR-OBS-1 | MUST | Structured JSON logs to stderr (stdio mode must never write logs to stdout) with levels; `--log-level` | Test: stdio transport output contains only JSON-RPC |
| NFR-OBS-2 | COULD | Prometheus `/admin/metrics` | — |

---

## 4. Release Definition of Done (v0.1.0)

1. All **MUST** requirements implemented and their tests green on the CI matrix.
2. Every invariant INV-1…INV-14 has unit + property/integration tests; none skipped.
3. `benchwarden demo` passes in CI and produces a report whose safety stats show 0 limit violations reaching hardware.
4. 12-hour soak (NFR-REL-1) and quickstart timing (NFR-USE-1) recorded in the build log.
5. `schemas/` and generated references up to date; CHANGELOG written; version `0.1.0` tagged.
6. Wheel and sdist build; SBOM generated; **publishing to PyPI only after explicit owner approval**.

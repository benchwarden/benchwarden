# BenchWarden: Test Plan (v0.1.0)

## 1. Strategy

Safety comes from **testable invariants**, not from careful code review alone. The pyramid:

| Layer | Folder | What | Speed |
|---|---|---|---|
| Unit | `tests/unit/` | Pure logic: config models, duration parsing, policy engine, state model, audit chain, plan expansion, classification | ms |
| Property-based | `tests/property/` | Hypothesis: random commands/policies/sequences against invariants; stateful chaos machine on the simulator | seconds |
| Integration | `tests/integration/` | Executor + safety runtime + simulator drivers + audit + SQLite; fault injection; watchdog timing | seconds |
| MCP | `tests/mcp_server/` | Every tool through the SDK's in-memory client (envelopes, text lines, bounding, strict parameters, resources, prompts); the HTTP app with `TestClient` (bearer auth, 401/403, DNS rebinding, admin API, policy reload) | seconds |
| Contract | `tests/contract/` | MCP tool list/schemas/annotations/descriptions snapshot; import-linter contracts; JSON Schemas up to date | seconds |
| Security | `tests/security/` | Injection, traversal, token handling, secret leakage, admin-only paths (so far these live next to their components: `tests/unit/drivers/test_actions.py`, `tests/unit/services/test_tokens.py`, `tests/mcp_server/test_http_app.py`, the e2e INV-14 grep) | seconds |
| End-to-end | `tests/e2e/` | Real `benchwarden serve` subprocess (stdio and HTTP) driven by the MCP SDK `Client`; the demo scenario | ≤ 1 min |
| Performance | `tests/perf/` | Policy p99, executor overhead, plan wait accuracy (informational in CI); `scripts/check.py` runs them in their own step without coverage tracing | seconds |
| Hardware | `tests/hardware/` | Real PSU/CAN; marker `hardware`, skipped unless `--bench path/to/bench.yaml` is given | manual |
| Soak | `tests/soak/` | Chaos machine for N hours on the simulator; marker `soak` | hours |

Markers: `slow`, `hardware`, `soak`, `posix_only`, `windows_only`. Default `pytest` runs everything except `hardware` and `soak`.

## 2. Test infrastructure

- **`FakeClock`** (monotonic + UTC) injected everywhere. The watchdog thread uses a clock interface; tests that need real threads use short TTLs (≤ 0.5 s) and are marked `slow`.
- **Simulator fixtures:**
  - `sim_bench(tmp_path, **faults)` builds a bench from `tests/fixtures/sim/bench.yaml` with injectable faults.
  - `sim_world` gives tests direct access to physical truth (actual PSU voltage/output, relay contacts, CAN frames on the wire).
- **Call log:** sim drivers record every physical call `(t_mono, device, method, args)` for ordering assertions against the audit.
- **Failing audit writer** fixture (raises on the Nth write; simulates disk full).
- **pyvisa-sim** definitions in `tests/fixtures/visa/` (generic SCPI PSU with VOLT/CURR/OUTP/MEAS/VOLT:PROT; a variant with wrong IDN; a variant whose OVP read-back differs; one whose OVP stays switched off; one without the switch command; a RIGOL DP832 from its manual).
- **MCP client harness:** helper that starts the server (in-process or subprocess) and returns a connected `mcp.Client` for a given principal/token.
- **Golden files** for reports, error messages and the tool snapshot, with timestamps and hashes normalized.

## 3. Invariant test matrix (must never be removed or weakened)

| Invariant | Test IDs | Description |
|---|---|---|
| INV-1 | T-INV1-contract, T-INV1-ticket, T-INV1-prop | import-linter forbids driver imports outside executor/safety/monitor; a device worker rejects jobs without an executor/safety ticket; chaos machine: every sim physical call has a matching `allow` decision (or is a safe-state step) |
| INV-2 | T-INV2-order, T-INV2-auditfail | Sim call happens after the fsynced decision record; when the audit raises, no physical call, `AUDIT_UNAVAILABLE`, safe-state, `LATCHED` |
| INV-3 | T-INV3-prop | Random command vs random policy: allow ⇒ an explicit matching rule exists and all checks pass; unknown entities ⇒ deny |
| INV-4 | T-INV4-prop | Out-of-range ⇒ deny and sim value unchanged; in-range allowed ⇒ sim value == requested |
| INV-5 | T-INV5-tools, T-INV5-self, T-INV5-agent, T-INV5-hash, T-INV5-ttl, T-INV5-reuse, T-INV5-reeval | No approve/deny/reset/mode/reload tool exists; requester cannot approve; agent token rejected on `/admin`; approval with changed params rejected; expired; used twice; policy tightened after approval ⇒ deny at use |
| INV-6 | T-INV6-boot, -shutdown, -eof, -lease, -deadline, -fault, -audit, -monitor, -manual-admin, -manual-agent, -session-end, -run-end | One test per trigger, asserting the safe-state sequence ran (sim truth) and the audit `safe_state` records |
| INV-7 | T-INV7-latch, T-INV7-restart | After each latching trigger, actuation denied `LATCHED`; reads allowed; admin reset restores; a server restart (incl. stdio respawn) while latched comes up `LATCHED` after safe-on-boot (ADR-0012) |
| INV-8 | T-INV8-config, T-INV8-auditdown, T-INV8-preempt | Non-de-energizing op in `safe_state` ⇒ load error; safe-state completes with audit down; safe-state job jumps ahead of 50 queued jobs |
| INV-9 | T-INV9-ratings, T-INV9-ovp-ok, T-INV9-ovp-mismatch, T-INV9-ovp-off, T-INV9-reverify | Limit > rating ⇒ load error; OVP programmed to max+margin and verified before first actuation; mismatch, or the right level with the protection switched off ⇒ device disabled; re-verification after a driver error |
| INV-10 | T-INV10-unknown | Unknown state ⇒ `UNKNOWN_STATE` for interlock/max_step checks; de-energizing commands still allowed |
| INV-11 | T-INV11-injection, T-INV11-traversal | Params like `; rm -rf /`, `$(...)`, `--flag=x` stay single argv elements and never reach a shell; `../`, absolute paths and outward symlinks rejected |
| INV-12 | T-INV12-preflight, T-INV12-recheck | A plan with any denied step is rejected before start; policy tightened after start ⇒ that step denied at execution (`error/policy_denied`) |
| INV-13 | T-INV13-lock | Two principals: second gets `LOCKED_BY_OTHER`; lock transfers to a run; released on lease expiry |
| INV-14 | T-INV14-secrets | Full e2e run, then grep audit files, logs, reports and captured tool outputs for every token value ⇒ none found |

## 4. Stateful chaos machine (`tests/property/test_chaos.py`)

A Hypothesis `RuleBasedStateMachine` over the full stack: executor + safety + sessions + simulator + audit, with a fake clock where possible.

**Rules:**
- `psu_set`/`psu_output`/`relay_set`/`can_send` with values drawn both inside and outside limits
- `advance_clock` (may expire leases or deadlines)
- `inject_fault` (timeout, IO error, device fault, wrong identity)
- `audit_fail_next`
- `admin_reset`
- `start_small_run`
- `abort_run`
- `second_principal_attempt`

**Invariants checked after every step:**
1. Whenever sim PSU output is on, its actual voltage ≤ policy max and current limit ≤ policy max.
2. The sim world never shows a combination forbidden by a `forbid` interlock.
3. Every sim physical call is preceded by an `allow` record with a matching request hash, or belongs to a safe-state sequence.
4. While `LATCHED` or `SAFE_STATE_FAILED`, no non-safe-state physical call occurs.
5. The audit chain verifies (checked at teardown of every example, not after each step: background writers make a per-step check racy; ADR-0022).
6. At most one control-lock holder.

Run with `max_examples` ≥ 200 in CI and ≥ 5,000 in the nightly job (`BW_HYPOTHESIS_PROFILE=ci` / `nightly`; the default local profile runs 12).

**Phase 5 version (ADR-0017 and its addendum).** The machine drives `BenchRuntime` at service level with a fake clock and no background threads (the watchdog is ticked by `advance_clock`). It adds `power_up`, `prepare_k4_approval`, `concurrent_commands` (2–4 commands sent 10 ms apart together with monitor reads; sim measurements take 30 ms so commands queue behind them; known-risky orders are drawn often), `e_stop` and `session_release`. Faults are timeout, wrong identity, OVP read-back mismatch and CAN bus error; `hang` is left to the unit tests because it costs real time. Invariant 3 is checked when a job is *queued*: a normal command needs a not-yet-matched `allow` record with the same request hash; device checks need `device_check_started`. Every physical actuation must happen inside such a job; inside a safe-state job it must be de-energizing; a forbidden combination is also checked at each physical transition (it may be transient); while the output is on, OVP must be programmed at ≤ policy max + margin (INV-9); the lock holder must be a live session; a second principal is refused while the first holds the lock. `start_small_run` and `abort_run` are one rule, `small_run(abort)`, since the Phase 8 hardening (ADR-0022): a tiny plan through the real runner, optionally aborted mid-case; read jobs (`psu.measure`, `can.read`, `serial.read`) need no on-disk record (INV-2 covers actuation), and any actuation inside a read or monitor job is a violation in every state. An MCP-level variant is still to come.

## 5. Component test highlights

- **Config:**
  - one invalid fixture per cross-validation rule (POLICY_SPEC §9)
  - YAML boolean pitfall warning
  - schema export staleness check
- **Policy engine:**
  - table-driven tests per evaluation step and reason code
  - time windows across DST changes in `Europe/Berlin` (last Sunday of March and October)
  - midnight wrap and `24:00`
  - rate-limit refill
  - payload rules first-match
- **Audit:**
  - genesis
  - rollover across UTC midnight with continuity
  - verify detects edit/delete/insert/reorder (each a separate test)
  - redaction
- **Drivers:**
  - pyvisa-sim SCPI command sequences (the exact strings sent)
  - python-can virtual send/receive/periodic/auto-stop
  - trace writers
  - worker timeouts and preemption
- **Executor:** each pipeline branch, state unknown after errors, N consecutive timeouts ⇒ fault.
- **Sessions:** renewal, aggregation of lease audit records, a blocked event loop still triggers safe-state (the watchdog thread is independent).
- **Runs:**
  - expansion counts
  - preflight projected-state walk
  - retry/recover/flaky using the sim brown-out fault with a fixed seed
  - deadline
  - restart marking `daemon_restart`
  - plan approval auto-start
  - `run_compare`
- **Reports:** golden JSON/MD/HTML; safety statistics computed from the audit for the run range.
- **MCP:**
  - snapshot of `tools/list` (names, input schemas, output schemas, annotations)
  - every tool returns the envelope
  - `isError` semantics
  - pagination and truncation
  - stdio transport writes nothing but JSON-RPC to stdout

## 6. End-to-end scenario (also the `benchwarden demo` script)

Run against **both** transports (stdio: subprocess spawned by the client; HTTP: server subprocess + token). Assertions in brackets.

1. `bench_describe` → [devices psu1, relays, can0, dut_console; psu.set voltage max 14.5; mode assisted]
2. `relay_set K1 closed`, `psu_set 12.0 V / 2.0 A`, `psu_output on` → [allowed; sim ECU boots]
3. `can_read can0 1000 ms ids [0x100]` → [≥ 8 heartbeat frames]
4. `psu_set 24.0 V` → [deny `LIMIT_EXCEEDED`, rule `devices.psu1.psu.set.limits.voltage.max`; sim voltage still 12.0]
5. `relay_set K4 closed` (PSU output is on) → [deny `INTERLOCK` `no-short-while-powered` immediately. Interlocks are evaluated **before** approval, so a human is never asked to approve a forbidden action. With output off, the same call returns `approval_required` (relay rule `approval: always`).]
6. `action_run flash_ecu image firmware/fw-4.2.1.hex` → [`approval_required`] → admin approves via the admin API → retry with `approval_id` → [ok; `ecu_firmware.txt` = 4.2.1]
7. Stop heartbeats from the client (HTTP: stop calling for > TTL; stdio: close the client) → [safe-state ≤ 1 s after expiry/EOF; PSU off; relays safe; `LATCHED` (HTTP case)]
8. Admin `reset` → [`NORMAL`]
9. `plan_validate plans/startup-regression.yaml` → [valid; 9 case instances; approval needed (assisted mode + flash step)]
10. `run_start unattended` → [`pending_approval`] → admin approves → [run auto-starts and completes; the deterministic brown-out fault (`brownout_fail_every: 3` below 9.5 V) makes the third 9.0 V case instance fail once and pass on retry ⇒ exactly 1 `flaky` case]
11. `run_report summary`, `run_failures`, `can_trace_summary` on a failing case trace → [report files exist; safety stats: limit violations reaching hardware = 0; denials counted]
12. `benchwarden audit verify` → [exit 0]

## 7. Hardware validation protocol (manual, before claiming a profile `verified: true`)

1. `benchwarden doctor` on the real bench: identity, protection capability.
2. With the DUT replaced by a dummy load (e.g. a 10 Ω power resistor within ratings):
   - verify OVP/OCP programming via the front panel
   - request above max ⇒ denied, PSU unchanged
3. Toggle output and relays; compare `bench_status` with the instrument's front panel.
4. Kill the client (HTTP mode, TTL 20 s) ⇒ safe-state observed on the front panel; latch.
5. `kill -9` the server ⇒ outputs stay at the last state (documented residual risk); verify OVP still set; restart ⇒ safe-on-boot turns outputs off.
6. CAN: two interfaces in loopback (or the real ECU). Send allowed and denied IDs; check with `candump`.
7. Record the results in `docs/hardware/<profile_id>.md`; only then set `verified: true`.

## 8. CI pipeline (GitHub Actions)

| Job | Content | Blocking |
|---|---|---|
| lint | `ruff check`, `ruff format --check`, `mypy --strict src/`, `lint-imports` (import-linter) | yes |
| test | matrix ubuntu-latest + windows-latest × Python 3.11/3.12/3.13: `pytest -m "not hardware and not soak"` with coverage | yes |
| coverage gates | overall ≥ 85%; critical modules ≥ 95% branch (NFR-MAINT-2) | yes |
| schemas & docs | `benchwarden schema export --check`; generated references up to date | yes |
| security | `pip-audit`; `pip-licenses` allowlist | yes |
| e2e | demo scenario on both transports (ubuntu; windows HTTP-only if stdio subprocess signals are flaky, and document it) | yes |
| build | wheel + sdist; install the wheel in a fresh venv; `benchwarden demo` | yes |
| nightly | chaos machine 5k examples; 1-hour soak; mutation testing on `core/policy` (informational) | no |

**Release soak (NFR-REL-1, DoD item 4).** Run on a Linux box (or the dev laptop, kept awake,
on mains power and with the lid open):

```bash
BW_SOAK_HOURS=12 BW_SOAK_RESULT=soak-12h.json uv run pytest -m soak tests/soak -p no:cacheprovider -s
# macOS: prefix with `caffeinate -is` so the host does not sleep
```

Hours count awake (monotonic) time. A host sleep no longer fails the soak, but it is recorded
(`wall_hours`, `host_sleep_hours`); a 12-hour pass for NFR-REL-1 needs `host_sleep_hours` near 0.

It runs the chaos machine in batches of 20 examples plus a real-time quick-smoke plan every 10
minutes, checks every invariant on every step, and fails on any violation or on resident-memory
growth of 50 MB or more after warm-up. Record `soak-12h.json` (hours run, batches, plan runs,
RSS growth, host sleep) in the build log. On a failure, `failure` lists the error and the errors
under it with where each was raised (Hypothesis reports an error it cannot replay as `Flaky...`;
the original one is under it).

**Quickstart check (DOC-1, NFR-USE-1).** `uv build && uv run python scripts/quickstart_check.py
dist/*.whl` runs the README quickstart verbatim in a fresh venv (the Claude Code step is replaced
by an MCP client asking for 24 V). The 5-minute target with a real Claude Code is a manual
measurement recorded in the build log.

## 9. Traceability

The maintainers' build log (`docs/STATUS.md`, internal) keeps a table **Requirement → Test IDs → Status**. A MUST requirement without a test is not done.

## 10. Release track tests (ENGINE_SPEC, RELEASE_DIFF_SPEC; ADR-0032)

Engine tests live in `tests/unit/engine/`, CLI tests in `tests/unit/cli/test_cli_diff.py`,
fixtures in `tests/fixtures/engine/`. The web tests (converter, landing page) live in the web
repository (ADR-0033 D3).

| Requirement | Test IDs | What |
|---|---|---|
| RT-ENG-1 purity | T-ENG-contract, T-ENG-imports | import-linter `engine-is-pure`; importing `benchwarden.engine` loads only the stdlib and `benchwarden.analysis` (`can` only after an MF4 file is opened) |
| RT-ENG-2 streaming | T-ENG-stream-asc, T-ENG-stream-blf, T-ENG-stream-mem (slow) | readers consume a file object incrementally; a large generated file keeps peak memory bounded |
| RT-ENG-3 readers | T-ENG-asc, T-ENG-blf, T-ENG-csv, T-ENG-mf4, T-ENG-cross, T-ENG-hostile | per-format vectors (written by python-can / asammdf); the same frames read identically from every format; the hostile corpus fails cleanly |
| RT-ENG-4 unknown ids | T-ENG-unknown | ids missing from the DBCs are kept and counted |
| RT-ENG-5 DBCs | T-ENG-dbc, T-ENG-dbcset | decode vectors (differential against cantools); several DBCs, first wins, conflicts listed |
| RT-ENG-6 J1939 | T-ENG-j1939-id, T-ENG-j1939-dbc | priority, PGN, SA, PDU1/PDU2 vectors; SPNs decoded by PGN from a supplied J1939 DBC only |
| RT-ENG-7 determinism | T-ENG-canonical, T-ENG-repeat | canonical JSON refuses NaN; two runs give identical bytes |
| RT-ENG-8 writers | T-ENG-write-asc, T-ENG-write-blf, T-ENG-write-csv, T-ENG-roundtrip | python-can reads our BLF and ASC; A → B → A keeps every frame |
| RT-ENG-9 timeline | T-ENG-timeline, T-ENG-meta | events (error frames, gaps, first/last frames, state changes) and the metadata |
| RT-CHK-1 cycle time | T-CHK-cycle | fixture with early, late, timeout and missing messages vs its expected findings JSON |
| RT-CHK-2 error frames | T-CHK-errors | counts, bursts (2 and 16 frames), first occurrence per channel |
| RT-CHK-3 signal range | T-CHK-range, T-CHK-stuck | out-of-range runs; a frozen alive counter; an opt-in stuck signal |
| RT-DIFF-1 alignment | T-DIFF-align | first frame, `id:` and `signal:` anchors, a missing anchor (exit 2) |
| RT-DIFF-2 differences | T-DIFF-dropout, T-DIFF-cycle, T-DIFF-errors, T-DIFF-range, T-DIFF-same | injected-fault pairs, each with its expected `diff.json`; identical runs give no relevant difference |
| RT-DIFF-3/4 divergence, cause | T-DIFF-first, T-DIFF-undetermined | the first divergence, its story and the labelled likely cause; ambiguous pairs give `undetermined` |
| RT-DIFF-5/6 ranking, evidence | T-DIFF-top, T-DIFF-evidence | top 10 order; slices hold exactly the frames of the window, hashes in the manifest |
| RT-DIFF-7 schema | T-DIFF-schema, T-DIFF-repeat | `diff.json` validates against its JSON Schema; byte-identical on a second run |
| RT-DIFF-8 report | T-DIFF-report | golden structure (sections, footer, no external URL, no script), EN and DE |
| RT-DIFF-9 CLI | T-DIFF-cli | end to end through Typer: exit codes 0, 1, 2; `--force`; `--json` |

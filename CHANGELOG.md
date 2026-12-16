# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html). Until 1.0, the configuration
format and the MCP interface may change between minor versions, with an entry here.

## [Unreleased]

### Changed
- The public repository no longer carries the internal build log (`docs/STATUS.md`), and
  `docs/PRD.md` leaves out the business sections (ROI model, commercial targets and plans).

## [0.1.0rc3] - 2026-12-15

A safety fix for real power supplies, and a fix for the demo.

### Security
- **OVP/OCP is now verified as switched on, not only as set to the right level (ADR-0039).** Some
  supplies keep the level and the on/off state apart and start with the protection off (the RIGOL
  DP800 series, according to its manual). 0.1.0rc2 reported such a supply's OVP as
  verified while it was off. The policy limits were enforced all the same; the instrument's own
  backstop was missing. Until you upgrade, switch OVP on at the front panel and check it.

### Changed
- **Breaking, device profiles:** a profile with SCPI templates and `native_protection.ovp: true`
  needs `enable_ovp` and `get_ovp_enabled`, or `ovp_always_on: true` if the manual says that OVP
  cannot be switched off. The same holds for OCP. Other profiles no longer load.
- `generic_scpi_psu` sends `VOLT:PROT:STAT ON` and reads `VOLT:PROT:STAT?` (SCPI-99). A supply
  without that command is disabled with `native_protection: required`; write a profile for it.
- `benchwarden doctor` says when a supply's OVP or OCP is switched off.

### Added
- Device profile `rigol_dp832` (CH1 and CH2, with OVP and OCP), written from RIGOL's DP800
  programming guide and **not yet tested on an instrument** (`verified: false`). See
  `docs/hardware/rigol_dp832.md`.

### Fixed
- `benchwarden demo --out DIR` works with a relative folder. In 0.1.0rc2 the demo's server did not
  find its bench and policy files there; no `--out`, and an absolute one, were not affected.

## [0.1.0rc2] - 2026-12-14

The first public release: on PyPI, in the MCP Registry and at github.com/benchwarden/benchwarden.

### Added (bench console v2, ADR-0038)
- A new bench console at `/admin/ui`: Today, Bench, Live run, Boards, Findings, Report, Insights
  and Device models. The console itself ships with BenchWarden pilots and is not part of the
  open-source build; there, `/admin/ui` says so. Everything below is open source.
- The bench API v1 (`docs/ADMIN_API.md`, `api_version` "1.0"): `/bench`, `/overview`,
  `/insights`, `/audit`, `/events` (Server-Sent Events), board revisions, findings, finding
  decisions, the revision report (HTML, CSV, JSON), draft tickets and the sign-off.
- Board revisions (`revisions/<label>/`) with one stored test basis per revision, and
  `board run --revision LABEL`.
- Findings derived from job results (fail, near limit, flaky, not tested). Decisions bind to
  the verdict and the measured value.
- A two-person, tamper-evident sign-off (validated, then released by another named person) that
  freezes the report and the decisions with their SHA-256. A sign-off or a decision on a view
  that changed since it was read is refused.
- `/bench` says whether the real model is available and which variant a simulated SN-B board
  behaves as. A stored job shows the documents it read and its test basis.
- Blocking admin routes (safe-state, reset, run report, audit, boards, jobs) run off the event
  loop that serves MCP.
- A manual browser check of every console view with the system Chrome (with the console).

### Fixed (board validator)
- A board job no longer hangs when the bench stops answering. The connection handshake and
  each bench call wait at most 60 s. Then the job stops with "The bench did not answer <tool>
  within 60 s." and exit code 4. First the job asks the bench to abort the run it started,
  so the run does not go on unwatched.
- The bearer checks of MCP and the admin API run on a worker thread. A slow token write in one
  request no longer holds up the other requests.

### Changed (release check)
- The APPROVAL REQUIRED text agents get over MCP reads "Ask a human to run: benchwarden approvals
  approve <id>, then call this tool again ..." (a comma where it had an em dash).
- Run, board and diff reports carry the full product disclaimer, word for word as in the README.
  The German diff report keeps its short text until a reviewed translation exists.
- `benchwarden init` writes a `.gitignore` that also ignores `.env`.
- `server.json` describes the package for the MCP Registry.

### Changed (release track, ADR-0032 and ADR-0033)
- The release trace diff is the first product: specs `docs/ENGINE_SPEC.md` and
  `docs/RELEASE_DIFF_SPEC.md`, tests in TEST_PLAN §10. The MCP-server and bench phases were
  paused from 23 to 27 Nov 2026 and resumed (ADR-0036); their code and tests stayed in the gate.
  ADR index: `docs/adr/README.md`.

### Added (engine core, M1)
- `benchwarden.engine`: streaming ASC, BLF, CSV and MF4 readers (MF4 with the new optional
  extra `mf4`, asammdf), several DBCs with J1939 PGN matching, J1939 identifier fields, the
  Timeline (one pass, compact columns, events), deterministic ASC, BLF and CSV writers and
  canonical JSON. `benchwarden.analysis` gained streaming entry points and the frame direction.
- `scripts/engine_bench.py` measures reader throughput and peak memory.

### Added (checks, M2)
- `benchwarden.engine.checks`: cycle time against `GenMsgCycleTime` (early, late, timeout,
  missing), error frames (count, bursts) and signal range (out of range, stuck counters, opt-in
  stuck signals). Remote frames are requests and take no part in timing.

### Added (release diff, M3)
- `benchwarden diff PASS FAIL --dbc FILE --out DIR [--anchor] [--lang en|de] [--force] [--json]`:
  what changed between a passing and a failing trace, the first divergence with a short story,
  the likely cause (labelled, with evidence, or "undetermined"), a self-contained HTML report,
  `diff.json` (schema v1) and ±10 s evidence slices. Exit codes 0, 1, 2.
- `benchwarden convert SOURCE TARGET [--dbc]`: BLF, ASC and CSV (MF4 read only).
- Example report: `docs/examples/release-diff/`.

### Fixed (safety review of the release track, M6)
- Hostile traces stay bounded: events are kept lazily (the earliest 100,000), more than 65,536
  distinct ids is an input error, CSV lines are bounded, evidence slices stream to files.
- The ASC and BLF writers refuse negative times and channels they can't store instead of
  changing them; `convert` exits 2 on any failure and writes through a private temporary file.
- The diff no longer crashes on ids that appear only as remote requests; non-finite signal
  values (hostile DBC scales) are dropped; MF4 frames are validated like every other reader's.

### Fixed (soak harness, NFR-REL-1)
- Soak run 3 failed after the host slept, not on a product fault: `Thread.join(timeout)` counts
  wall-clock time on macOS, so the chaos machine's 20 s wait for a small run gave up at once
  after a wake. The wait now counts awake (monotonic) time, and a run that really does not end
  fails with the stack of every thread.
- Starting `ps` for the memory reading is retried when it fails with EAGAIN right after a wake.
- `soak-result.json` now records `failure` (the error, the errors under it and where each was
  raised), `wall_hours` and `host_sleep_hours`.

### Added (boards in the console, ADR-0031)
- The admin console has a Boards area: import the SN-B example or register a board directory,
  start a validation on the bench this server runs, approve the plan inline (a real approval),
  follow the six steps live (test basis, guards, plan, wiring, run cases, results with
  hypotheses, report downloads) with the console log beside them. Admin API: `/admin/boards`,
  `/admin/boards/{id}/validate`, `/admin/boards/{id}/jobs/{job}`, `.../report`.
- The pipeline accepts an injected bench server (`board.server.BenchServer`), so the console
  runs it in-process against its own MCP endpoint with a per-job agent token.

### Fixed
- The emulated firmware's image and work directory are resolved to absolute paths: with a
  relative `--data-dir` the emulator could not open its flash image.

### Added (PDF datasheets and KiCad netlists for the board validator, ADR-0030)
- `benchwarden board run` reads PDF datasheets page by page (pypdf, in the `board` extra) and
  KiCad `.net` exports as parts and nets tables. Scanned PDFs are refused with an OCR hint;
  documents are bounded (1 MB each, 1.5 MB together, 400 PDF pages) with every cut visible.
- Credentials: when neither `ANTHROPIC_API_KEY` nor `./.env` has a key, the Anthropic SDK's
  own sources (`ANTHROPIC_AUTH_TOKEN`, an `ant auth login` profile) are used; the refusal names
  all three. Default model `claude-opus-5-5`.

### Added (real firmware in an ESP32 emulator, ADR-0029)
- `sim.sensor_node` `firmware:` wiring: Espressif's QEMU (or esp-emu) runs a real flash image
  as the board's microcontroller, started with the board's power, killed with it, UART0 relayed
  to the bench's console. `benchwarden validate` checks the image, `doctor` the emulator.
- `benchwarden board demo --firmware` and `examples/sensor-node-bench/bench-firmware.yaml`.
- `firmware/sn-b/`: the SN-B firmware (ESP-IDF); the merged 2 MB image ships gzipped with the
  example. docs/EMULATION.md explains the setup, the measurements and the limits.
- SN-B-REQ v3: REQ-FW-01 (`version` answers the 2.1.0 release). Plan setup waits for the boot
  line up to 3 s (an emulated boot takes about a second); REQ-BOOT-01 keeps its 500 ms.

### Added (the board validator in the core, ADR-0027)
- `benchwarden board run <board-dir> --bench --policy [--fake] [--auto-approve]`: the AI
  validation engineer (formerly the separate `bwvalidate` prototype). It reads the board's
  documents, plans the validation with Claude, checks the plan with deterministic guards, runs it
  through a local BenchWarden server and writes an HTML and Markdown report against the
  requirements. Needs the new `board` extra (`anthropic`) unless `--fake`.
- `benchwarden board demo`: the packaged SN-B example on the simulated bench with canned model
  answers; about 20 s, no hardware, no API key. The board copy stays in
  `./benchwarden-board-demo/` for editing and rerunning.
- Configuration: `ANTHROPIC_API_KEY` from the environment or `./.env` (`BENCHWARDEN_ENV_FILE`),
  `BENCHWARDEN_MODEL`, `BENCHWARDEN_EFFORT`.

### Fixed
- **Safety (ADR-0028):** two allowed actuations on one state key (for example `psu.output` off
  then on while K4 is open) could commit their results in thread order instead of device order;
  the earlier command's late commit then recorded the output as off and known while it was on,
  and a later approved `relay.set K4 closed` passed the interlock. Found by the chaos machine
  in the 12-hour soak of 2026-11-10 (one example in 15,260). Results now commit in dispatch
  order: the latest dispatched command on a key owns its value. Deterministic reproduction in
  `tests/unit/core/test_executor_races.py`.
- Trace Triage `signal_stats`: hundreds of values near ±1e308 of one sign made `math.fsum`
  overflow and the question fail with an exception; the mean is now finite (hostile input).
- The coverage gate (NFR-MAINT-2) is green again: 56 edge-case tests for the seven `analysis/`
  modules that had fallen below 95 % branch coverage (STATUS item 52).
- `tests/property/test_policy_props.py` (T-INV3-prop): the oracle now knows that a valid
  de-energizing command stays allowed on a disabled device (ADR-0017 D2, POLICY_SPEC §7), as
  the engine and the unit case `device_disabled_de_energizing_allowed` already did. Hypothesis
  found the gap on 2026-11-10 (`psu.output enabled=false` on disabled `psu1`); the engine was
  right, the test's expectation incomplete. No invariant was weakened.

### Changed
- `KICKOFF_PROMPT.md` and `START_HERE.md` (the AI build prompts) left the repository; the pricing
  hypotheses left `docs/PRD.md` §11. Commit author name normalised before the first push.
- `scripts/sync_design.py` no longer has a validator target (its copies live in the package now).
- `docs/STATUS.md` tracks DRV-14; the smoke test lists the `sim.dmm` and `sim.sensor_node`
  modules (both were missed on 2026-11-07).

### Added (one design master, ADR-0026)
- `scripts/sync_design.py` copies the design system (tokens, components, mark, favicon, fonts and
  the report layout) into Trace Triage, the website and the demo video, with a
  `design.lock.json` per target; `--check` reports stale or hand-edited copies.

### Added (multimeter and the SN-B example, ADR-0025)
- `dmm` device type with declared test `points`, and the read-only `dmm.measure` operation
  (`quantity: dc_voltage`). Policy `points` rule; unknown points are denied. Plans save the reading
  as `<id>.value` (or `save_as`). New MCP tool `dmm_measure` (32 tools now).
- `sim.sensor_node`: a simulated SN-B sensor board with realistic assembly faults (regulator and
  undervoltage lockout). `examples/sensor-node-bench/` with `plans/sn-b-validation.yaml`.

### Changed
- `policy_check` accepts `dmm.measure`. `bench_describe` lists meter points. Meter points can be
  connection endpoints.

### Added (Trace Triage, docs/tools/TRACE_TRIAGE.md)
- `benchwarden.analysis.analyze_failure(...)` answers "why did my test fail?" from a failing CAN
  trace, with an optional DBC, passing reference run, test log (JUnit XML or plain timestamped
  log) and failure time. It returns a `FailureReport` (`schemas/analysis/failure_report.schema.json`)
  with:
  - a verdict and up to 5 ranked likely causes (ECU reset, node silent, supply dip, signal out of
    range or stuck, missing messages, error bursts, differences from the passing run);
  - a timeline, decoded signal windows and the comparison with the passing run;
  - a deterministic bug-report draft.

  Standard library only, bounded, in the browser wheel and the nightly Pyodide check.
- `benchwarden.analysis.sample_inputs()`: a built-in brown-out case (failing and passing trace, DBC,
  JUnit log) for "Load a sample".
- Three built-in samples (`SAMPLES`, `sample_inputs(case)`: brownout, busoff, flash).
  `FailureReport.signals[].reference_points` carries the passing run for ghost lines (page only,
  never sent to the model). An `on_stage` progress hook reports the analysis steps. Causes about a
  whole message now get plots of that message's most telling signal.
- Ask your trace (TRACE_TRIAGE.md §7): `benchwarden.analysis.ask` with `AskSession` (one parse for the
  report and the questions), 10 bounded query tools (`TOOL_SPECS`, `schemas/analysis/ask_tools.json`),
  each with a result sent to the model of at most 8 KiB, and `suggested_questions`. File names never
  reach the model.

### Security
- MCP tool arguments are bounded (ids 128 characters, params objects 16 KiB, list sizes), request
  bodies are limited to 1 MiB (413), and the result envelope always fits `max_tool_output_bytes`
  (ADR-0024).
- A Host allow-list protects every HTTP listener, including `/admin` (421 `INVALID_HOST`).
- Agent text printed by the CLI has its control characters escaped. `audit export --format csv`
  neutralises cells that start with a spreadsheet formula character.
- Action `string` params refuse values starting with `-` unless the param sets
  `allow_leading_dash: true`. Validation warns about numeric argv params that allow negatives.
- Non-finite numbers are refused.
- The data directory and the audit files are owner-only on POSIX.
- Admin API responses carry `no-store` and `nosniff`.

### Fixed
- Shutdown reaches the safe state first: a running action is killed and the teardown is skipped.
  Before this, an in-flight flash could keep outputs on past systemd's stop timeout.
- A run abort kills a running action instead of waiting for it.
- A hung audit disk fails closed within 5 s (deny, safe-state, latch) instead of blocking
  commands indefinitely.
- A run without a deadline is bounded by `runs.max_duration`. The run-end safe-state always runs,
  also after a forced deadline pass.
- Pending approvals per principal are capped at 16 (`RATE_LIMITED` beyond).
- `benchwarden.analysis` is safe on hostile input:
  - its own bounded ASC/BLF readers and DBC parser (no hang, no decompression bomb);
  - per-channel statistics;
  - a corrected missing/late rule, checksum heuristic and bus-load estimate;
  - errors instead of "0 frames" for non-traces.
- A broken `IdRange` anchor in the generated MCP tool reference.

### Changed
- `benchwarden.analysis` imports only the standard library (python-can and cantools are no longer
  used by it). Outputs carry `schema_version: 1` and `omitted` counts, and `can_trace_summary`
  declares `schema_version`, `truncated` and `omitted` (MCP tool snapshot updated). JSON Schemas
  are in `schemas/analysis/`.
- MCP tool input schemas declare their size caps (`maxLength`, `maxItems`, `maxProperties`).
- Package metadata: license `Apache-2.0 AND OFL-1.1` (console fonts), `Development Status ::
  4 - Beta`, more keywords and classifiers.

### Added
- `scripts/build_analysis_wheel.py` (a standalone browser wheel of `benchwarden.analysis`) and
  `scripts/pyodide_check.mjs` (nightly Pyodide run of the golden and hostile corpora).
- GitHub issue forms, a PR template, dependabot, a DCO sign-off check, and `CITATION.cff`.
- Design system v0.1 in `docs/design/` (tokens, components, mark) with packaged copies kept in sync
  by a test (ADR-0023).
- Admin console at `/admin/ui` on the existing admin API:
  - overview, approvals (Approve once / Reject with a live expiry countdown), runs and tokens;
  - a non-dismissable latch banner with a typed reset confirmation;
  - dark and light themes;
  - self-hosted fonts (SIL OFL 1.1).
- `/admin/ui/static/{name}` serves the console's CSS, JS, fonts and mark from an allow-list.
- Approval rows from the admin API carry `request_hash`.
- CLI verdict words are coloured on a terminal; `NO_COLOR`, `TERM=dumb`, pipes and `--json`
  stay plain.

### Changed
- `report.html` follows the design system:
  - light only, A4 print;
  - glyph-and-word state badges that read in greyscale;
  - mono values, UTC times and short hashes.

  The JSON and Markdown reports are unchanged.
- The `/admin/ui` CSP no longer allows inline script or style (`default-src 'none'`).
- The tagline reads "inside physical limits the agent can't override through BenchWarden's MCP tools". That holds when the agent cannot run commands or edit files as the server's OS user, as the safety model explains.

## [0.1.0rc1] - 2026-10-06

First release candidate: the single-bench runtime, simulator, policy engine, safety runtime,
audit, MCP server (31 tools), admin API and CLI, overnight plans with reports, the trace analysis
package, the scripted demo and the documentation. Not yet tagged or published; see the release
blockers in `docs/STATUS.md`.

### Added
- Repository scaffold (Phase 0):
  - `pyproject.toml` (hatchling, src layout, version `0.1.0.dev0`) and `uv.lock`
  - ruff, mypy `--strict` and pytest configuration
  - import-linter contracts for the single-choke-point architecture
  - `scripts/check.py` quality gate with coverage gates, the dependency vulnerability gate and the
    license gate
- GitHub Actions CI (lint, test matrix ubuntu/windows × Python 3.11–3.13, coverage gates, security,
  build) and nightly workflows. Some jobs are placeholders until later phases.
- Package skeleton per ARCHITECTURE §4, with the packaged device profiles `sim_psu_30v5a` and
  `generic_scpi_psu`.
- `benchwarden --version`.
- LICENSE (Apache-2.0), NOTICE, README skeleton with the regulatory disclaimer, CONTRIBUTING (DCO),
  CODE_OF_CONDUCT (Contributor Covenant 2.1) and SECURITY policy.
- ADR 0001–0009 for the ARCHITECTURE §21 decisions.
- `docs/STATUS.md`, tracking all requirements and invariants.

- Configuration (Phase 1):
  - Strict pydantic models for the Bench, DeviceProfile, Policy and Plan documents. They reject
    unknown fields, check `kind`/`version` and never coerce values (CFG-1).
  - Value types: durations (`250ms`, `1h30m`), CAN ids, CAN data and `??` patterns, identifiers
    and regexes (CFG-4).
  - YAML loader:
    - errors carry file, YAML path, `line:col` and a fix hint (CFG-2, CFG-6)
    - duplicate keys and merge keys are errors; plans may not use anchors/aliases and are capped
      at 256 KiB
    - unquoted `on/off/yes/no` outside boolean fields produce a warning (CFG-9)
  - Cross-validation of bench, profiles, policy and plans per POLICY_SPEC §9, plus checks for
    reserved ids, connection endpoints and sim.ecu references (CFG-3).
  - Canonical `sha256:` document hashes (CFG-7).
  - Packaged device profiles, which a bench project's `profiles/` directory can override.
  - JSON Schemas in `schemas/` and `benchwarden schema export [--check]` (CFG-5).
  - `benchwarden validate --bench --policy [--plan ...]` and
    `benchwarden init <dir> --template sim|scpi-can` (CLI-2), with exit codes 0/1/2 and `--json`
    (CLI-5).
  - Runtime dependency `tzdata`, so time zones resolve on Windows.

- Policy engine (Phase 2):
  - `Clock` protocol with `SystemClock` and `FakeClock`, and the error/reason code taxonomy.
  - Command registry with a strict parameter model and an energizing classification per op;
    `Command.request_hash()` over (op, device, channel, params).
  - `BenchState`: commanded/measured/unknown values per POLICY_SPEC §5, pure `project()`,
    three-valued `energized`, and `safe_projection()` (STA-1..3).
  - Pure `evaluate(command, state, policy, principal, context, clock, rate_state)` in the
    ARCHITECTURE §7 order:
    - bench gates, control lock, roles, modes
    - rule lookup, params, limits and `max_step`
    - CAN ids, flags, DLC, periodic limits, first-match payload rules
    - action rules, token-bucket rate limits, time windows (zoneinfo, midnight wrap, `24:00`, DST)
    - unattended restrictions
    - three-valued interlocks on the projected state; de-energizing commands are exempt
    - approvals
  - `execute`, `check` and `preflight` eval modes. Every reason has a code, a one-sentence
    message, a `rule_id` and JSON-safe `details` (POL-1..15).
  - `benchwarden policy check --bench --policy --op [--device] [--channel] [--params JSON]
    [--principal] [--mode] [--unattended-run] [--at] [--json]`: offline evaluation against the
    safe-state projection (exit 0 allow, 3 deny or approval required).
  - Property tests for determinism, default deny (T-INV3-prop), never clamp (T-INV4-prop,
    engine part), observe mode, interlock sequences (POL-6) and unknown state (T-INV10-unknown).
  - A p99 benchmark (NFR-PERF-1) and a purity scan of the engine.
  - Hypothesis profiles `default`/`ci`/`nightly`, set with `BW_HYPOTHESIS_PROFILE`.

- Audit, persistence and artifacts (Phase 3):
  - Id generation: `ses_`, `apr_`, `run_`, `act_`, `tok_` followed by 8 hex digits.
  - Hash-chained JSONL audit log (AUD-1, AUD-2 writer level, AUD-5, AUD-6):
    - daily UTC files, a genesis record, chain continuity across files
    - fsync before return for actuation decision/result records; others are buffered and
      flushed at 100 records or 1 s
    - a single-writer lock; `AuditUnavailable` on any I/O error, and the writer stays broken
    - a torn last line is cut on open and itself audited
    - secret-like params are redacted, and registered secret values are scrubbed
  - `verify()` reports modified, chain-broken, missing, duplicate, reordered and unreadable
    records with the first bad seq; `export()` (JSON/CSV) and `tail()`.
  - SQLite state store `state.db`:
    - WAL, versioned migrations
    - tokens (hash only), sessions, approvals, plans, runs, cases, steps, artifacts, events
    - immutable plans; compare-and-set approval transitions
  - `ArtifactStore`:
    - paths confined to `runs/` and `captures/`; symlinks may not lead out
    - atomic no-replace writes with sha256
    - bounded (≤ 32 KiB) paginated reads of regular files (SEC-3 for artifacts)
  - `benchwarden audit verify [--from] [--to]` (exit 0 intact / 1 broken), `audit tail [-n]
    [--kind] [--outcome] [--principal] [--run]` and `audit export [--from] [--to] [--run] [--kind]
    [--outcome] [--format json|csv] [-o FILE]`, all offline on `--data-dir` (AUD-4, AUD-7).

- Drivers, workers, simulator and actions (Phase 4):
  - Driver protocols for PSU, relay board, CAN, serial and actions, with capabilities and the
    driver error taxonomy (DRV-1, DRV-9).
  - `DeviceWorker`:
    - one thread per device with a priority queue; safe-state jumps the queue
    - per-job timeouts with fail-fast while a call is stuck
    - single-use tickets that only the executor, safety runtime and monitor can obtain (DRV-2,
      INV-1 runtime guard)
  - The simulated bench (DRV-3, DRV-4):
    - PSU with constant-current mode and OVP/OCP trips, relays, CAN on python-can's virtual bus,
      serial console
    - an ECU with boot, heartbeat, a diagnostic subset, currents, deterministic and seeded
      brown-outs and other faults
    - a firmware flasher that runs as a real subprocess
    - a physical call log and per-device fault knobs
  - `scpi.psu` (PyVISA, profile templates only) with pyvisa-sim test fixtures (DRV-5).
  - `can` (python-can): filtered, bounded receive; periodic sends with auto-stop; ASC and BLF
    traces including transmitted frames (DRV-6).
  - Identity pinning and native-protection programming and verification helpers (DRV-7, DRV-8).
  - The declared action runner (DRV-10, INV-11):
    - argv lists only, whole-element placeholders, executable allowlist
    - confined file params, environment allowlist, cwd = bench dir
    - capped output; timeout and cancel kill the process group
  - `serial` (pyserial) and `modbus.relay` (pymodbus) drivers (DRV-11, DRV-12).
  - A driver registry with per-device build failures and missing-extra hints.
  - `benchwarden doctor [--no-devices] [--json]` (CLI-3). It is read-only and checks packages,
    config, actions, permissions, the audit chain and each device (identity, profile
    verification, protection capability and levels).
  - Tests for the packaged device profiles (CFG-10).
  - Load-time warning when OVP/OCP (policy max + margin) would exceed the profile rating.
  - Windows: `doctor` checks the server pid with `OpenProcess`; cancelled or timed-out actions
    get CTRL_BREAK to their process group before `kill()` (unverified until Windows CI).
  - New dev dependency: `types-pyserial`.

- Executor, safety runtime, sessions and approvals (Phase 5):
  - `Executor.submit`: the full ARCHITECTURE §6 pipeline (EXE-1):
    - gates, policy, approval resolution and single-use consumption
    - an fsynced write-ahead decision record, then dispatch with an epoch-stamped ticket, the
      state update and the result record; the keys a command changes are unknown to every other
      command until it is confirmed (INV-10)
    - rate tokens spent only by applied commands; actuation without a session or run is denied
    - identity pinning and native protection programmed and verified inside the pipeline before
      an actuation, again after errors and every `reverify_interval` while energized; a check
      that disables an energized device latches; a disabled device can still be switched off
    - 3 consecutive timeouts or unexpected driver errors, or `DEVICE_FAULT` → safe-state + latch
      (EXE-6)
    - an audit failure → deny + safe-state + latch (AUD-5, INV-2), also when marking an approval
      used or flushing in the background; store failures around approvals deny
    - `action.run` waits in short polls, so an e-stop never waits behind a running action
  - `SafeStateController` and the safety state machine (EXE-2, EXE-3, EXE-4, INV-6/7/8):
    - ordered priority-0 steps with per-step timeouts, retries and read-back confirmation
    - fences queued normal jobs, merges triggers, writes its audit records from a queue so a slow
      disk never delays a step
    - the trigger/latch table of ARCHITECTURE §8.1, safe-on-boot, the latch persisted in the store
      and in `<data_dir>/latch.json` (the more severe copy wins at boot), admin reset (`--force`
      for `SAFE_STATE_FAILED`)
  - Sessions and the control lock (SES-2, SES-3, SES-4, SES-6, INV-13): one session per
    principal, aggregated lease records (AUD-8), a 100 ms watchdog thread independent of the
    event loop that triggers safe-state before any disk I/O, lease-expiry handling and an
    exclusive, audited control lock that only a live session can take.
  - `ApprovalService` (APR-1…3, INV-5): persisted approvals with summaries, bound to the request
    hash and requester, single use, TTL, human admins only, no self-approval; an identical pending
    request is reused.
  - `MeasurementMonitor` (EXE-7): a thread reading PSU voltage and trip flags while energized
    (disabled devices included); violations, failed re-verification and repeated failed reads →
    safe-state + latch.
  - `BenchRuntime` (`services/bench.py`): composition from the configs, boot, the service
    functions MCP will call, and an idempotent shutdown sequence (EXE-5 groundwork).
    `services/admin.py`: approvals, reset, manual safe-state, persisted mode change and lock
    force-release, each requiring a human admin and audited (EXE-9). Releasing a powered bench
    is flagged with the warning `energized_without_holder`.
  - Store migration 2: `latch` and `runtime` tables.
  - A service-level Hypothesis chaos machine (TEST_PLAN §4) and the NFR-PERF-2 executor benchmark.
    `scripts/check.py` runs `tests/perf` in a separate step without coverage tracing.
  - A new import-linter contract: `mcp_server` may not import `services.admin` (INV-5).

- MCP server, transports, authentication and the admin API (Phase 6):
  - `benchwarden serve --transport stdio|http`: MCP over stdio (the admin API still listens on
    127.0.0.1:7341 or the next free port) or Streamable HTTP at `/mcp` with the admin API at
    `/admin` (MCP-1). JSON logs and the startup banner with the disclaimer go to stderr; on
    stdio, stdout carries only JSON-RPC (NFR-OBS-1, CLI-6). Stdin EOF expires the lease at once
    and runs safe-state (SES-5); SIGINT/SIGTERM/Ctrl+Break run the shutdown sequence (EXE-5).
  - The 23 tools of MCP_INTERFACE §2.1–§2.4 and §2.6 with the result envelope, text lines,
    annotations, descriptions, strict parameters (no coercion), output bounding with
    `truncated`, cursors and `device_text` (MCP-2…MCP-9); the resources `benchwarden://bench`
    and `benchwarden://policy/effective`; the prompt `bench_onboarding`. The run tools follow in
    Phase 7.
  - Bearer authentication before MCP: 401 for a missing or invalid token, 403 for an admin
    token on `/mcp`; loopback by default; a non-loopback bind needs TLS or `--insecure-lan`
    (warning + audit); DNS-rebinding protection from the bind address (MCP-8).
  - Tokens `bwt_<id>_<secret>` (256 bits, shown once, salted sha256 at rest, revocable) and the
    bootstrap admin token in `secrets/admin.token` (0600) (SEC-1, SEC-2).
  - The admin API (status, approvals, reset, safe-state, mode, policy reload, lock release,
    runs, tokens) for human admins, a minimal `/admin/ui`, and the CLI commands `status`,
    `approvals list|show|approve|deny [--note]`, `reset [--force]`, `safe-state`, `mode set`,
    `policy reload`, `lock release`, `token create|list|revoke` (EXE-9, APR-2, APR-5, APR-7,
    CFG-8, CLI-1).
  - Policy reload: validated, swapped atomically, audited (`policy_change`); an invalid policy
    is rejected and the running one kept (CFG-8).
  - Webhook notifications for approval requests, safe-state passes and latches (APR-6).
  - `can_read save_artifact` saves an ASC trace under `captures/`; `can_trace_summary`
    summarises ASC and BLF traces.
  - A tool call in progress keeps its session's lease; the lease runs again from the end of the
    call.
  - The contract snapshot `tests/contract/snapshots/tools.json` and end-to-end tests over both
    transports (MCP-11, INV-14).
- Plans, runs, captures and reports (Phase 7):
  - `plan_validate`: schema, static expansion (matrix × repeat, first variable slowest, typed
    placeholders, size limits) and a preflight walk from the safe state with per-step decisions,
    observation steps and captures checked as reads, the approvals a plan needs and duration and
    energized-time estimates (RUN-1…RUN-3).
  - `run_start`: runs needing a human wait in `pending_approval` and start by themselves once a
    human approves; the plan is preflighted again at approval; `approvals.plan_ttl` expiry
    rejects them (APR-4). Time windows and `cap_deadline_to_window_end` at start (RUN-11).
  - The runner: control lock (taken over from the starter's session), setup → cases → teardown
    → safe-state `run_end`; every step through the executor and re-checked when it runs
    (INV-12); `wait`, `psu.measure`, `can.expect`, `can.expect_absent`, `serial.expect`,
    `assert`; per-step timeouts; `on_failure` retry/recover, `flaky`; `on_infrastructure_error`;
    deadline by the watchdog with a bounded teardown and a latch (`run_deadline`); abort; a
    crashing runner still ends in the safe-state (RUN-4…RUN-7, RUN-14).
  - Captures per case attempt: CAN traces (ASC and BLF) and a PSU sampling CSV, with sha256 in
    the artifact index (RUN-8). Classifications and failure signatures (RUN-9).
  - Runs, cases and steps persist in SQLite; after a restart, `running` and `queued` runs are
    `error`/`daemon_restart` and `pending_approval` runs keep waiting (RUN-10, NFR-REL-2).
  - The tools `run_status` (live progress and ETA), `run_list`, `run_abort`, `run_report`,
    `run_failures`, `run_compare` (RUN-12, RUN-13); the resources
    `benchwarden://runs/{run_id}/report` and `benchwarden://runs/{run_id}/artifacts/{path}`;
    the prompts `overnight_regression` and `triage_run` (MCP-2, MCP-7). 31 tools in total.
  - Reports `runs/<id>/report.{json,md,html}`: canonical JSON, Markdown and autoescaped HTML with
    the header, counts, cases, failure groups, flaky attempts, artifacts with sha256, CAN trace
    summaries, the safety timeline and statistics (`limit_violations_reaching_hardware` must be
    0), hashes and the audit range (RPT-1, RPT-2, RPT-4).
  - CLI: `runs list|show|abort`, `report <run_id>` (through a running server or offline),
    `stats [--week]` (run hours, unattended hours, hours per time window, runs completed,
    denials by code) (RPT-3, CLI-1). Admin API: `GET /admin/runs/{id}`,
    `POST /admin/runs/{id}/report`; `POST /admin/runs/{id}/abort` takes a reason.
  - Optional DBC decoding of `can_read` frames with the `dbc` extra (DRV-13).
  - The contract snapshot gains the 8 run tools; no existing tool changed.
- `benchwarden.analysis` (Phase 7 addendum, ADR-0020): a pure CAN-trace and DBC package that
  can also run in the browser. ASC, BLF and CSV loading from text/bytes (streaming, bounded),
  DBC helpers, `summarize_trace` (behind `can_trace_summary` and the RPT-4 report section) and
  `triage_trace`: error frames, missing or late cyclic messages (DBC `GenMsgCycleTime` or the
  observed median), absent DBC messages, DLC mismatches, unknown ids, a bus load estimate, and
  heuristic counter/checksum breaks, each with its timestamps and frame indices. A golden corpus
  in `tests/fixtures/analysis/` (synthetic traces, our own DBC, canonical expected JSON) lets
  other runtimes prove identical results.
- Release candidate (Phase 8):
  - `benchwarden demo [--out DIR] [--keep] [--json]`: the scripted DEMO.md scenario on the
    simulated bench through the MCP client, no LLM, about a minute (CLI-4); `python -m
    benchwarden`.
  - README with an executable quickstart (`scripts/quickstart_check.py` runs it verbatim from a
    wheel), the safety model, limitations and residual risks (DOC-1).
  - Generated references in `docs/reference/` (bench, policy, plan, profile, MCP tools, CLI) with
    a freshness check (DOC-2); `docs/HARDWARE.md` (DOC-6); `docs/THREAT_MODEL.md` (SEC-8).
  - systemd `sd_notify`: READY, STOPPING and WATCHDOG pings from the lease watchdog thread
    (EXE-8).
  - Soak harness `tests/soak/` with RSS tracking (NFR-REL-1); a test network guard proving the
    demo and its server make no non-loopback connections (SEC-5).
  - CI: the demo as the e2e job; the build job installs the wheel in a fresh venv, runs the demo
    and the quickstart and generates a CycloneDX SBOM (SEC-6); nightly chaos, 1-hour soak and
    mutation testing on `core/policy` (POL-16).

### Fixed
- Shutting down a runtime left its safe-state audit writer thread running, keeping the runtime
  in memory (found by the soak). `SafeStateController.close()` now writes the queued records and
  stops the thread.
- Found by the release audit (ADR-0022):
  - a running `can_read`/`serial_read` (up to 10 s) delayed the whole safe-state sequence; long
    reads now end within 50 ms when a pass starts;
  - device checks could program protection after a pass had begun (seen after LATCHED); they now
    run in the epoch of the decision that asked for them;
  - OVP/OCP stayed at the old maximum after a policy reload; a policy change now re-verifies;
  - `psu.set` setpoints are read back: an instrument that clamps or a template that rounds is a
    `DEVICE_FAULT`;
  - an audit failure while starting or stopping a capture now latches at once;
  - (second audit) an agent-chosen regex for `serial.read`/`serial.expect` or an action parameter
    could freeze every thread, safe-state included, because `re` holds the GIL: matching now uses
    the `regex` module without the GIL and with a 50 ms budget;
  - (second audit) a read started while a safe-state pass was running was not cancelled;
  - (second audit) a policy reload now re-programs native protection at once, also with the
    monitor disabled.
- New runtime dependency `regex` (Apache-2.0): bounded, GIL-free matching of agent-controlled
  patterns (ADR-0022).

### Changed (specification)
- ADR-0022 (release audit hardening): **an allowed `psu.set` without `limits.voltage.max` or
  `limits.current_limit.max` is a load error** (was a warning); **`.bat`/`.cmd` action executables
  are refused**; `DRIVER_IO_ERROR` counts toward the driver fault (EXE-6); `can.read`/
  `serial.read` driver calls take a `cancelled` hook; INV-5's deployment note (dedicated service
  user, Claude Code deny rules). Edits in REQUIREMENTS EXE-6, POLICY_SPEC §9 rules 2 and 9,
  TEST_PLAN §4, README, HARDWARE.md, THREAT_MODEL.
- ADR-0013 records:
  - strict validation, and conservative defaults where the spec only showed examples
    (POLICY_SPEC §6.5)
  - rule-field applicability, reserved device ids and action param constraints
  - plan `can.periodic_stop.task_id` semantics, `serial.expect` saved fields and variable scopes
  - the `overcurrent` sim fault knob
- ADR-0010: the canonical `rule_id` format mirrors `policy.yaml` (`devices.psu1.psu.set.limits.voltage.max`).
  ARCHITECTURE §15 is corrected.
- ADR-0011: `bench_safe_state` (the e-stop) is allowed for every authenticated principal,
  observers included (POLICY_SPEC §6.2).
- ADR-0012: `LATCHED` and `SAFE_STATE_FAILED` persist across server restarts, and only an admin
  reset clears them (ARCHITECTURE §3, §8.1 and §8.4; REQUIREMENTS EXE-3; TEST_PLAN T-INV7-restart).
- ADR-0014: policy engine semantics:
  - Admins may read but not actuate.
  - `runs.windows` gates unattended run starts only.
  - Reasons without a policy rule use `runtime.*`, `bench.*` and `catalogue.*` rule ids.
  - New derived state key `actions.energizing`.
  - Preflight skips runtime gates, the lock and rate limits.
  - An invalid supplied approval is always `APPROVAL_INVALID`.
  - Window boundaries in DST gaps move to the first existing time.

  The matching edits are in POLICY_SPEC §5–§7, ARCHITECTURE §4, §5, §7, §13 and §15, and
  MCP_INTERFACE §1.1.
- The interlock key check accepts `actions.energizing`.
- ADR-0015: audit, store and artifacts:
  - Audit records always carry every field and gain `event` (sub-kind) and `details`.
  - Chain hashes are plain hex; genesis is seq 0.
  - The day file never moves back after a wall-clock step.
  - A single writer per directory; the writer stays broken after an I/O error; a torn tail is
    cut and audited.
  - Redaction matches key words.
  - Tail deletion is a documented limitation.
  - **MCP `artifact_read` and the artifact resource now reach only `runs/` and `captures/` of the
    data dir, not the whole data dir** (which contains `secrets/admin.token`).

  The matching edits are in ARCHITECTURE §4, §5, §9, §13, §14 and §16 and MCP_INTERFACE §2.6
  and §4.
- ADR-0016: drivers, workers, simulator and actions:
  - Worker tickets are a capability.
  - A hung call makes the worker fail fast until the call returns, then it needs
    re-verification.
  - **`expect_identity` on a driver that cannot report an identity is now a load-time error**
    (POLICY_SPEC §9, rule 11).
  - `doctor` probes devices from `services.bench`, and not while a server runs.
  - The simulator's time, electrical model, ECU diagnostics and fault knobs are documented.
  - CAN, action runner and SCPI behaviour are documented.

  The matching edits are in ARCHITECTURE §4, §8.5, §11 and §13 and POLICY_SPEC §3.2 and §9.
- ADR-0017: executor, safety runtime, sessions and approvals:
  - Worker tickets carry an epoch; starting safe-state fences every older normal job.
  - Keys of a command in flight are unknown to other commands (the addendum replaces the first
    version's reserved projected state, after the Phase 5 safety review).
  - The admin mode persists across restarts.
  - An identical pending approval is reused.
  - A failed result record reports the true outcome, then latches.
  - Protection is re-verified lazily and from the monitor; the monitor is a plain thread.
  - Device checks are audited (`device_check_started`) before protection programming; lock
    acquire/release records; actuation without a session or run is denied; admin reset
    re-enables check-disabled devices.

  - Addendum: the fixes and decisions D1–D4 from the Phase 5 safety review. **POLICY_SPEC §7: a
    valid de-energizing command is no longer denied on a disabled device.** **The latch has a
    second copy in `<data_dir>/latch.json`.**

  The matching edits are in ARCHITECTURE §3, §4, §6, §7, §8.1–§8.4, §8.6, §8.7 and §14,
  POLICY_SPEC §7 and TEST_PLAN §1 and §4.
- ADR-0018: MCP server, transports, authentication, tokens and the admin API:
  - Token format and salted storage; 401/403 on `/mcp`; `audit_tail scope=all` open to all.
  - Token creation through the admin API, or offline on the data directory without a server.
  - Stateless Streamable HTTP with JSON responses; BenchWarden's own bearer middleware.
  - **Tool parameters are strict: a string or a boolean for a number is refused.**
  - **`policy_check` returns `ok: true, decision: null` with the verdict in `data`;
    `bench_status` gains `warnings[]`.**
  - Output bounding rules; `serve.py` outside `mcp_server`; uvicorn signal capture disabled.
  - A call in progress keeps its lease.

  The matching edits are in MCP_INTERFACE §1, §2.1–§2.3 and §6, ARCHITECTURE §3, §4, §8.3,
  §12, §13 and §14, and TEST_PLAN §1.
- ADR-0019: overnight runs:
  - Captures go through the executor (audited start/stop, unaudited samples) and need `can.read`
    / `psu.measure` permission; they are stored per attempt.
  - `running` and `queued` runs become `error`/`daemon_restart` after a restart; pending runs keep
    waiting. A step denied at run time is `policy_denied`; `on_infrastructure_error` decides.
  - **`run.start` meets the control lock** (also when a plan approval is decided); the starter's
    own session lock passes to the run.
  - Plan approvals are bound to plan hash + unattended + deadline.
  - `run_start`/`run_abort` do not carry the approval_id sentence (MCP_INTERFACE §3).
  - Observation-step windows, report statistics, the artifact resource's URL-encoded `path`.

  The matching edits are in ARCHITECTURE §4, §10.1, §10.4, §10.5 and §13 and MCP_INTERFACE §3
  and §4.
- ADR-0020: `src/benchwarden/analysis/` replaces `core/reports/cantrace.py`; it imports no other
  BenchWarden package (import-linter contract `analysis-is-pure`) and only the stdlib,
  python-can and cantools; inputs are never paths; ASC and BLF timestamps are relative to the
  trace start. No MCP contract change: `can_trace_summary` keeps its output and still accepts
  `.asc`/`.blf` artifacts only. The matching edits are in ARCHITECTURE §4 and §10.5.
- ADR-0021: the release candidate: the demo's offline tokens and free port, the dev-script
  reference generator, the executable quickstart, `sd_notify` from the lease watchdog thread,
  Windows services through a wrapper, the soak harness and the leak it found, mutation testing
  without a locked mutmut, the test network guard, the SBOM, version `0.1.0rc1`. The matching
  edits are in ARCHITECTURE §4 and §19 and TEST_PLAN §8.

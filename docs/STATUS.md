# BenchWarden: Build Status

Last updated: 2026-12-09 (console v2 merged into release-track, ADR-0038)

Read this first in every session (CLAUDE.md). Rules:
- A MUST requirement is **done** only when its tests exist and pass.
- Invariant tests (INV-1…INV-14) are never removed, skipped or weakened.

Status values:
- `done`
- `partial` (some acceptance criteria met; the rest are named)
- `tooling in place` (enforcement exists; it is fully exercised as later phases add code)
- `in progress` (ongoing across phases)
- `pending`
- `deferred (COULD)`

## Phases

| Phase | Scope | Status |
|---|---|---|
| P0 | Repository scaffold and tooling | **done** (2026-10-01) |
| P1 | Configuration models, validation, schemas, `init` | **done** (2026-10-01) |
| P2 | Commands, bench state model, policy engine | **done** (2026-10-02) |
| P3 | Audit log, persistence store, artifacts | **done** (2026-10-02) |
| P4 | Drivers, device workers, simulator, actions, doctor | **done** (2026-10-02) |
| P5 | Executor, safety runtime, sessions, approvals | **done** (2026-10-03) |
| P6 | MCP server, admin API, auth, CLI admin commands | **done** (2026-10-03) |
| P7 | Plans, runs, captures, reports, stats | **done** (2026-10-05) |
| P8 | Demo, documentation, hardening, release candidate | **done** (2026-10-06); release blockers below |
| Bench | MCP-server and bench phases after P8 (board validator, console) | **resumed** (2026-11-27, ADR-0036); paused 2026-11-23 to 2026-11-27 (ADR-0032) |

## Focus from 2026-11-27 (ADR-0036)

The AI validation engineer is the main line again; the release track below is a side track (its
tools are live; the 20 Dec pre-order is withdrawn from the landing page). Next, in order:

1. Done 11 Dec 2026: first run of `benchwarden board run --revision rev-b` with the real model
   (claude-opus-5-5) on SN-B: 7 PASS, 3 FAIL, 2 NOT TESTED against the scripted demo's 7/4/1.
   Both built-in faults found; REQ-PWR-01 came out NOT TESTED (a failed boot precondition at
   9.0 V) where the demo says FAIL. Report: docs/examples/board-run-sn-b-rev-b. The run found
   two bugs on the way: structured-output schemas too large for the API's grammar compiler, and
   a misleading log after an expired plan approval (both fixed).
2. Extraction measurements on three public datasheets (accuracy, disagreement between two
   runs, review minutes per part): the gate for device models (ADR-0036 decision 4).
3. SCPI multimeter driver and profile format.
4. First validation on a real bench (SCPI power supply and multimeter, ESP32 dev board).
5. Cloud-link spike (ADR-0037): `benchwarden connect` dials out to benchwarden.dev; one web
   page with the live log, the agent's chat and approve/deny; one ESP32 dev board (flash,
   serial, power cycle). Limits, latch, mode and policy stay local.
6. One sensor model in Renode, with the vendor's driver run against it.

Not on this list because it is built: the bench console v2 (ADR-0038) is merged into
release-track (9 Dec 2026), after its final review and a full `scripts/check.py`. It does not
change the order above.

## Release track (v0.1 of the release trace diff; ADR-0032)

Resume point for `RELEASE_TRACK_RUN.md` (private run brief) ("continue RELEASE_TRACK_RUN.md from STATUS"). Branch
`release-track` (from `master`); web work in the benchwarden-tools repository (ADR-0033 D3).
Specs: `docs/ENGINE_SPEC.md`, `docs/RELEASE_DIFF_SPEC.md`; tests: TEST_PLAN §10. 0.1.0rc2
is the first public release (14 Dec 2026): github.com/benchwarden/benchwarden, PyPI and the MCP
Registry. The web console is not part of the open-source tree.

**The MCP-server and bench phases (P0 to P8, the board validator) are paused, not removed.**
Their code and tests stay in the gate; INV-1 to INV-14 are unchanged.

| Milestone | Scope | Status |
|---|---|---|
| M0 | Spec: ADR-0032, ADR-0033, ENGINE_SPEC, RELEASE_DIFF_SPEC, TEST_PLAN §10 | **done** (2026-11-23) |
| M1 | Engine core: streaming readers, DBC and J1939 decoding, timeline, writers | **done** (2026-11-23) |
| M2 | Checks: cycle time, error frames, signal range | **done** (2026-11-23) |
| M3 | Release diff, HTML report (EN/DE), `benchwarden diff` | **done** (2026-11-23) |
| M4 | Free trace converter (web repo) | **done** (2026-11-23), benchwarden-tools `97243ca`, ADR-0034 |
| M5 | Landing page (web repo) | **done** (2026-11-23), benchwarden-tools `842b4bb` |
| M6 | Safety review, full gate, final report | **done** (2026-11-23) |

### Release-track requirements → tests

| Requirement | Status | Tests |
|---|---|---|
| RT-ENG-1 | done | `tests/unit/engine/test_purity.py`; import-linter `engine-is-pure` |
| RT-ENG-2 | done | `tests/unit/engine/test_readers.py::test_streaming`, `test_stream_memory.py` (slow), `test_blf_stream_edges.py` |
| RT-ENG-3 | done | `tests/unit/engine/test_readers.py` (per format, `test_cross_format`, `test_hostile_through_the_stream`) |
| RT-ENG-4 | done | `tests/unit/engine/test_decode.py::test_unknown_ids_are_kept_and_counted` |
| RT-ENG-5 | done | `test_decode.py::test_signals_match_cantools`, `::test_several_dbcs_first_wins`, `::test_dbc_errors` |
| RT-ENG-6 | done | `test_decode.py::test_j1939_id` (8 vectors), `::test_j1939_dbc_matches_by_pgn`, `::test_protocol_type_j1939_*` |
| RT-ENG-7 | done | `test_purity.py::test_dumps_is_canonical`, `::test_num`; `test_writers.py::test_blf_round_trip_and_determinism` |
| RT-ENG-8 | done | `tests/unit/engine/test_writers.py` (python-can reads ours, round trip through every format) |
| RT-ENG-9 | done | `tests/unit/engine/test_timeline.py`, `test_model.py` |
| RT-CHK-1 | done | `tests/unit/engine/test_checks.py::test_expected_findings[cycle]`, `::test_cycle_time_findings`, `::test_silence_to_the_end_is_a_timeout`, `::test_several_timeouts_are_counted` |
| RT-CHK-2 | done | `test_checks.py::test_expected_findings[errors]`, `::test_error_frames` |
| RT-CHK-3 | done | `test_checks.py::test_expected_findings[range]`, `[stuck]`, `::test_out_of_range`, `::test_stuck`, `::test_runs_are_capped` |
| RT-DIFF-1 | done | `tests/unit/engine/test_diff.py::test_alignment`, `test_diff_edges.py::test_signal_anchor_over_two_channels`, `test_diff_kinds.py::test_anchor_on_a_signal_never_reached_in_one_run` |
| RT-DIFF-2 | done | `test_diff.py::test_golden_diff_json[*]` (7 pairs), `::test_dropout`, `::test_cycle`, `::test_errors`, `::test_range`, `::test_same`; `test_diff_kinds.py` (every kind) |
| RT-DIFF-3 | done | `test_diff.py::test_dropout`, `::test_node_silent` |
| RT-DIFF-4 | done | `test_diff.py::test_dropout`, `::test_node_silent`, `::test_ambiguous`, `::test_alignment`; `test_diff_edges.py::test_alignment_doubt_is_worded_in_both_languages` |
| RT-DIFF-5 | done | `test_diff.py::test_top_and_evidence` |
| RT-DIFF-6 | done | `test_diff.py::test_top_and_evidence`; `test_diff_edges.py::test_evidence_windows`, `::test_collect_keeps_only_the_window` |
| RT-DIFF-7 | done | `test_diff.py::test_schema` (`schemas/engine/diff.schema.json`), `::test_repeat_is_byte_identical` |
| RT-DIFF-8 | done | `test_diff.py::test_report_structure[en|de]`, `::test_reports_render_in_both_languages`, `::test_untrusted_text_is_escaped`; `test_diff_edges.py::test_svg_with_one_run_only` |
| RT-DIFF-9 | done | `tests/unit/cli/test_cli_diff.py` (exit 0, 1, 2; `--force`; `--json`; internal error → 2; `convert`) |

### M1 summary (2026-11-23)

- `src/benchwarden/engine/`: `model` (Frame with ns timestamps and direction, Event, Finding,
  Subject, TraceMeta), `readers` (suffix detection, `open_frames`, `read_frames`), `mf4`
  (python-can `MF4Reader`, optional extra `mf4`), `decode` (DbcSet: several DBCs, first wins,
  J1939 PGN matching), `j1939`, `timeline` (one streaming pass, compact columns, events),
  `writers` (ASC, BLF, CSV, decoded CSV; deterministic), `canonical`.
- `analysis` gained streaming entry points (`asc_frames_stream`, `blf_frames_stream`,
  `csv_frames_stream`), `Frame.direction` and a CSV `direction` column; its golden corpus is
  unchanged. Error frames carry no direction.
- The browser wheel now holds `engine/` too (for the converter).
- Deviation (ADR-0033): stdlib readers instead of python-can/cantools; MF4 through
  python-can's reader; python-can's BLF writer truncates times to the ns below (tests compare
  µs).
- **Throughput and peak RSS** (`scripts/engine_bench.py --mb 100`, Intel Mac, measured while a
  browser benchmark ran in parallel, so conservative; synthetic 8-byte frames; read = frames
  only, timeline = full pass without a DBC):

  | Format | File | Frames | Read | Frames/s | Timeline | Peak RSS |
  |---|---|---|---|---|---|---|
  | ASC | 120 MB | 1.92 M | 11.5 s (10.5 MB/s) | 168 k | 13.5 s | 45 MB |
  | BLF | 78 MB (zlib) | 11.1 M | 44.4 s (1.8 MB/s) | 250 k | 62.5 s | 131 MB |
  | CSV | 99 MB | 2.0 M | 18.7 s (5.3 MB/s) | 107 k | 21.8 s | 46 MB |
  | MF4 | 0.1 MB (compressed) | 0.33 M | 5.6 s | 59 k | 5.3 s | 143 MB |

  The readers' own peak Python memory stays under 8 MiB on 400 k-frame files (T-ENG-stream-mem).
- Gate: the full run passed 2777 tests with one failure (the smoke test's module list, now
  updated); ruff and mypy findings in the new files fixed; mypy skips numpy's stubs (3.12
  syntax) through a pyproject override.

### M2 summary (2026-11-23)

- `engine/checks/`: `cycle_time` (early, late, timeout incl. silence to the end, missing),
  `error_frames` (count per channel, bursts), `signal_range` (out of range per run of frames,
  stuck counters, opt-in stuck signals), `config` (every threshold), `run_checks`.
- Expected findings: `tests/fixtures/engine/checks/{cycle,errors,range,stuck}.json`
  (`BW_UPDATE_GOLDEN=1` rewrites them after a review). Engine coverage 99 % branch.
- Found on the way: a remote frame (a request) counted as a transmission and gave a false
  "early" finding on a clean bus. Remote frames are now kept apart (`remote_ns`) and take no
  part in timing or decoding (ENGINE_SPEC §2).
- Gate: ruff, mypy, import contracts and the engine tests with the coverage gate (every engine
  file at 95 % line and branch or more). The full `scripts/check.py` run was stopped at 12 %
  (it would have failed on `signal_range.py` at 94.7 % branch before the test that closed it);
  the full gate runs again with M3, which contains M2.

### M3 summary (2026-11-23)

- `engine/diff/`: `align` (first frame, `id:` and `signal:` anchors), `compare` (11 kinds of
  difference), `divergence` (first divergence, story, likely cause or `undetermined` with a
  reason, top 10), `evidence` (±10 s ASC slices and a manifest), `plots`, `model` (diff.json
  schema v1, `schemas/engine/diff.schema.json`).
- `engine/report/`: one self-contained HTML page in English or German (design tokens inline, SVG
  plots, no script, no external request; the disclaimer in the footer).
- CLI: `benchwarden diff PASS FAIL --dbc ... --out DIR [--anchor] [--lang] [--force] [--json]`
  (exit 0/1/2; any internal error is 2) and `benchwarden convert SOURCE TARGET [--dbc]`.
- Example: `docs/examples/release-diff/` (`scripts/make_diff_example.py`): the EngineECU goes
  silent at 1.0 s; the report names the first divergence (EngineData due at 1.000 s), the
  likely cause (the whole node went silent, FdData follows at 1.007 s) and its evidence.
- Decisions recorded in RELEASE_DIFF_SPEC: a dropout's time is when the next frame was due (a
  slow message's last frame came much earlier); a recording that ends earlier is not a dropout;
  events both runs share are one story item `both`; a check finding a dedicated kind already
  covers is not repeated as `finding_new`; constant signals are not plotted.
- Fixed while reviewing the rendered report: plots now span the data (not the bare ±10 s),
  break where frames stop (a dropout shows as a gap), and evidence values read as ms.
- Gate: the full `scripts/check.py` passed every step except pytest, with 2852 passed and 1
  failed: CLI-5 (`--json` on every command) caught `convert` without `--json`. Fixed by adding
  it (and removing a partial `.part` file after a failed conversion); the CLI tests and
  `test_every_command_offers_json` pass. Coverage gates passed (every engine file ≥ 95 %).

### M4 summary: free trace converter (2026-11-23, ADR-0034)

- Spike: `docs/spikes/M4_browser_engine.md`. Chrome, 2018 i5: worker boot 3.9 to 4.1 s cold;
  50 MB ASC → BLF 17 to 18 s; 50 MB BLF → ASC or CSV 56 to 72 s (41 k to 69 k frames/s, about
  1.9× slower than CPython); WebAssembly memory 36 to 43 MB; no crash up to 100 MB in. Safari
  not measured (needs `sudo safaridriver --enable`).
- benchwarden-tools `97243ca`: `src/converter/` (worker, glue, UI), 14 pages (`/converter/`,
  six conversions, the same in German), `public/engine/` (engine wheel from ad16026), tests:
  round trips for all six pairs (vitest + Pyodide), the CDP browser test per conversion
  (downloads byte-identical to the engine; every request a same-origin GET without body or
  file content), 50 MB limit, MF4 → CLI message, cancel, no sideways scroll at 360 px.
  `npm test` 265 passed; typecheck, lint, build and `verify:converter` pass.

### M5 summary: landing page (2026-11-23)

- benchwarden-tools `842b4bb`: `site/` (EN at `/`, `/de/`, `/it/`), plain HTML and CSS on
  byte copies of the design tokens and fonts (lock file + test), no JavaScript, no third-party
  request, `site/vercel.json` with a script-free CSP. `scripts/build-site.mjs` fills
  `site/site.config.json` (`stripePaymentLink`, `waitlistAction`, `siteUrl`; all empty, also
  from `BW_*` environment variables): without a Stripe link the pre-order button goes to the
  waitlist, without a waitlist target the form is disabled with a note.
- Copy as in the run file, with "Built by a former automotive ECU validation engineer"
  (ADR-0033 D4); no testimonials, logos or numbers; disclaimer in the footer and the FAQ.
- `tests/site.test.ts` (58 tests). Lighthouse 12 (local): mobile 98 / 100 / 100 / 100 on EN,
  DE and IT, desktop 100 on all four.
- Open for the owner: Stripe link, waitlist target, site URL, native-speaker checks (DE uses
  "Sie", IT uses "tu"), backing the "60 seconds" headline with a measurement, a privacy notice
  and an Impressum before collecting e-mails, one domain for the landing page and the
  converter (or a rewrite), a social preview image for the new product.

### M6 summary: safety review and fixes (2026-11-23)

- The repository has no `safety-reviewer` agent definition; a general-purpose reviewer ran the
  same brief (invariants, purity, no network/shell, determinism, hostile input, wording,
  J1939, browser) over `master...release-track` and both web commits. It found no invariant or
  purity problem and no change to an existing safety test; it found these, all fixed with a
  regression test each (`tests/unit/engine/test_review_fixes.py`):
  - **High:** unbounded timeline memory on hostile traces (a 9.6 MB BLF of error frames took
    1.08 GB): events are now collected lazily with only the earliest 100,000 kept, and more than
    65,536 distinct ids is an input error.
  - **Medium:** the story merge and the state comparison were quadratic (an indexed lookup and
    one set now); state lists and cause lists are capped; `convert` could end with a traceback
    and exit 1 (now exit 2 for any failure); ids with only remote frames crashed the diff; a
    planted `.part` symlink was followed (now `mkstemp`); the writers clamped negative times to 0
    and replaced unwritable channels with 1 (now refused; ADR "deny, never clamp" spirit).
  - **Low:** a hostile DBC scale surfaced as an internal error (non-finite values are dropped);
    CSV lines were unbounded (now `max_line_bytes`); evidence slices were held in memory (now
    streamed to files); MF4 frames skipped `check_frame`; ADR-0033 quoted the OEM name (removed;
    it remains in the M0 commit message history of this unpushed branch, see open items).
  - Web: committed `.pyc` files removed and ignored; the landing illustration stated a guess as
    a fact (now "likely"); the converter FAQ now says what is refused instead of changed.
- Full `scripts/check.py`: **passed** (2872 tests, coverage gates, perf, schema, docs).
- Not changed, for the owner: the headline "Find why your test failed in 60 seconds" is the
  owner's copy and has no measurement behind it yet.

### Carry-over at the start of the release track (2026-11-23)

1. Soak run 3 (NFR-REL-1) failed on 13 Nov after 7 h 59 m with a Hypothesis
   `FlakyStrategyDefinition` in `tests/soak/test_soak.py`. **Fixed 2026-11-24 (item 54):** a
   host-sleep artefact of the harness, not a product fault. The 12-hour rerun is pending.
2. Open bench release blockers for 0.1.0: NFR-REL-1, NFR-USE-1 (table "Release blockers" below).
   NFR-PORT-1, the first tag and PyPI are done since (10 to 14 Dec 2026, 0.1.0rc2).
3. Flaky under load: one CAN BLF round-trip test (once, 12 Nov); the perf benchmarks.
4. Owner decisions: python-can LGPL (item 2), console v1 or v2 (`console-v2`), domain, contact
   e-mail, security contact, `[project.urls]`. Update 2026-11-25: console v1; domain benchwarden.dev
   (also .tech and .app, to redirect); contact inquiry@albionix.net for now; GitHub org github.com/benchwarden; one domain for site and
   tools (ADR-0035).
5. Item 41 is out of date: the web repository runs `benchwarden.analysis` under Pyodide
   (Trace Triage). The `dbc` extra still installs cantools, unused (ADR-0024).

### Phase 0 summary

- `pyproject.toml` (hatchling, src layout, version `0.1.0.dev0`), `uv.lock`, `.python-version` (3.12).
- ruff, mypy `--strict` and pytest (markers, default `-m "not hardware and not soak"`) configuration.
- `scripts/check.py`: the full quality gate.
- `scripts/coverage_gate.py` (NFR-MAINT-2), `scripts/audit_deps.py` (SEC-6) and
  `scripts/license_check.py` (NFR-COMP-1).
- `.importlinter`: 5 contracts from ARCHITECTURE §4 (a sixth, `no-admin-via-mcp`, was added in P5). `drivers` is protected (T-INV1-contract groundwork).
- `.github/workflows/ci.yml` and `nightly.yml` (TEST_PLAN §8). Placeholder jobs name the phase that
  enables them.
- The package skeleton exactly per ARCHITECTURE §4, plus the packaged device profiles.
- `benchwarden --version`.
- Repo files: LICENSE, NOTICE, README, CHANGELOG, CONTRIBUTING, CODE_OF_CONDUCT, SECURITY,
  .gitignore, .editorconfig.
- ADR 0001–0009 (ARCHITECTURE §21).
- ADR 0010–0012 (spec resolutions):
  - rule_id format
  - e-stop open to every principal
  - persistent latch
- Tests:
  - `tests/test_smoke.py`
  - `tests/test_packaging.py`
  - `tests/test_repo_files.py`
  - `tests/test_coverage_gate.py`
  - `tests/test_license_check.py`

### Phase 1 summary

- `config/`:
  - `types.py`: Duration, CanId, CanData, CanPattern, Identifier, Regex, TimeZone
  - `ops.py`: the operation catalogue
  - `profile.py`, `bench.py`, `policy.py`, `plan.py`: strict pydantic models
  - `loader.py`: YAML with line:col, duplicate-key and alias checks, bool warnings, profile registry
  - `issues.py`: errors with file, path, line:col and a hint
  - `crossval.py`: the POLICY_SPEC §9 rules plus extra checks
  - `canonical.py`: canonical JSON and document hashes
  - `schema.py`: JSON Schema export
- `schemas/*.schema.json`, checked in `scripts/check.py` and CI.
- CLI: `validate`, `init --template sim|scpi-can` and `schema export [--check]`, with global
  `--data-dir/--json/--token`.
- Packaged templates under `benchwarden/templates/`, byte-identical to `examples/`.
- ADR-0013 records config strictness, conservative defaults and the format gaps it closed. The
  matching spec edits are in POLICY_SPEC §3.3, §6.1, §6.5, §8.1 and §9, and ARCHITECTURE §4.
- New runtime dependency: `tzdata`. New dev dependencies: `jsonschema`, `types-jsonschema`.
- Coverage: 96 % overall line+branch; `config/` modules are 91–98 %.

### Phase 2 summary

- `clock.py`: `Clock` protocol, `SystemClock`, `FakeClock` (monotonic + UTC, `advance()`,
  `set_utc()`).
- `errors.py`: the ARCHITECTURE §15 reason and execution codes, `BenchWardenError`,
  `ExecutionError`.
- `core/commands.py`:
  - the command registry: a strict param model per op
  - energizing classification (energizing / neutral / de-energizing / read)
  - `Command` with read-only params
  - `request_hash()` (golden-tested)
- `core/state.py`:
  - `BenchLayout` and `StateEntry` (commanded, measured, unknown, updated_at)
  - immutable `BenchState` with pure `project()`, three-valued `energized_state()` and
    `energized()`
  - `safe_projection()`
- `core/policy/`: the pure engine
  `evaluate(command, state, policy, principal, context, clock, rate_state) -> Evaluation`, in the
  ARCHITECTURE §7 order:
  - `decision`, `context`, `compiled`, `rules`, `limits`, `ratelimit`, `windows`, `interlocks`,
    `modes`, `engine`
  - execute, check and preflight modes
- CLI: `benchwarden policy check` (offline, safe-state projection, exit 0/3, `--json`).
- ADR-0014 records the engine semantics:
  - admin may read but not actuate
  - `runs.windows` gates unattended starts only
  - `runtime.*` / `bench.*` / `catalogue.*` rule ids
  - the new state key `actions.energizing`
  - preflight skips the runtime gates

  The matching spec edits are in POLICY_SPEC §5–§7, ARCHITECTURE §4, §5, §7, §13 and §15, and
  MCP_INTERFACE §1.1.
- `config/bench.py` `param_problem()`: one pure action-param check, shared by load time and the
  engine.
- Hypothesis profiles `default` / `ci` / `nightly` (100 / 300 / 3000 examples), selected with
  `BW_HYPOTHESIS_PROFILE`; the CI workflows set them.
- Coverage: `core/policy/` 100 % line and branch (gate active). `core/state.py`,
  `core/commands.py`, `clock.py`, `errors.py` and `cli/commands/policy.py` are 100 %. Overall
  98.1 % line (97.2 % line+branch). 853 tests.
- NFR-PERF-1: p99 0.14 ms (median 0.04 ms) over 10k seeded commands on the dev Mac; the limit is
  5 ms (15 ms in CI).

### Phase 3 summary

- `ids.py`: `IdFactory` (`ses_`, `apr_`, `run_`, `act_`, `tok_` + 8 hex, injected randomness),
  `is_id()`.
- `core/audit.py`:
  - `AuditWriter`: daily UTC files, genesis (seq 0), plain-hex sha256 chain across files, every
    field on every record (`event` and `details` added)
  - fsync before return for actuation decision/result records and `sync=True`; buffered flush at
    100 records or 1 s (`tick()`, optional flusher thread)
  - single writer (`audit/writer.lock`), `lock_timeout`, broken after any I/O error
    (`AuditUnavailable`), torn last line cut and audited, damaged head refuses to open
  - redaction by key word plus registered secret values
  - `verify()` (issue kinds, first bad seq, `--from` anchor), `export()` (JSON/CSV), `tail()`
- `core/store.py`: SQLite (WAL, `synchronous=FULL`, 0600), migrations via `user_version`, tables
  tokens (hash only), sessions, approvals, plans (immutable), runs, cases, steps, artifacts,
  events; one RLock-guarded connection (documented); compare-and-set status transitions.
- `core/artifacts.py`: `confine()`, `ArtifactStore` (roots `runs/` and `captures/`, atomic
  no-replace writes, sha256, bounded reads of regular files, cursor paging).
- `errors.py`: `AuditUnavailable`, `StoreError`/`StoreConflict`, `ArtifactError`/`ArtifactNotFound`.
- CLI: `benchwarden audit verify|tail|export` (offline, `--data-dir`, `--json`).
- ADR-0015 records the record shape, hash format, writer failure modes, redaction rule, store
  pattern and the artifact roots. The matching spec edits are in ARCHITECTURE §4, §5, §9, §13, §14
  and §16 and MCP_INTERFACE §2.6 and §4 (`artifact_read` no longer reaches the whole data dir).
- Coverage: `core/audit.py` 100 % line and branch (gate active); `core/store.py`,
  `core/artifacts.py`, `ids.py` and `cli/commands/audit.py` 100 %. Overall 98.6 % line
  (98 % line+branch). 1125 tests.

### Phase 4 summary

- `drivers/base.py`: the `PowerSupply`, `RelayBoard`, `CanBus`, `SerialPort` and `ActionRunner`
  protocols (sync, explicit `timeout`), capabilities, value types, `driver_errors()` (DRV-9).
- `drivers/worker.py`: `DeviceWorker` (one thread, priority queue, futures, supervisor
  timeouts, stuck/fail-fast/`needs_reverify`), single-use device-bound `Ticket`s minted by a
  `TicketIssuer` (INV-1 runtime guard).
- `drivers/sim/`: `SimWorld` (physical truth, CC-mode electrical model, OVP/OCP trips, physical
  call log, fault knobs, FakeClock `tick()` or 10 ms ticker); `sim.psu`, `sim.relay`, `sim.can`,
  `sim.serial`, `sim.ecu` (boot, heartbeat, UDS subset, currents, deterministic and seeded
  brown-out, no_boot, stuck_heartbeat, overcurrent, firmware file) and `sim.flasher` (a real
  subprocess).
- `drivers/can_bus.py` (python-can; reader thread, filtered bounded receive, periodic with
  auto-stop, ASC/BLF traces with tx frames), `drivers/scpi_psu.py` (profile templates over a
  `ScpiTransport`; PyVISA), `drivers/serial_port.py` (pyserial), `drivers/modbus_relay.py`
  (pymodbus 3.15).
- `drivers/checks.py`: identity pinning and native-protection programming/verification helpers
  for the P5 executor.
- `drivers/actions.py`: the declared action runner (argv only, whole-element placeholders,
  executable allowlist, confinement, env allowlist, cwd, output cap, timeout/cancel kill of the
  process group).
- `drivers/registry.py`: driver name → factory, missing-extra detection, per-device failures.
- `services/bench.py` `doctor()` and `benchwarden doctor` (read-only).
- Config: `expect_identity` on a driver without an identity is a load-time error (POLICY_SPEC §9
  rule 11).
- Test fixtures: `tests/fixtures/visa/generic_psu.yaml` (pyvisa-sim normal / wrong IDN / OVP
  mismatch / garbage); `tests/unit/drivers/conftest.py` (`sim` fixture with FakeClock and a
  private CAN channel, `Ticker`, `backend`).
- ADR-0016 records the ticket capability, stuck-worker semantics, identity rule, doctor
  placement and the simulator, CAN, action and SCPI details. The matching spec edits are in
  ARCHITECTURE §4, §8.5, §11 and §13 and POLICY_SPEC §3.2 and §9.
- New dev dependency: `types-pyserial`.
- Coverage: every `drivers/` module 98–100 %, `services/bench.py` 99 %. Overall 98.9 % line
  (98 % line+branch). 1391 tests.

### Phase 5 summary

- `core/executor.py`: `Executor.submit`, the ARCHITECTURE §6 pipeline (EXE-1): gates, policy,
  approval resolution and single-use consumption, an fsynced write-ahead decision, dispatch with
  an epoch-stamped ticket, pending keys (unknown until confirmed), state update, result record;
  device checks run inside the pipeline (identity pin, native protection, re-verification);
  DEVICE_FAULT or 3 consecutive failed calls → `driver_fault`; audit failure → deny + latch;
  `action.run` waits in 100 ms polls.
- `core/safety.py`: `SafeStateController` (ordered priority-0 steps, retries, read-back, epoch
  fence, merged triggers, a queued audit that never blocks), the §8.1 state machine, safe-on-boot,
  the persisted latch (store + `latch.json`), admin reset.
- `core/sessions.py`: sessions keyed by principal, aggregated lease records, `ControlLock`,
  `acquire_lock` for live sessions only, the 100 ms `LeaseWatchdog` thread, `handle_expiry`.
- `core/approvals.py`: persisted approvals with summaries, request-hash binding, single use, TTL,
  human admins only, no self-approval, reuse of an identical pending request.
- `core/monitor.py`: the measurement monitor thread (EXE-7).
- `services/bench.py` `BenchRuntime` (composition, boot, service functions, warnings, shutdown)
  and `services/admin.py` `AdminService` (approvals, reset, manual safe-state, mode, lock).
- Store migration 2 (`latch`, `runtime`); worker ticket epochs; the CAN trace reader survives a
  write after stop.
- Tests: unit tests per module, `tests/unit/core/test_executor_races.py` (the review findings),
  `tests/integration/test_runtime.py`, the chaos machine `tests/property/test_chaos.py` (default
  12, CI 200, nightly 5000 examples; 1000 run locally), the executor benchmark
  `tests/perf/test_executor_perf.py`. `scripts/check.py` runs `tests/perf` without coverage.
- A fresh-context review against INV-1…INV-14 and ARCHITECTURE §6–§8 found 1 critical, 5 high,
  7 medium, 5 low findings and 2 nits; all were fixed (ADR-0017 addendum, decisions D1–D4).
- ADR-0017 and its addendum; spec edits in ARCHITECTURE §3, §4, §6, §7, §8.1–§8.4, §8.6, §8.7,
  §14, POLICY_SPEC §7 and TEST_PLAN §1, §4; new import contract `no-admin-via-mcp`.
- Coverage: executor 99.4 % line / 99.3 % branch, safety 98.4 / 95.9, sessions 99.1 / 97.8,
  approvals 100 / 100. 1651 tests in the gate.

### Phase 6 summary

- `mcp_server/`: the `MCPServer` app with the 23 tools of MCP_INTERFACE §2.1–§2.4 and §2.6 as
  thin adapters (`tools/discovery|reads|actuation|session|artifacts.py`, `tools/common.py`), the
  result envelope and §1.2 text lines with output bounding (`envelope.py`), strict tool
  parameters, the resources `benchwarden://bench` and `benchwarden://policy/effective`, the
  prompt `bench_onboarding`, and the bearer middleware (`auth.py`).
- `services/agent.py` (the tools' operations and per-tool `data`), `services/tokens.py`
  (`bwt_<id>_<secret>`, salted hashes, bootstrap admin token 0600, offline creation),
  `services/notify.py` (webhook), `services/traces.py` (ASC captures, trace summaries);
  `BenchRuntime` gains tokens, artifacts, the notifier, policy reload, `record_system` and
  lease-keeping during calls; `AdminService` gains status, show, policy reload and tokens.
- `serve.py`: stdio (with the admin API on 127.0.0.1:7341+) and stateless Streamable HTTP with
  the admin API at `/admin`; JSON logs and banner on stderr; the LAN guard; DNS-rebinding
  protection; `run/server.json`; signals → shutdown safe-state.
- `admin/api.py` (the §13 endpoints plus tokens, `/admin/ui`), `admin/client.py` (urllib), the
  CLI: `serve`, `status`, `approvals list|show|approve|deny`, `reset`, `safe-state`,
  `mode set`, `policy reload`, `lock release`, `token create|list|revoke`.
- `core/sessions.py`: `begin_call`/`end_call` (a call in progress keeps its lease); executor
  `DeviceHealth.details` (programmed OVP/OCP for `bench_describe`).
- Tests: `tests/mcp_server/` (in-memory client, HTTP app), `tests/contract/` (snapshot
  `tools.json`, annotations, descriptions, INV-5), `tests/e2e/` (subprocess stdio and HTTP,
  TEST_PLAN §6 steps 1–8, stdout cleanliness, CLI exit codes, INV-14 grep),
  `tests/unit/services/`, `tests/unit/cli/test_cli_admin.py`, `tests/unit/test_serve.py`.
- ADR-0018; spec edits in MCP_INTERFACE §1, §2.1, §2.2, §2.3, §6 and ARCHITECTURE §3, §4, §8.3,
  §12, §13, §14; TEST_PLAN §1.
- No new runtime dependency (`httpx2`, used only by tests, comes with `mcp`).

### Phase 7 summary

- `core/runs/`: `model.py` (run/case/step statuses, `ExpandedPlan`), `expand.py` (matrix ×
  repeat, first variable slowest, typed placeholders, limits, plan hash), `preflight.py`
  (projected-state walk from the safe projection, per-step decisions, observation steps and
  captures checked as reads, approvals needed, duration/energized estimates, `run.start`),
  `runner.py` (setup → cases → teardown; every step through `Executor.submit`; observation
  steps; per-step timeouts; retry/recover/flaky; `on_infrastructure_error`; stop requests;
  per-attempt captures), `classify.py` (classifications, signatures), `compare.py` (RUN-13).
- Executor: `decide_run_start`, `start_trace`/`stop_trace` (audited), `sample`,
  `capture_allowed`. Approvals: `request_plan` (kind `plan`, bound to plan hash + unattended +
  deadline, `approvals.plan_ttl`).
- `core/reports/`: `render.py` (canonical JSON, Jinja2 Markdown/HTML with the disclaimer,
  safety statistics from the audit range, failure groups, CAN trace summaries), `stats.py`
  (RPT-3), `cantrace.py` (moved from services). `services/traces.py`: `DbcDecoder` (DRV-13).
- `services/runs.py`: `RunService` (validate, start, plan approvals with re-preflight,
  scheduler thread, lock acquire/transfer, final `run_end`/`run_deadline` safe-state, watchdog
  check for deadlines and approval expiry, restart recovery, abort, status/list/report/failures/
  compare) and `Offline` (CLI access to the data dir). `BenchRuntime` composes it.
- MCP: the 8 run tools (`tools/runs.py`; 31 tools in total), resources
  `benchwarden://runs/{run_id}/report` and `.../artifacts/{path}`, prompts
  `overnight_regression` and `triage_run`. Admin API: `GET /admin/runs/{id}`,
  `POST /admin/runs/{id}/abort`, `POST /admin/runs/{id}/report`. CLI: `runs list|show|abort`,
  `report`, `stats`.
- Tests: `tests/unit/runs/`, `tests/unit/reports/` (golden files in `tests/fixtures/reports/`),
  `tests/integration/test_runs.py` (sim, real time), `tests/mcp_server/test_run_tools.py`,
  `tests/unit/cli/test_cli_runs.py`, `tests/unit/services/test_dbc.py`, E2E steps 9–12 over both
  transports. `core/runs/` joined the 95 % coverage gate.
- ADR-0019; spec edits in ARCHITECTURE §4, §10.1, §10.4, §10.5, §13 and MCP_INTERFACE §3, §4.
- No new runtime dependency (Jinja2 was already pinned; cantools stays an optional extra).

### Phase 7 addendum summary (ADR-0020)

- `src/benchwarden/analysis/`: the pure CAN-trace and DBC package (frozen dataclasses with
  `to_dict()`; no clock, I/O or logging; inputs are text/bytes/file-like): ASC, BLF and CSV
  loading (streaming, bounded), `to_asc`, DBC helpers (cantools, lazy), `summarize_trace`
  (the unchanged `can_trace_summary` shape) and `triage_trace` (error frames, missing/late
  cyclic messages, absent DBC messages, DLC mismatches, unknown ids, bus load, heuristic
  counter/checksum breaks; each finding with its timestamps and frame indices).
- `core/reports/cantrace.py` removed; `services/traces.py` is the file I/O around the package;
  reports, captures, `can_trace_summary` and `can_read` decoding call into it.
- Enforcement: import-linter contract `analysis-is-pure` (7 contracts),
  `tests/unit/analysis/test_purity.py` (stdlib allow-list + `can`/`cantools`), `analysis/` in
  the 95 % coverage gate.
- Golden corpus `tests/fixtures/analysis/` (synthetic ASC/BLF/CSV, our own DBC, `cases.json`,
  canonical expected JSON, README) for other runtimes (the web repo, Pyodide).
- No requirement, invariant or MCP contract change.

### Phase 8 summary (ADR-0021)

- `benchwarden demo [--out DIR] [--keep] [--json]` (`src/benchwarden/demo/`): DEMO.md scenes
  1-9 through the MCP client on the packaged sim bench, about 45 s; `python -m benchwarden`.
- README (positioning, 60-second demo, executable quickstart, safety model, limitations and
  residual risks, disclaimer, roadmap); `scripts/quickstart_check.py` runs the quickstart
  verbatim from a wheel in a fresh venv.
- Generated references `docs/reference/` (bench, policy, plan, profile from the schemas; MCP tools
  from the live registry; CLI from the command tree) with `scripts/gen_docs.py --check` in the
  gate and CI; `docs/HARDWARE.md` (SCPI PSU, SocketCAN/Vector/PEAK, profiles and the validation
  protocol, systemd, Windows service); `docs/THREAT_MODEL.md`.
- systemd `sd_notify` (`services/sdnotify.py`): READY, STOPPING, WATCHDOG from the lease
  watchdog thread.
- `tests/soak/` (chaos machine + real-time plan runs + RSS); it found and P8 fixed a leak: the
  safe-state audit writer thread was never stopped (`SafeStateController.close()`).
- SEC-5 network guard (`tests/netguard/`, audit hooks in the demo and its server); CI: the demo
  as the e2e job, wheel install + demo + quickstart + CycloneDX SBOM in the build job, docs
  freshness, nightly chaos, 1-hour soak and mutation testing (`[tool.mutmut]`,
  `scripts/mutation_score.py`).
- Version `0.1.0rc1`; CHANGELOG `[0.1.0rc1]`. Not tagged, pushed or published.

### Release blockers (DoD, REQUIREMENTS §4)

| Item | What is missing | Who |
|---|---|---|
| NFR-REL-1 / DoD 4 | The 12-hour soak (`BW_SOAK_HOURS=12 uv run pytest -m soak tests/soak -s`), recorded here. First full attempt 2026-11-10: stopped after 1.5 h / 15,260 chaos examples / 10 plan runs on the finding of item 53 (fixed, ADR-0028). Rerun started 2026-11-11 after the fix. | Owner |
| NFR-USE-1 / DoD 4 | The quickstart timed with a real Claude Code (≤ 5 min), recorded here. The scripted check passes. | Owner |
| NFR-PORT-1 / DoD 1 | Done: the CI matrix (ubuntu + windows × 3.11-3.13) passes since 10 Dec 2026. CI uses GitHub's `ubuntu-latest` and `windows-latest` images, not Windows 10/11 desktops. | n/a |
| DoD 5 | Tag `v0.1.0` (after the items above). | Owner |
| DoD 6 | Done for the release candidate: 0.1.0rc2 is on PyPI and in the MCP Registry (14 Dec 2026, `release.yml`). 0.1.0 itself follows the items above. | Owner |
| PRD header | Name/trademark check for "BenchWarden". | Owner |
| SEC-7 | Enable GitHub private vulnerability reporting when the repository is published. | Owner |
| Publishing | `[project.urls]` set 2026-11-25 (benchwarden.dev, github.com/benchwarden/benchwarden); README links absolute (PyPI shows them); push the repository before publishing; absolute links in the README for PyPI; classifier `Development Status` for 0.1.0. | Owner |
| Going public | Done 2026-11-10: commit author name rewritten (e-mail kept), the build prompts (`KICKOFF_PROMPT.md`, `START_HERE.md`) moved to the private application folder, the pricing hypotheses cut from `docs/PRD.md` §11; `CLAUDE.md` stays (it is the contributor guide for AI-assisted work). Still to decide: the GitHub organisation, the website domain, a fallback security contact in SECURITY.md. | Owner |
| Artifacts | Publish only artifacts built by CI from the tagged commit (the local `dist/` was removed because it predated the fixes). | Owner |

### Hardening after the Phase 8 audit (ADR-0022)

- Long `can.read`/`serial.read` end within 50 ms when a safe-state pass fences their epoch
  (PSU-off during an 8 s read: 7.7 s → < 1 s); device checks run in the decision's epoch;
  protection is re-programmed after a policy change; an allowed `psu.set` without maxima is a load
  error; `psu.set` setpoints are read back (clamping or rounding → `DEVICE_FAULT`); I/O errors
  count toward the driver fault; batch-file actions are refused; capture audit failures fail
  closed.
- Docs: the admin path (README, HARDWARE.md §8, THREAT_MODEL T19) and the `session_release`
  residual risk.
- Tests: one regression test per finding (`tests/unit/core/test_executor_races.py`,
  `test_executor.py`, driver and config tests); the chaos machine runs small plans with aborts
  and checks read and monitor jobs never actuate; CI runs the benchmarks without coverage.

### Bench console v2 (2026-12-07, ADR-0038; merged into release-track on 2026-12-09)

- The console at `/admin/ui` is rebuilt from the platform design in TypeScript and Vite
  (`console/`), built into the wheel (`src/benchwarden/admin/ui/dist/`, checked by
  `scripts/console_build.py --check` without Node). Eight views: Today, Bench, Live run,
  Boards, Findings, Report, Insights, Device models (a labelled preview).
- The bench API v1 (`docs/ADMIN_API.md`): `api_version` in `/status`, `/bench`, `/overview`,
  `/insights`, `/audit`, `/events` (SSE), revisions, findings, finding decisions, the revision
  report (HTML, CSV, JSON), tickets and the two-person sign-off. No MCP tool reaches any of them
  (contract tests).
- Board revisions with one test basis per revision; SN-B ships rev-b and rev-c with a
  simulator variant each; `board run --revision LABEL`.
- Findings derived from job results (fail, new fail, near limit, flaky, not tested); decisions
  bound to verdict and measured value; a tamper-evident sign-off (validated, then released by
  another named person) that freezes the report and the decisions with their SHA-256.
- Tests: Python unit and e2e tests per route and for the derivation; Vitest for the console
  (180 tests). The console's JavaScript now has automated tests; the "Design pass" note below
  is about the old console.
- Browser check (manual, not in `check.py`): `node scripts/verify_console.mjs --origin <url>
  --token-file <path> --setup-sn-b` against a served sim bench. `--setup-sn-b` imports the
  example and validates rev-b, then rev-c, with the canned model through the admin API. It checks
  every view at 1440 × 900 and 360 × 780, light and dark: no console error, no CSP violation, no
  page wider than the window. On 7 Dec 2026 it found four layout defects (pages wider than the
  window at 360 px and on Live run at 1440 px), fixed in `console/src/style.css`; then
  `console check passed`.
- Operators: after upgrading, revoke any older bootstrap admin token (HARDWARE.md §8).
- Out of scope, recorded in ADR-0038: the agent chat, per-job evidence series, revision import
  from a path.
- Full audit fixes (7 Dec 2026): sign-off and decisions refuse a stale view (the job or the
  finding changed since it was read); the example import waits for a running validation and is
  staged; blocking admin routes (safe-state, reset, run report, audit, boards, jobs) run off the
  event loop; `/bench` gains `model_available` and the simulated board's `sim_variant`; a
  stored job shows the documents it read and its test basis (spec §5, "facts the agent read");
  a job's agent token is revoked when the job ends.
- Bench call timeout (9 Dec 2026, Rulings 42 and 43): the MCP handshake and each MCP call of
  a board job wait at most 60 s (`Options.call_timeout_s`). No answer stops the job with "The
  bench did not answer <tool> within 60 s." and exit code 4. A stuck `run_status` first asks
  for `run_abort`. After a stuck `run_start`, the job lists the runs and aborts any new one of
  its agent and plan that is not final. The bearer checks of MCP and the admin API run on a
  worker thread. Tests: `tests/unit/board/test_bench_timeout.py`,
  `tests/mcp_server/test_auth_off_the_loop.py`.
- Open: `run_report` re-reads the whole audit log on each call (each JSON page too), so a very
  large audit log brings it close to the 60 s call limit. A date-bounded read is a later item.

### Boards in the console (2026-11-13, ADR-0031)

- The console's Boards area runs the validator in-process on the server's own bench: import or
  register a board, validate, approve the plan inline, follow the six steps live, download the
  report (`services/boards.py`, admin routes `/boards...`, `admin/ui`). The demo video is a
  recording of it (`benchwarden-application/video/record.mjs`, private repository).
- Found on the way: a relative `--data-dir` broke the emulated firmware (relative image path for
  QEMU); fixed with a regression test.
- e2e: `tests/e2e/test_board_console.py` (import, validate with the canned model, approve as the
  human admin, verdicts, report, no token in the job).

### The validator reads real board files (2026-11-12, ADR-0030, MVP Phase C)

- PDF datasheets (pypdf, page headings, scans refused with an OCR hint) and KiCad `.net`
  netlists (parts and nets tables, `board/netlist.py`) load next to Markdown; one document is
  cut at 1 MB with a marker, the set must fit 1.5 MB, 400 PDF pages at most; every cut is
  visible to the model and to the engineer.
- Credentials: BenchWarden's own key lookup (env, `./.env`) first, then the SDK's sources
  (`ANTHROPIC_AUTH_TOKEN`, `ant auth login`); default model `claude-opus-5-5`.
- Not done: the first run against the real model. The repository and this machine hold no
  Anthropic credentials (no `ANTHROPIC_API_KEY`, no `.env`, no `ant` CLI); the owner runs
  `benchwarden board run` on the SN-B example with a key and records the result here.

### Real firmware in the loop (2026-11-11, ADR-0029, MVP Phase B)

- `sim.sensor_node` gains `firmware:`: an ESP32 emulator (Espressif's QEMU fork by default,
  esp-emu as the second target) runs a real flash image as the board's microcontroller, started
  with the board's power and killed with it; UART0 relayed to the bench's console
  (`drivers/sim/emulator.py`, the second module that starts processes, argv only).
- `firmware/sn-b/`: the SN-B firmware (ESP-IDF, C), built in Docker; the merged 2 MB image ships
  gzipped with the example (`examples/sensor-node-bench/firmware/`, packaged copy). Image hashes
  in `firmware/sn-b/README.md`.
- `benchwarden board demo --firmware`; `bench-firmware.yaml` in both example locations;
  SN-B-REQ v3 adds REQ-FW-01 (`version` answers the 2.1.0 release). The modelled firmware passes
  it, the shipped image (2.1.0-rc1) fails it: the finding real firmware adds. REQ-BOOT-01 fails
  under emulation (boot about 1.1 s on a laptop vs 500 ms), documented in docs/EMULATION.md.
- Measured on the owner's Intel Mac with QEMU 9.2.2 (esp-develop-20261109): UART port open
  0.27 s after start, boot line 0.81 s later, protocol answers < 5 ms, selftest 0.29 s.
- Tests: stand-in emulator in `tests/fixtures/sim/fake_emulator.py` for the driver; real QEMU
  in the `emulator`-marked e2e test (skips without the binary) and a CI job that installs it.
- Not done: esp-emu's host control socket (ADC/GPIO from the bench), real instruments (Phase B2).

### The board validator in the core (2026-11-09, ADR-0027)

- `benchwarden-validator` (prototype `bwvalidate`) merged into this package as `benchwarden.board`
  with the CLI group `benchwarden board run|demo`. One install runs the whole flow; `demo`
  validates the packaged SN-B example on the simulated bench in about 20 s with the FAKE MODEL.
- Optional extra `board` (`anthropic>=1.0`); the SDK is imported lazily. `BENCHWARDEN_ENV_FILE`,
  `BENCHWARDEN_MODEL`, `BENCHWARDEN_EFFORT`; the key from `ANTHROPIC_API_KEY` or `./.env`.
- The bench server is this interpreter's own `benchwarden serve`; design system and report layout
  are read from the package. `benchwarden.board` is in the `cli-no-dispatch` import contract.
- Tests: `tests/unit/board/` (guards, analysis, report golden files, model client with a fake SDK,
  documents and plan YAML, packaged example) and `tests/e2e/test_board.py` (SN-B verdicts on the
  sim bench, the generic sim bench without a meter, `board demo` through the Typer app).
- Still a prototype: simulated board only, fake model only so far, Markdown documents only.

### AI validation engineer and the multimeter (2026-11-07, ADR-0025)

- **Product direction (owner, 2026-11-07).** BenchWarden becomes an AI validation engineer that
  owns the whole hardware validation flow. The first workflow is validating a new board revision.
  Concept: the private concept notes. The validator was prototyped in
  a prototype repository (archived) and merged here on 2026-11-09 (ADR-0027, `benchwarden board`).
- **New here:**
  - the `dmm` device with `dmm.measure` and the `dmm_measure` tool (32 MCP tools);
  - `sim.sensor_node`;
  - `examples/sensor-node-bench`.

  DRV-14 (SHOULD) is done, tested by:
  - `tests/unit/{policy/test_dmm,core/test_executor_dmm,drivers/test_sim_sensor_node,runs/test_dmm_steps,config/test_dmm_config}.py`
  - `tests/mcp_server/test_dmm_tool.py`
  - `tests/integration/test_sensor_node.py`
  - `test_oracle_agrees_on_dmm_measure`

  MCP-2 now counts 32 tools (`test_exactly_the_documented_tools`).
- **Expected result of the SN-B reference plan:** REQ-PWR-01, -03, -06 and -07 FAIL (two planted
  faults, each breaking two requirements), REQ-CLK-01 not testable, the rest PASS.
- **Known gaps:** no real (SCPI) meter driver yet, because the profile format covers power
  supplies only; `run_report` does not expose step-level values (the validator reads the store
  read-only).

### Trace Triage (product front door, docs/tools/TRACE_TRIAGE.md)

- **Owner direction (2026-10-10).** The guardrail runtime is not what an everyday engineer picks
  up. The front door is now "why did my test fail?" for ECU validation engineers: a browser tool
  with nothing to install, and an AI explanation through our own server that only ever receives
  the findings.
- **This repo:**
  - `analyze_failure`, `sample_inputs`, the test-log parser and the `FailureReport` schema;
  - 6 golden reports (sample, no DBC, no reference, no test log, manual time, passing run);
  - 18 hostile test-log and trace cases;
  - the wheel and Pyodide checks.

  Runtime: 1M + 1M frames with a DBC take 20.7 s on CPython, 1.8x `analyze_trace`.
- **Web repo: the benchwarden-tools repository** (not pushed, not deployed):
  - Vite, TypeScript and Preact, with self-hosted Pyodide 314.0.7 and the analysis wheel in a Web
    Worker (sample analysis in about 2.5 s, 0 third-party requests);
  - the result page from the spec;
  - `/api/explain` (Vercel function, `claude-opus-5`, sanitised findings only, no storage);
  - SEO landing content.
- **Ask your trace (§7):**
  - the engine `benchwarden.analysis.ask` in this repo;
  - the chat UI and `/api/ask` in the web repo (one model call per request, tools run in the
    browser, a scripted fake model for keyless local use);
  - checked end to end in a browser (4 tool rounds per question, plots, 0 third-party requests);
  - not yet run against the real model: prompt tuning, latency and cache hit rate are untested.
- **Workspace redesign (2026-10-12).** The web tool is now a guided workspace:
  - Start: one drop zone and a 3-sample gallery.
  - Conversation on the left: verdict, the AI's plain-words story after a one-time consent, the
    timed story, questions.
  - Live canvas on the right: synced lanes, signal plots with the passing run as a ghost line,
    shared crosshair, brush zoom.

  This repo added:
  - the samples `busoff` and `flash` (`SAMPLES`, `sample_inputs(case)`);
  - `reference_points` and the `on_stage` hook;
  - plots for message-level causes.

  Explain v2 returns a structured, cited story. Stored sample explanations still need the
  owner's key.
- **Open for the owner:**
  - Vercel project and `ANTHROPIC_API_KEY` with a spend limit;
  - a domain (`SITE_URL`);
  - a KV store or firewall rule for real rate limits;
  - the model choice (`EXPLAIN_MODEL`).

### Pre-tools audit and fixes (ADR-0024)

- **Audit.** A four-track audit ran on 2026-10-08 (safety, security, free-tools readiness,
  public readiness), and every finding was reproduced. The fixes:
  - **Safety:** safe-state first on shutdown; abort and shutdown kill a running action; audit
    I/O times out after 5 s and then fails closed; a default run deadline of
    `runs.max_duration`; the run-end pass always runs; at most 16 pending approvals per
    principal.
  - **Security:** bounded tool input and output, a 1 MiB body limit, a Host allow-list on every
    listener, CLI escaping, CSV formula neutralising, `allow_leading_dash`, no non-finite
    numbers, owner-only files, no-store admin responses.
  - **Analysis:** stdlib only, bounded readers and DBC parser, limits, cancel, corrected
    heuristics, versioned schemas, a standalone wheel, a nightly Pyodide check.
  - **Repo:** copy, metadata, community files.
- **Tests:**
  - `tests/integration/test_runs.py::test_shutdown_during_a_long_action_reaches_the_safe_state_first`,
    `::test_abort_interrupts_a_long_action`, `::test_a_run_without_a_deadline_gets_runs_max_duration`,
    `::test_a_forced_deadline_pass_is_followed_by_the_run_end_pass`
  - `tests/integration/test_runtime.py::test_a_hung_audit_disk_fails_closed_within_the_io_timeout`
  - `tests/unit/audit/test_durability.py::test_a_hung_fsync_*`, `::test_a_waiter_behind_a_hung_fsync_fails_closed_too`
  - `tests/unit/core/test_approvals.py::test_pending_approvals_per_principal_are_capped`
  - `tests/unit/core/test_executor.py::test_too_many_pending_approvals_is_an_audited_deny`
  - `tests/mcp_server/test_bounds.py`
  - `tests/unit/cli/test_cli_untrusted_text.py`
  - the analysis hostile corpus (`tests/fixtures/analysis/hostile.py`), `test_dbc_differential.py`, `test_purity.py`
  - `tests/test_analysis_wheel.py`
- **T-INV11-injection** now also requires the default refusal of option-like values; every value
  still reaches the child as one argv element.
- **Open (hardware only):** long device-check and monitor jobs (6 s budgets) can delay a
  safe-state step (audit finding 7).

### Design pass (ADR-0023)

- Design system v0.1 in `docs/design/`; packaged copies in `src/benchwarden/design/` (byte-identical,
  tested) with self-hosted OFL fonts.
- `/admin/ui` is a console on the existing admin API:
  - overview, approvals, runs and tokens;
  - latch banner with a typed reset;
  - Approve once / Reject (the API verb stays `deny`);
  - dark and light themes;
  - a strict CSP with no inline code, its assets served from `/admin/ui/static/`.
- `report.html`: light, A4 print, glyph-and-word badges (reads in greyscale). JSON and Markdown
  reports are unchanged.
- CLI: verdict words coloured on a TTY only (`NO_COLOR`, `TERM=dumb`, pipes and `--json` stay
  plain).
- Copy: the tagline reads "limits the agent can't override".
- Tests:
  - `tests/test_design_assets.py`
  - `tests/unit/cli/test_cli_colour.py`
  - `tests/unit/reports/test_render.py::test_every_status_has_a_badge`, `::test_html_report_is_self_contained`, `::test_html_report_formats_values`
  - `tests/mcp_server/test_http_app.py::test_admin_ui_csp_allows_no_inline_code`, `::test_admin_ui_static_files`, `::test_admin_ui_static_serves_only_the_allow_list`
- Checked visually in headless Chrome:
  - console in dark and light, at 1280 px and 360 px;
  - approve and reject on live approvals, and the latch banner from a real lease expiry;
  - the typed reset;
  - report on screen, at 360 px, in A4 print and in greyscale.
- Not covered by automated tests: the console's JavaScript (the stack has no browser test runner).
  (This was the old console; console v2 has Vitest tests and a browser check, ADR-0038.)

## Safety invariants

Test IDs are from TEST_PLAN §3. Implemented so far:
- the import-linter groundwork for T-INV1-contract (P0)
- T-INV8-config (P1)
- T-INV9-ratings (P1)
- T-INV3-prop, T-INV4-prop (engine part) and T-INV10-unknown (P2)
- writer-level groundwork for INV-2 and INV-14 (P3)
- T-INV1-ticket, T-INV11-injection, T-INV11-traversal; worker-level T-INV8-preempt; driver-level
  halves of T-INV9-ovp-ok / -ovp-mismatch (P4)
- T-INV1-prop, T-INV2-order/-auditfail, the INV-4 sim part, T-INV5 (all but -tools), T-INV6 (all
  but -eof, -deadline, -run-end), T-INV7, T-INV8, T-INV9, executor-level INV-10, T-INV13 for
  sessions (P5)

| ID | Invariant | Phase(s) | Test IDs | Status |
|---|---|---|---|---|
| INV-1 | Single choke point | P0 (contract), P4–P5 | T-INV1-contract, T-INV1-ticket, T-INV1-prop | done for P5: contract (`.importlinter`), T-INV1-ticket (`tests/unit/drivers/test_worker.py`), T-INV1-prop (`tests/property/test_chaos.py`: every queued job authorized by request hash, every physical call inside a worker job) |
| INV-2 | Write-ahead audit | P3, P5 | T-INV2-order, T-INV2-auditfail | done: T-INV2-order (`tests/unit/core/test_executor.py::test_write_ahead_record_is_on_disk_before_the_physical_call`, `test_durability.py`), T-INV2-auditfail (`tests/unit/core/test_executor.py::test_audit_failure_denies_and_latches`, `tests/unit/core/test_executor_races.py::test_audit_failure_while_consuming_an_approval_latches`, `tests/integration/test_runtime.py::test_a_failing_audit_flush_triggers_safe_state`) |
| INV-3 | Default deny | P2 | T-INV3-prop | done: `tests/property/test_policy_props.py::test_inv3_default_deny`, `::test_inv3_default_deny_on_sim_policy`, `::test_inv3_unknown_entities_denied`, `::test_oracle_agrees_on_allowed_commands` (non-vacuity) |
| INV-4 | Deny, never clamp | P2, P5 | T-INV4-prop | done: engine part (`test_policy_props.py::test_inv4_out_of_range_denied_and_values_never_altered`); sim part (`tests/unit/core/test_executor.py::test_allowed_set_reaches_the_device_with_exact_values`, `::test_out_of_range_is_denied_and_the_device_untouched`; chaos setpoint invariant) |
| INV-5 | Approval integrity | P5–P6 | T-INV5-tools, T-INV5-self, T-INV5-agent, T-INV5-hash, T-INV5-ttl, T-INV5-reuse, T-INV5-reeval | done: T-INV5-tools (`tests/contract/test_tools_contract.py::test_no_tool_can_approve_reset_change_mode_or_reload`; import contract `no-admin-via-mcp`), T-INV5-self (`tests/unit/core/test_approvals.py::test_self_approval_is_refused`), T-INV5-agent (`::test_only_human_admins_approve`; `tests/mcp_server/test_http_app.py::test_admin_endpoints_need_a_human_admin`), T-INV5-hash (`tests/unit/core/test_executor.py::test_approval_is_bound_to_the_request`), T-INV5-ttl (`::test_expired_approval`), T-INV5-reuse (`tests/unit/core/test_approvals.py::test_consume_is_single_use_and_audited`), T-INV5-reeval (`tests/unit/core/test_executor.py::test_approval_is_re_evaluated_at_use`); plan approvals (`tests/unit/core/test_approvals.py::test_plan_requests_are_bound_and_reused`, `tests/integration/test_runs.py::test_plan_approval_denied_or_expired_rejects_the_run`, `::test_re_preflight_at_approval`) |
| INV-6 | Safe-state triggers | P5–P7 | T-INV6-boot, -shutdown, -eof, -lease, -deadline, -fault, -audit, -monitor, -manual-admin, -manual-agent, -session-end, -run-end | done: -boot (`tests/unit/core/test_safety.py::test_safe_on_boot_turns_an_energized_bench_safe`), -shutdown (`tests/integration/test_runtime.py::test_shutdown_runs_safe_state_and_flushes`), -lease (`tests/integration/test_runtime.py::test_lease_expiry_while_holding_an_energized_bench`), -fault (`tests/unit/core/test_executor.py::test_three_consecutive_timeouts_latch`, `tests/unit/core/test_executor_races.py::test_failed_reverification_while_energized_latches`), -audit (`tests/unit/core/test_executor.py::test_audit_failure_denies_and_latches`), -monitor (`tests/unit/core/test_monitor.py::test_front_panel_change_to_20_v_latches`), -manual-admin (`tests/integration/test_runtime.py::test_manual_admin_safe_state_does_not_latch`), -manual-agent (`tests/integration/test_runtime.py::test_e_stop_by_an_agent_latches`), -session-end (`tests/integration/test_runtime.py::test_session_release_with_safe_state`), -eof (`tests/e2e/test_e2e.py::test_e2e_over_stdio`, `tests/unit/test_serve.py::test_stdio_eof_expires_the_lease_and_safes_an_energized_bench`), -deadline (`tests/integration/test_runs.py::test_deadline_exceeded`), -run-end (`tests/integration/test_runs.py::test_startup_regression_has_exactly_one_flaky_case`, `::test_abort_runs_the_teardown_then_a_non_latching_safe_state`, `::test_a_crashing_runner_still_ends_in_the_safe_state`) |
| INV-7 | Latch (persistent, ADR-0012) | P5 | T-INV7-latch, T-INV7-restart | done: T-INV7-latch (`tests/unit/core/test_executor.py::test_latched_bench_denies_actuation_but_allows_reads`, `tests/unit/core/test_executor_races.py::test_no_reverification_writes_while_latched`, chaos), T-INV7-restart (`tests/unit/core/test_safety.py::test_boot_re_enters_a_persisted_latch`, `::test_a_latch_survives_a_restart_through_the_file_alone`, `::test_the_more_severe_stored_latch_wins_at_boot`, `tests/integration/test_runtime.py::test_a_latch_survives_a_restart`) |
| INV-8 | Safe-state privileged and constrained | P1, P4–P5 | T-INV8-config, T-INV8-auditdown, T-INV8-preempt | done: T-INV8-config (P1), T-INV8-auditdown (`tests/unit/core/test_safety.py::test_safe_state_completes_with_the_audit_down`, `::test_a_hung_audit_disk_never_delays_safe_state`), T-INV8-preempt (`tests/unit/core/test_safety.py::test_safe_state_preempts_queued_jobs_and_fences_them`, `tests/unit/core/test_executor.py::test_a_command_decided_before_safe_state_never_runs_after_it`, `tests/unit/core/test_executor_races.py::test_e_stop_is_not_queued_behind_a_waiting_action`) |
| INV-9 | Limits within ratings, hardware-backed | P1, P4–P5 | T-INV9-ratings, T-INV9-ovp-ok, T-INV9-ovp-mismatch, T-INV9-ovp-off, T-INV9-reverify | done: T-INV9-ovp-off (`tests/unit/core/test_executor.py::test_protection_that_is_switched_off_disables_the_device`), T-INV9-ratings (P1), T-INV9-ovp-ok (`tests/unit/core/test_executor.py::test_first_actuation_programs_and_verifies_native_protection`), T-INV9-ovp-mismatch (`tests/unit/core/test_executor.py::test_ovp_read_back_mismatch_disables_the_device`), T-INV9-reverify (`tests/unit/core/test_executor.py::test_re_verification_every_interval_while_energized`, `tests/unit/core/test_executor_races.py::test_failed_reverification_while_energized_latches`, `::test_device_checks_run_inside_the_pipeline_whatever_was_predicted`); chaos: OVP programmed whenever the output is on |
| INV-10 | Unknown is unsafe | P2 | T-INV10-unknown | done: T-INV10-unknown (P2 engine properties and truth tables); executor: `tests/unit/core/test_executor_races.py::test_a_command_in_flight_makes_its_keys_unknown_for_others`, `::test_an_interlock_never_builds_on_a_command_that_has_not_run`, `::test_a_fenced_command_leaves_its_keys_unknown`; chaos transition check |
| INV-11 | No agent-controlled execution | P4 | T-INV11-injection, T-INV11-traversal | done: `tests/unit/drivers/test_actions.py::test_injection_strings_stay_one_argv_element` (11 strings incl. `; rm -rf /`, `$(...)`, backticks, `--x=y`), `::test_bad_file_params_are_refused`, `::test_symlink_leading_out_of_the_allowed_dir_is_refused`, `::test_symlink_to_a_file_with_another_extension_is_refused`, `::test_embedded_placeholder_is_refused`, `::test_executable_must_be_listed_literally`, `::test_only_allowlisted_environment_reaches_the_child`; artifact paths: `tests/unit/core/test_artifacts.py` (P3) |
| INV-12 | Plans bounded and re-checked | P7 | T-INV12-preflight, T-INV12-recheck | done: T-INV12-preflight (`tests/unit/runs/test_preflight.py::test_a_step_over_the_limit_is_denied_and_the_plan_invalid`, `::test_the_walk_projects_state_through_interlocks`, `::test_recover_steps_and_teardown_are_checked`; `tests/integration/test_runs.py::test_rejections`, `::test_re_preflight_at_approval`), T-INV12-recheck (`tests/integration/test_runs.py::test_a_policy_tightened_mid_run_denies_the_step`: the sim never sees the value; `tests/unit/runs/test_runner.py::test_a_denied_step_is_policy_denied_and_stops_the_run`); bounds: `tests/unit/runs/test_expand.py::test_limits` |
| INV-13 | Exclusive control | P5, P7 | T-INV13-lock | done: sessions T-INV13-lock (`tests/unit/core/test_sessions.py::test_at_most_one_holder_under_contention`, `::test_only_a_live_session_can_take_the_lock`, `::test_release_and_acquire_race_never_leaks_the_lock`, `tests/unit/core/test_executor.py::test_two_principals_racing_for_the_bench`, `tests/unit/core/test_executor_races.py::test_an_ended_session_cannot_take_the_lock`; chaos lock invariant); runs: `tests/integration/test_runs.py::test_another_holder_blocks_the_start_and_a_queued_run_waits`, `::test_the_starters_lock_is_handed_to_the_run` |
| INV-14 | No secrets leak | P3, P6 | T-INV14-secrets | done: T-INV14-secrets (`tests/e2e/test_e2e.py::check_no_secrets` over tool outputs, server stderr, audit, server.json and state.db, for agent and admin tokens, in both e2e runs); `tests/unit/services/test_tokens.py::test_tokens_never_reach_the_audit`, `::test_only_a_salted_hash_is_stored`; redaction (P3) |

## Requirements

All 141 requirements from `docs/REQUIREMENTS.md`: 123 MUST, 16 SHOULD, 2 COULD. The phase comes
from REQUIREMENTS.md. For the non-functional requirements, which have no phase column there, the
phase was assigned in P0. `tests/test_repo_files.py::test_status_tracks_every_requirement` fails if
a requirement is missing here.

### Configuration

| ID | Priority | Phase | Status | Test IDs |
|---|---|---|---|---|
| CFG-1 | MUST | P1 | done | `tests/unit/config/test_models.py` (examples, kind/version, unknown fields, strictness), `tests/unit/config/test_loader.py` |
| CFG-2 | MUST | P1 | done | `tests/unit/config/test_error_messages.py` (18 snapshots), `tests/unit/config/test_loader.py::test_error_points_at_value_line_and_column` |
| CFG-3 | MUST | P1 | done | `tests/unit/config/test_crossval.py::test_invalid_fixture` (29 fixtures in `tests/fixtures/config/invalid/`), `::test_every_rule_has_a_fixture` |
| CFG-4 | MUST | P1 | done | `tests/unit/config/test_types.py` |
| CFG-5 | MUST | P1 | done | `tests/unit/config/test_schema.py`, `tests/unit/cli/test_cli_schema.py`; `scripts/check.py` schema step |
| CFG-6 | SHOULD | P1 | done | `tests/unit/config/test_loader.py` (line:col), `tests/unit/config/test_error_messages.py` |
| CFG-7 | MUST | P1 | done | `tests/unit/config/test_hashing.py`, `tests/unit/config/test_canonical.py` |
| CFG-8 | MUST | P6 | done | `tests/mcp_server/test_http_app.py::test_policy_reload` (valid → swapped + `policy_change` audited; invalid → kept; bench changed → refused); `tests/unit/cli/test_cli_admin.py::test_safety_mode_lock_and_policy` |
| CFG-9 | MUST | P1 | done | `tests/unit/config/test_loader.py::test_unquoted_on_in_free_metadata_warns` and siblings |
| CFG-10 | MUST | P4 | done (the `verified` flag in `bench_describe` follows with the MCP tool in P6; `doctor` already shows it) | `tests/unit/config/test_profiles.py`, `tests/test_packaging.py::test_packaged_profiles_match_examples`, `tests/unit/cli/test_cli_doctor.py::test_real_bench_reports_each_device` |

### Policy engine

| ID | Priority | Phase | Status | Test IDs |
|---|---|---|---|---|
| POL-1 | MUST | P2 | done | `tests/property/test_policy_props.py::test_determinism`; `tests/unit/policy/test_purity.py` (imports, clock reads, globals); `tests/unit/policy/test_evaluation.py::test_inputs_are_not_mutated`, `::test_reads_clock_once`; import-linter `policy-is-pure` |
| POL-2 | MUST | P2 | done | `tests/unit/policy/test_engine_order.py` (132 cases in `cases.py`, one or more per step; `::test_every_reason_code_is_exercised`) |
| POL-3 | MUST | P2 | done | cases `limit_*`, `limits_accumulate`; `test_policy_props.py::test_inv4_out_of_range_denied_and_values_never_altered` |
| POL-4 | MUST | P2 | done | cases `max_step_*`, `limit_and_step_accumulate`; `test_policy_props.py::test_inv10_max_step_needs_known_state` |
| POL-5 | MUST | P2 | done | `tests/unit/policy/test_ratelimit.py`; `test_evaluation.py` (bucket update, check/preflight take no token, run key, refill); cases `rate_*` |
| POL-6 | MUST | P2 | done | `tests/unit/policy/test_interlocks.py` (truth tables); `test_policy_props.py::test_no_allowed_sequence_reaches_a_forbidden_state`, `::test_allowed_non_de_energizing_command_never_violates_an_interlock`; cases `interlock_*`, `de_energizing_exempt_*` |
| POL-7 | MUST | P2 | done | `test_policy_props.py::test_observe_never_allows_actuation_or_run_start`, `::test_runtime_observe_mode_overrides_policy`; cases `observe_*`, `runtime_mode_override` |
| POL-8 | MUST | P2 | done | cases `relay_needs_approval`, `*_approval*`, `can_payload_needs_approval`, `run_start_*approval*`; `test_evaluation.py::test_would_need_approval_even_with_valid_approval` |
| POL-9 | MUST | P2 | done | `tests/unit/policy/test_windows.py` (midnight wrap, 24:00, Europe/Berlin DST 2026-03-29 and 2026-10-25); cases `*window*` |
| POL-10 | MUST | P2 | done | cases `can_*`, `periodic_*` |
| POL-11 | MUST | P2 | done | cases `action_*`, `unknown_action` |
| POL-12 | MUST | P2 | done | cases `observer_*`, `admin_*`, `unknown_principal`, `role_before_mode`; agent-not-admin at load time in `test_crossval.py` (rule 6) |
| POL-13 | MUST | P2 | done | cases `unattended_*`, `attended_run_relay_ok`, `run_start_unattended_denied` |
| POL-14 | MUST | P2 | done | `tests/unit/policy/test_messages.py` (snapshot `tests/fixtures/policy/messages.json`, reason shape, spec example) |
| POL-15 | MUST | P2 | done | cases `rate_limited_check_mode`, `rate_ignored_in_preflight`, `window_at_planned_start`; `test_evaluation.py::test_check_mode_takes_no_token`, `::test_preflight_takes_no_token`; `tests/unit/cli/test_cli_policy_check.py` |
| POL-16 | SHOULD | P8 | tooling in place (nightly, informational; first run needs the remote CI) | `[tool.mutmut]` in pyproject.toml; `scripts/mutation_score.py`; nightly `mutation` job |

### Audit

| ID | Priority | Phase | Status | Test IDs |
|---|---|---|---|---|
| AUD-1 | MUST | P3 | done | `tests/unit/audit/test_writer.py` (genesis, chain, canonical lines, resume, `test_day_rollover_continues_the_chain`, clock steps, torn tails) |
| AUD-2 | MUST | P3/P5 | done | `tests/unit/audit/test_durability.py`; `tests/unit/core/test_executor.py::test_write_ahead_record_is_on_disk_before_the_physical_call`; chaos machine (jobs authorized at enqueue) |
| AUD-3 | MUST | P5–P7 | done | `tests/integration/test_runtime.py::test_the_runtime_produces_every_record_kind` (all 13 kinds of ARCHITECTURE §9) |
| AUD-4 | MUST | P3 | done | `tests/unit/audit/test_verify.py` (edit, edit + rehash, delete, insert copied/forged, reorder, unreadable, genesis, deleted day file, date ranges), `tests/unit/cli/test_cli_audit.py` (exit 0/1, first bad seq) |
| AUD-5 | MUST | P3/P5 | done | `tests/unit/audit/test_durability.py`; `tests/unit/core/test_executor.py::test_audit_failure_denies_and_latches`; `tests/unit/core/test_executor_races.py::test_audit_failure_while_consuming_an_approval_latches`; `tests/integration/test_runtime.py::test_a_failing_audit_flush_triggers_safe_state` |
| AUD-6 | MUST | P3 | done | `tests/unit/audit/test_redaction.py` |
| AUD-7 | SHOULD | P6 | done (P3, CLI) | `tests/unit/cli/test_cli_audit.py::test_export_*`, `tests/unit/audit/test_export_tail.py` |
| AUD-8 | MUST | P5 | done | `tests/unit/core/test_sessions.py::test_lease_renewals_are_aggregated_once_a_minute` |

### Bench state model

| ID | Priority | Phase | Status | Test IDs |
|---|---|---|---|---|
| STA-1 | MUST | P2 | done | `tests/unit/core/test_state.py` (keys, entries, unknown, snapshot); `::test_key_types_agree_with_load_time_validation` |
| STA-2 | MUST | P2 | done | `tests/unit/core/test_state.py::test_project*`, `::test_safe_projection_*` |
| STA-3 | MUST | P2 | done | `tests/unit/core/test_state.py::test_energized_*`, `::test_unknown_counter_makes_energized_unknown` |
| STA-4 | MUST | P5 | done | `tests/unit/core/test_executor.py::test_driver_error_marks_keys_unknown`, `::test_failed_read_marks_measurements_unknown`; `tests/unit/core/test_executor_races.py::test_a_fenced_command_leaves_its_keys_unknown`, `::test_a_command_in_flight_makes_its_keys_unknown_for_others` |

### Drivers and simulator

| ID | Priority | Phase | Status | Test IDs |
|---|---|---|---|---|
| DRV-1 | MUST | P4 | done | `tests/unit/drivers/test_*` conformance asserts (`isinstance(driver, PowerSupply)` etc.) and mypy --strict |
| DRV-2 | MUST | P4 | done | `tests/unit/drivers/test_worker.py` |
| DRV-3 | MUST | P4 | done | `tests/unit/drivers/test_sim_psu_relay.py`, `test_sim_ecu.py`, `test_sim_serial_flasher.py`, `test_can_bus.py::test_sim_can_records_calls_and_injects_bus_errors` |
| DRV-4 | MUST | P4 | done | knobs: `test_sim_psu_relay.py::test_hang_knob_blocks_until_released`, `::test_timeout_knob`, `::test_identity`, `::test_ovp_read_back_mismatch_knob`; `test_can_bus.py::test_sim_can_records_calls_and_injects_bus_errors`; `test_sim_ecu.py` (no_boot, brown-out every/rate, stuck_heartbeat, overcurrent) |
| DRV-5 | MUST | P4 | done | `tests/unit/drivers/test_scpi_psu.py` (pyvisa-sim exact command strings, select_channel, error mapping) |
| DRV-6 | MUST | P4 | done | `tests/unit/drivers/test_can_bus.py` (virtual interface; ASC and BLF round-trips) |
| DRV-7 | MUST | P4/P5 | done | `tests/unit/drivers/test_checks.py::test_identity_*`; `tests/unit/core/test_executor.py::test_wrong_identity_disables_the_device`, `::test_an_unanswered_identity_query_disables` |
| DRV-8 | MUST | P4/P5 | done | `tests/unit/drivers/test_checks.py`; `tests/unit/core/test_executor.py::test_first_actuation_programs_and_verifies_native_protection`, `::test_ovp_read_back_mismatch_disables_the_device`, `::test_re_verification_every_interval_while_energized` |
| DRV-9 | MUST | P4 | done | `tests/unit/drivers/test_base.py`, error-mapping tests in each driver test, `test_worker.py::test_other_exceptions_become_internal_error` |
| DRV-10 | MUST | P4 | done | `tests/unit/drivers/test_actions.py` |
| DRV-11 | SHOULD | P4 | done | `tests/unit/drivers/test_serial_modbus.py` (`loop://`) |
| DRV-12 | SHOULD | P4 | done | `tests/unit/drivers/test_serial_modbus.py` (in-process pymodbus server) |
| DRV-13 | SHOULD | P7 | done | `tests/unit/services/test_dbc.py`; `tests/unit/analysis/test_load_dbc.py` (`test_dbc_messages_and_decode`, `test_decode_frames_keeps_what_it_cannot_decode`, `test_dbc_errors`) |
| DRV-14 | SHOULD | post-P8 | done | `tests/unit/policy/test_dmm.py`, `tests/unit/core/test_executor_dmm.py`, `tests/unit/drivers/test_sim_sensor_node.py`, `tests/unit/runs/test_dmm_steps.py`, `tests/unit/config/test_dmm_config.py`, `tests/mcp_server/test_dmm_tool.py`, `tests/integration/test_sensor_node.py` (ADR-0025) |
| DRV-15 | SHOULD | post-P8 | done | `tests/unit/drivers/test_sim_firmware.py`, `tests/e2e/test_board.py::test_board_demo_with_real_firmware_in_qemu` (needs QEMU on PATH; CI job `emulator`) |

### Executor and safety runtime

| ID | Priority | Phase | Status | Test IDs |
|---|---|---|---|---|
| EXE-1 | MUST | P5 | done | `tests/unit/core/test_executor.py` (every branch, 100 % line), `tests/unit/core/test_executor_races.py` (races and fail-closed paths from the review), `tests/integration/test_runtime.py::test_services_drive_the_bench` |
| EXE-2 | MUST | P5 | done | `tests/unit/core/test_safety.py` (ordered steps, retries, read-back mismatch, stuck device, merged triggers, cancel hooks, `::test_a_hung_audit_disk_never_delays_safe_state`), `tests/unit/core/test_executor_races.py::test_e_stop_is_not_queued_behind_a_waiting_action` |
| EXE-3 | MUST | P5 | done | `tests/unit/core/test_safety.py::test_trigger_table`, `::test_some_triggers_always_latch`, reset tests, latch-file tests; `tests/integration/test_runtime.py::test_a_latch_survives_a_restart` |
| EXE-4 | MUST | P5 | done | `tests/unit/core/test_safety.py::test_safe_on_boot_turns_an_energized_bench_safe`, `::test_failing_boot_ends_in_safe_state_failed_and_persists_it`; `tests/integration/test_runtime.py::test_safe_on_boot_runs_before_any_command` |
| EXE-5 | MUST | P5/P6 | done (POSIX; Windows Ctrl+Break wired, unverified until Windows CI) | `tests/e2e/test_e2e.py::test_e2e_over_http` (SIGTERM → safe-state, audit flushed, server.json removed), `::test_e2e_over_stdio` (EOF); `tests/integration/test_runtime.py::test_shutdown_runs_safe_state_and_flushes` |
| EXE-6 | MUST | P5 | done | `tests/unit/core/test_executor.py::test_three_consecutive_timeouts_latch`, `::test_device_fault_latches_at_once`, `tests/unit/core/test_executor_races.py::test_repeated_unexpected_driver_errors_latch`, `tests/unit/core/test_monitor.py::test_failed_reads_make_readings_unknown_and_count_toward_a_fault` |
| EXE-7 | SHOULD | P5 | done | `tests/unit/core/test_monitor.py` (front panel 20 V → latch, disabled devices watched, failed reads, re-verification) |
| EXE-8 | SHOULD | P8 | done | `tests/unit/services/test_sdnotify.py` (mocked notify socket; watchdog from the lease-watchdog tick) |
| EXE-9 | MUST | P5/P6 | done | `tests/mcp_server/test_http_app.py::test_admin_operations`; `tests/unit/cli/test_cli_admin.py::test_safety_mode_lock_and_policy`; `tests/unit/cli/test_cli_runs.py::test_runs_abort_through_the_admin_api` |

### Sessions, leases and control lock

| ID | Priority | Phase | Status | Test IDs |
|---|---|---|---|---|
| SES-1 | MUST | P5/P6 | done | `tests/integration/test_runtime.py::test_unknown_principal`; `tests/mcp_server/test_tools.py::test_unknown_principal_is_refused`; `tests/mcp_server/test_http_app.py::test_revoked_tokens_and_removed_principals_are_refused`; stdio `--principal` in `tests/e2e/test_e2e.py` |
| SES-2 | MUST | P5 | done | `tests/unit/core/test_sessions.py::test_first_call_creates_a_session`, `::test_one_session_per_principal_renewed_by_every_call`, `::test_a_session_created_concurrently_is_shared`; `tests/integration/test_runtime.py::test_heartbeat_renews_the_lease` |
| SES-3 | MUST | P5 | done | `tests/unit/core/test_sessions.py::test_ses3_a_blocked_event_loop_does_not_stop_the_watchdog`, `::test_the_watchdog_triggers_before_any_bookkeeping`, `::test_a_slow_audit_never_hides_an_expired_lease`; `tests/integration/test_runtime.py::test_lease_expiry_reaches_safe_state_with_a_blocked_event_loop` (slow) |
| SES-4 | MUST | P5 | done | `tests/unit/core/test_sessions.py::test_lock_holder_on_an_energized_bench_gets_safe_state`, `::test_lock_holder_on_a_safe_bench_just_releases`, `::test_non_holder_expiry_touches_nothing`; `tests/integration/test_runtime.py::test_lease_expiry_while_holding_an_energized_bench`, `::test_lease_expiry_on_a_safe_bench_only_releases` |
| SES-5 | MUST | P6 | done | `tests/e2e/test_e2e.py::test_e2e_over_stdio` (EOF → lease expiry → safe-state, latched, persisted); `tests/unit/test_serve.py::test_stdio_eof_expires_the_lease_and_safes_an_energized_bench` |
| SES-6 | MUST | P5 | done | `tests/unit/core/test_sessions.py` (P5); `tests/integration/test_runs.py::test_the_starters_lock_is_handed_to_the_run`, `::test_another_holder_blocks_the_start_and_a_queued_run_waits`, `::test_startup_regression_has_exactly_one_flaky_case` (released at run end) |
| SES-7 | MUST | P6 | done | `tests/integration/test_runtime.py::test_session_release_with_safe_state`; `tests/mcp_server/test_tools.py::test_session_tools_and_e_stop` |

### Approvals

| ID | Priority | Phase | Status | Test IDs |
|---|---|---|---|---|
| APR-1 | MUST | P5 | done | `tests/unit/core/test_approvals.py::test_request_persists_a_pending_approval_with_a_summary`, `::test_identical_pending_request_is_reused`, `::test_id_collisions_are_retried` |
| APR-2 | MUST | P5/P6 | done | `tests/unit/core/test_approvals.py::test_only_human_admins_approve`, `::test_self_approval_is_refused`; `tests/mcp_server/test_http_app.py::test_admin_endpoints_need_a_human_admin`; `tests/unit/cli/test_cli_admin.py::test_refusals_and_bad_tokens` |
| APR-3 | MUST | P5 | done | `tests/unit/core/test_approvals.py::test_resolve_failure_modes`, `::test_consume_is_single_use_and_audited`, `::test_racing_consumers_succeed_once`; `tests/unit/core/test_executor.py::test_approval_is_bound_to_the_request`, `::test_approval_is_re_evaluated_at_use`, `::test_expired_approval`; `tests/unit/core/test_executor_races.py::test_an_approval_that_expired_before_use_says_so` |
| APR-4 | MUST | P7 | done | `tests/unit/core/test_approvals.py::test_plan_requests_are_bound_and_reused`, `::test_plan_ttl_defaults_to_the_command_ttl`; `tests/integration/test_runs.py::test_plan_approval_denied_or_expired_rejects_the_run`, `::test_re_preflight_at_approval`, `::test_restart_marks_running_runs_daemon_restart` (pending survives a restart); `tests/e2e/test_e2e.py` (step 10) |
| APR-5 | MUST | P6 | done | `tests/unit/cli/test_cli_admin.py::test_approvals_round_trip`; `tests/e2e/test_e2e.py` (approve via the CLI) |
| APR-6 | SHOULD | P6 | done | `tests/unit/services/test_notify_traces.py` (JSON POST to a local server, filtering, failures, full queue); `tests/integration/test_runtime.py::test_webhook_events` |
| APR-7 | SHOULD | P6 | done | `tests/mcp_server/test_http_app.py::test_admin_ui_page` (the page holds no data; its calls need the admin token), `::test_admin_ui_csp_allows_no_inline_code`, `::test_admin_ui_static_files`, `::test_admin_ui_static_serves_only_the_allow_list`; `tests/test_design_assets.py` (console design, ADR-0023) |

### MCP server

| ID | Priority | Phase | Status | Test IDs |
|---|---|---|---|---|
| MCP-1 | MUST | P6 | done | `tests/e2e/test_e2e.py::test_e2e_over_stdio`, `::test_e2e_over_http` (the same scenario over both transports, `mcp` 2.2 `MCPServer`) |
| MCP-2 | MUST | P6/P7 | done: all 31 tools | `tests/contract/test_tools_contract.py::test_snapshot`, `::test_exactly_the_31_tools`, `::test_documented_parameters_and_defaults`; `tests/mcp_server/test_run_tools.py` |
| MCP-3 | MUST | P6 | done | `tests/contract/test_tools_contract.py::test_annotations` |
| MCP-4 | MUST | P6 | done | `tests/mcp_server/test_tools.py::test_allowed_command_envelope_and_text`, `::test_denial_is_a_tool_result_not_a_protocol_error`, `::test_approval_required_line_and_retry`, `::test_execution_error_envelope`, `::test_service_error_envelope`; `tests/mcp_server/test_envelope.py` |
| MCP-5 | MUST | P6 | done | `tests/mcp_server/test_tools.py::test_large_can_read_is_truncated_explicitly`, `::test_artifact_cursor_pages`, `::test_capture_artifact_listing_reading_and_trace_summary`; `tests/mcp_server/test_envelope.py` |
| MCP-6 | MUST | P6 | done | import-linter `adapters-use-services` and `no-admin-via-mcp`; tools call `services/agent.py` only |
| MCP-7 | MUST | P6/P7 | done | `tests/mcp_server/test_tools.py::test_resources_and_prompt`; `tests/mcp_server/test_run_tools.py::test_run_resources_and_prompts` |
| MCP-8 | MUST | P6 | done | `tests/mcp_server/test_http_app.py::test_mcp_needs_a_valid_token`, `::test_admin_tokens_are_rejected_on_mcp`, `::test_dns_rebinding_protection`, `::test_lan_guard`, `::test_allowed_hosts_follow_the_bind_address`; `tests/unit/test_serve.py::test_serve_http_refuses_an_unprotected_lan_bind` |
| MCP-9 | MUST | P6 | done | `tests/contract/test_tools_contract.py::test_descriptions`; `tests/mcp_server/test_tools.py::test_serial_text_is_device_text`, `::test_capture_artifact_listing_reading_and_trace_summary` |
| MCP-10 | COULD | v0.2 | deferred (COULD) | — |
| MCP-11 | MUST | P6 | done: TEST_PLAN §6 steps 1–12 over stdio and HTTP | `tests/e2e/test_e2e.py::test_e2e_over_stdio`, `::test_e2e_over_http` |

### Plans and runs

| ID | Priority | Phase | Status | Test IDs |
|---|---|---|---|---|
| RUN-1 | MUST | P7 | done | `tests/unit/runs/test_preflight.py`; `tests/mcp_server/test_run_tools.py::test_plan_validate`; `tests/integration/test_runs.py::test_rejections` |
| RUN-2 | MUST | P7 | done | `tests/unit/runs/test_expand.py` (counts and order, placeholders, typing, limits, hash) |
| RUN-3 | MUST | P7 | done | `tests/unit/runs/test_preflight.py` (walk, interlocks, recover/teardown, reads, approvals, estimates, windows, rates); `tests/integration/test_runs.py::test_re_preflight_at_approval` |
| RUN-4 | MUST | P7 | done | `tests/integration/test_runs.py::test_startup_regression_has_exactly_one_flaky_case`, `::test_another_holder_blocks_the_start_and_a_queued_run_waits`, `::test_the_starters_lock_is_handed_to_the_run`, `::test_a_crashing_runner_still_ends_in_the_safe_state`; `tests/unit/runs/test_runner.py::test_a_passing_plan`, `::test_step_timeouts` |
| RUN-5 | MUST | P7 | done | `tests/integration/test_runs.py::test_deadline_exceeded`; `tests/unit/runs/test_runner.py::test_abort_skips_the_rest_and_bounds_the_teardown`, `::test_a_stop_during_setup` |
| RUN-6 | MUST | P7 | done | `tests/integration/test_runs.py::test_startup_regression_has_exactly_one_flaky_case` (brown-out → exactly 1 flaky), `::test_infrastructure_errors_abort_or_continue`, `::test_a_failing_setup_skips_the_cases`; `tests/unit/runs/test_runner.py::test_retry_without_recover_steps`, `::test_a_failed_recovery_is_an_error`, `::test_infrastructure_errors_continue_when_configured` |
| RUN-7 | MUST | P7 | done | `tests/integration/test_runs.py::test_observation_steps_and_assertions`; `tests/unit/runs/test_runner.py::test_can_expect_with_a_data_pattern`, `::test_can_expect_absent_and_read_failures`, `::test_serial_expect`, `::test_assert_edge_cases` |
| RUN-8 | MUST | P7 | done | `tests/integration/test_runs.py::test_startup_regression_has_exactly_one_flaky_case` (ASC, BLF, CSV per attempt; sha256 = index); `tests/unit/runs/test_runner.py::test_captures_per_attempt`, `::test_capture_not_allowed_is_skipped_with_a_warning`, `::test_trace_failures_are_warnings`, `::test_sample_errors_are_rows_and_unwritable_csvs_warnings` |
| RUN-9 | MUST | P7 | done | `tests/unit/runs/test_classify_compare.py::test_error_classification`, `::test_coarse_values`, `::test_signatures_group_near_values`, `::test_case_results` |
| RUN-10 | MUST | P7 | done | `tests/integration/test_runs.py::test_restart_marks_running_runs_daemon_restart`; `tests/unit/runs/test_runner.py::test_a_lost_step_row_is_a_warning` |
| RUN-11 | MUST | P7 | done | `tests/integration/test_runs.py::test_time_windows_and_deadline_capping`; `tests/unit/runs/test_preflight.py::test_time_windows_at_the_planned_start` |
| RUN-12 | MUST | P7 | done | `tests/integration/test_runs.py::test_status_list_failures_report_and_compare`, `::test_abort_runs_the_teardown_then_a_non_latching_safe_state`; `tests/mcp_server/test_run_tools.py::test_run_lifecycle_tools`, `::test_run_abort_ownership`; `tests/unit/cli/test_cli_runs.py::test_runs_abort_through_the_admin_api` |
| RUN-13 | SHOULD | P7 | done | `tests/unit/runs/test_classify_compare.py::test_compare`; `tests/integration/test_runs.py::test_status_list_failures_report_and_compare` |
| RUN-14 | MUST | P7 | done | `tests/unit/runs/test_preflight.py::test_autonomous_with_an_approval_step_needs_plan_approval`, `::test_the_example_plan_needs_a_plan_approval_in_assisted_mode`; `tests/unit/runs/test_runner.py::test_a_denied_step_is_policy_denied_and_stops_the_run` |

### Reports and stats

| ID | Priority | Phase | Status | Test IDs |
|---|---|---|---|---|
| RPT-1 | MUST | P7 | done | `tests/unit/reports/test_render.py::test_golden_reports`, `::test_html_report_is_self_contained`, `::test_every_status_has_a_badge`, `::test_the_json_is_canonical`; `tests/unit/cli/test_cli_runs.py::test_runs_list_show_and_report_live`, `::test_offline_commands`; `tests/integration/test_runs.py::test_startup_regression_has_exactly_one_flaky_case` |
| RPT-2 | MUST | P7 | done | `tests/unit/reports/test_render.py::test_report_contents`, `::test_golden_reports`, `::test_device_text_is_escaped`, `::test_an_executed_command_without_an_allow_is_a_violation`; E2E step 11 |
| RPT-3 | SHOULD | P7 | done | `tests/unit/reports/test_stats.py`; `tests/unit/cli/test_cli_runs.py::test_offline_commands` |
| RPT-4 | MUST | P7 | done | `tests/unit/analysis/test_summary_triage.py`, `tests/unit/analysis/test_golden.py` (ADR-0020); `tests/unit/services/test_notify_traces.py`; `tests/unit/reports/test_render.py::test_golden_reports` (per-trace summary in the report); E2E step 11 (`can_trace_summary` on the failing attempt's trace) |

### CLI

| ID | Priority | Phase | Status | Test IDs |
|---|---|---|---|---|
| CLI-1 | MUST | P1–P8 | done | `tests/unit/cli/` (every command); `tests/e2e/test_e2e.py::test_cli_exit_codes`; `tests/e2e/test_demo.py` |
| CLI-2 | MUST | P1 | done | `tests/unit/cli/test_cli_init.py`, `tests/test_packaging.py::test_packaged_templates_match_examples` |
| CLI-3 | MUST | P4/P6 | done (devices are not probed while a server runs, ADR-0016) | `tests/unit/cli/test_cli_doctor.py` |
| CLI-4 | MUST | P8 | done | `tests/e2e/test_demo.py::test_the_demo_passes_in_time_without_network`; `tests/unit/cli/test_cli_demo.py`; CI `e2e` and `build` jobs |
| CLI-5 | MUST | P1–P8 | done (`--json` everywhere except `serve` and `audit export`, whose output is JSON lines) | `tests/unit/cli/test_cli_demo.py::test_every_command_offers_json`; `tests/e2e/test_e2e.py::test_cli_exit_codes`; per-command tests in `tests/unit/cli/` |
| CLI-6 | MUST | P6 | done | `tests/test_repo_files.py::test_readme_carries_disclaimer`; `tests/unit/test_serve.py::test_banner_is_json_with_the_disclaimer`; `tests/e2e/test_e2e.py::test_stdio_stdout_carries_only_json_rpc` |

### Security

| ID | Priority | Phase | Status | Test IDs |
|---|---|---|---|---|
| SEC-1 | MUST | P6 | done | `tests/unit/services/test_tokens.py` (256-bit, shown once, salted sha256, constant-time, revocable, offline creation); `tests/mcp_server/test_http_app.py::test_admin_tokens_endpoints` |
| SEC-2 | MUST | P6 | done (POSIX; Windows inherits the data directory ACL, documented) | `tests/unit/services/test_tokens.py::test_bootstrap_admin_token_file_is_private` |
| SEC-3 | MUST | P4/P6/P7 | done | `tests/unit/core/test_artifacts.py`; `tests/unit/drivers/test_actions.py` (file params, symlinks); `tests/integration/test_runs.py::test_rejections` (plan files under `plans/`) |
| SEC-4 | MUST | P6/P7 | done | load-time limits (P1); `tests/mcp_server/test_tools.py` (serial ≤ 4 KiB, regex ≤ 200, CAN data); `tests/mcp_server/test_run_tools.py::test_plans_over_256_kib_are_refused` |
| SEC-5 | MUST | P8 | done | `tests/e2e/test_demo.py::test_the_demo_passes_in_time_without_network` (audit-hook network guard in the demo and its server), `::test_the_guard_notices_a_remote_address` |
| SEC-6 | MUST | P0/P8 | done (CI config; runs on the remote) | CI `security` job (pip-audit, `scripts/audit_deps.py`); CI `build` job (CycloneDX SBOM of the installed wheel) |
| SEC-7 | MUST | P0 | done | `tests/test_repo_files.py::test_security_policy_has_private_channel` |
| SEC-8 | MUST | P8 | done | `docs/THREAT_MODEL.md` |

### Documentation

| ID | Priority | Phase | Status | Test IDs |
|---|---|---|---|---|
| DOC-1 | MUST | P8 | done | `README.md`; `scripts/quickstart_check.py` (passed locally 2026-10-06; CI `build` job) |
| DOC-2 | MUST | P8 | done | `docs/reference/`; `scripts/gen_docs.py --check` in `scripts/check.py` and CI `schemas-docs` |
| DOC-3 | MUST | P0 | done | `tests/test_repo_files.py::test_repo_file_exists`, `::test_license_is_apache_2`, `::test_contributing_requires_dco` |
| DOC-4 | MUST | P0–P8 | done (ADR 0001-0021) | `tests/test_repo_files.py::test_adr_exists` |
| DOC-5 | MUST | P0–P8 | done | this file |
| DOC-6 | SHOULD | P8 | done | `docs/HARDWARE.md` |

### Non-functional

| ID | Priority | Phase | Status | Test IDs |
|---|---|---|---|---|
| NFR-PERF-1 | MUST | P2 | done (p99 0.14 ms locally) | `tests/perf/test_policy_perf.py` |
| NFR-PERF-2 | MUST | P5 | done (p99 ≈ 2 ms locally, run without coverage) | `tests/perf/test_executor_perf.py` (informational on CI) |
| NFR-PERF-3 | MUST | P5 | done (reopened by the Phase 8 audit, fixed by ADR-0022) | `tests/unit/core/test_safety.py::test_sim_safe_state_completes_within_two_seconds`; `tests/integration/test_runtime.py::test_lease_expiry_reaches_safe_state_with_a_blocked_event_loop`; `tests/unit/core/test_executor_races.py::test_safe_state_interrupts_a_running_read` (CAN and serial) |
| NFR-PERF-4 | SHOULD | P7 | done (worst ≈ 10 ms on 200 ms waits locally; informational) | `tests/perf/test_wait_accuracy.py` |
| NFR-REL-1 | MUST | P8 | **release blocker**: harness done, 12-hour run pending (owner) | `tests/soak/test_soak.py`; nightly `soak` job (1 h) |
| NFR-REL-2 | MUST | P7 | done | `tests/e2e/test_e2e.py::test_a_killed_server_marks_its_run_daemon_restart` (SIGKILL mid-run → restart → safe-on-boot → `error`/`daemon_restart`); `tests/integration/test_runs.py::test_restart_marks_running_runs_daemon_restart` |
| NFR-PORT-1 | MUST | P0–P8 | done (CI matrix green since 10 Dec 2026) | CI `test` job matrix |
| NFR-USE-1 | MUST | P8 | **release blocker**: manual timing pending (owner); scripted quickstart passes | `scripts/quickstart_check.py` |
| NFR-USE-2 | MUST | P2 | done (engine reasons; CLI/MCP rendering of other errors follows in their phases) | `tests/unit/policy/test_messages.py` |
| NFR-MAINT-1 | MUST | P0 | done | `scripts/check.py`; CI `lint` job |
| NFR-MAINT-2 | MUST | P0–P8 | done (critical modules incl. `core/runs/` and `analysis/` gated) | `scripts/coverage_gate.py`; `tests/test_coverage_gate.py`; CI `coverage-gates` |
| NFR-MAINT-3 | MUST | P0 | done (7 contracts kept) | `.importlinter`; CI `lint` job |
| NFR-COMP-1 | MUST | P0 | done | `scripts/license_check.py`; `tests/test_license_check.py`; CI `security` job |
| NFR-LLM-1 | MUST | P6 | done | `tests/contract/test_tools_contract.py::test_descriptions` (≤ 600 chars), `::test_snapshot` (structure and field order); `tests/mcp_server/test_envelope.py` (bounded outputs) |
| NFR-OBS-1 | MUST | P6 | done | `tests/e2e/test_e2e.py::test_stdio_stdout_carries_only_json_rpc` (stdout only JSON-RPC, stderr only JSON lines); `tests/unit/test_serve.py::test_json_logs` |
| NFR-OBS-2 | COULD | — | deferred (COULD) | — |

## Known issues and open points

1. **CI has not run yet.** There is no git remote, so the workflows are validated statically only
   (check-jsonschema + actionlint). Local runs are macOS-only, so Linux and Windows are unverified
   until the repository is pushed.
2. **python-can is LGPL-3.0-only.** NFR-COMP-1 says "no GPL in core". python-can is mandated by the
   spec, used unmodified and imported, not vendored. `scripts/license_check.py` allowlists it as the
   one reviewed LGPL dependency and fails on any other GPL-family license. *Needs owner confirmation.*
3. **Security and Code of Conduct contact** is GitHub private vulnerability reporting. It must be
   enabled in the repository settings when the repository is published. Consider a dedicated
   conduct contact before public launch.
4. **Name/trademark check** for "BenchWarden" is pending (PRD header) and must happen before the
   public launch.
5. **Default branch** is `master`. CI triggers on both `main` and `master`.
6. **Deviations in tooling config:**
   - ruff S603/S607 are also ignored for `scripts/**` (dev tooling runs fixed argv lists), in
     addition to `drivers/actions.py`.
   - The CLI may import non-dispatching `core` modules (`core.audit`, `core.policy`) for the offline
     `audit verify` and `policy check`. It may never import `drivers`, `core.executor`, `core.safety`
     or `core.monitor` (contract `cli-no-dispatch`).
7. **Coverage gate semantics:**
   - Overall ≥ 85 % is computed as line coverage by `scripts/coverage_gate.py`. coverage.py's
     `fail_under` would blend line and branch coverage.
   - Critical modules must reach ≥ 95 % on both line and branch coverage.
   - Critical modules with no statements are reported as "not yet gated".
8. **Placeholders are type-checked at expansion** (P7, RUN-2): a matrix value of the wrong type
   is an `ExpansionError` naming the instance and step; `plan_validate` reports it.
9. **`CanPattern` matching is a prefix match** on the first `len(pattern)` bytes (P1); P7's
   `can.expect`/`can.expect_absent` `data` patterns use it unchanged.
10. **Open spec points deferred to their phase:**
   - (P8) how the demo obtains the `demo-admin` token
   - Resolved in P6 (ADR-0018): tokens are created through the admin API by a human admin while
     a server runs, or offline on the data directory without one; Streamable HTTP is stateless.
     *Owner may want to confirm the offline path.*
11. **TEST_PLAN T-INV1-contract** lists only executor/safety/monitor as `drivers` importers. The
   contract follows ARCHITECTURE §4, which also allows `services.bench` (composition only).
12. **POL-6 scope (ADR-0014).** A forbid interlock that becomes true by moving *toward* safe can
    be reached through exempt de-energizing commands. Example: "K1 open while the output is on",
    where opening K1 is de-energizing. The sequence property therefore uses energized-direction
    conditions. A per-step property covers arbitrary interlocks. There is no load-time warning for
    such interlocks (owner decision).
13. **Unknown values in any interlock block neutral commands.** Example: `can.send` is denied
    `UNKNOWN_STATE` while `relays.K4` is unknown and the PSU output is on. This is the literal,
    conservative reading of POLICY_SPEC §6.3; the reason names the unknown keys. Revisit if it is
    too strict in practice (P5 integration).
14. **Action file params:** the engine checks them by spelling only. `must_exist`, symlinks and
    realpath confinement are checked by the action runner (P4, T-INV11-traversal) when the step
    runs. Plans are not checked for file existence at load or preflight (P7): a missing image
    fails the setup step at run time (`ACTION_FAILED`, infrastructure).
15. **Property tests and Hypothesis bias.** Hypothesis favours the first elements of
    `sampled_from` and small integers. A first T-INV3 generator allowed 1 command in 600 and was
    nearly vacuous. The generators now lean towards passing inputs (about 5 % allowed on random
    policies, about 20 % on the sim policy), and `test_oracle_agrees_on_allowed_commands` pins
    one allowed command per op. Keep the agent-callable values first when editing
    `tests/property/strategies.py`.
16. **`policy check` defaults to principal `stdio-agent`** (the stdio default of ARCHITECTURE
    §8.3). Benches that do not declare it must pass `--principal`; otherwise the answer is
    `ROLE_FORBIDS`.
17. **Audit tail deletion is undetectable** (ADR-0015). Records cut from the end of the newest
    file leave no trace in the chain. This is documented in ARCHITECTURE §9; external anchoring is
    the `AuditSink` extension.
18. **Windows-only code paths are untested locally:** the `msvcrt` writer lock and the skipped
    directory fsync (`# pragma: no cover`), symlink tests (skipped without the privilege), FIFO
    and file-mode tests (POSIX only). They run when the Windows CI job runs (see item 1).
19. **`verify` memory** grows with the log: it keeps the set of seqs in the verified range (about
    60 MB per million records). Use `--from/--to` on very large logs.
20. **Provisional store columns.** The `runs`, `cases` and `steps` columns follow ARCHITECTURE §5
    as far as it goes; P6–P7 may add columns through migrations (`MIGRATIONS` in
    `core/store.py`). Migration 2 added the latch and runtime tables (P5).
21. **After an audit I/O error the writer stays broken** until the server restarts. Since P5 this
    means deny + safe-state + latch; recovery is "fix the disk, restart, admin reset".
22. **Windows-only paths are implemented but untested locally:** process-group CTRL_BREAK then
    `kill()` for actions, the `SYSTEMROOT` env addition, `doctor`'s `OpenProcess` pid check, the
    `msvcrt` audit lock. They run when the Windows CI job runs (item 1).
23. **OVP target above the instrument range.** OVP is programmed to policy maximum + margin.
    Load time now warns when that is above the profile rating (rule 2, ADR-0016 addendum). At
    run time it stays fail closed: if the instrument refuses the level, the device is disabled.
24. **pymodbus 3.15 deprecates its old datastore API** (removal in v4). The driver uses only the
    client; the test server uses the new `SimData`/`SimDevice`. Pin `pymodbus<4` stays.
25. **Sim time vs real time.** The ECU runs on the world clock (FakeClock in tests); CAN and
    serial read windows are real time. Tests that need frames *during* a receive use the
    `Ticker` helper in `tests/unit/drivers/conftest.py`.
26. **Pending keys are deliberately strict (ADR-0017 D1).** While a command is in flight, the keys
    it changes are unknown for every other command, including the same agent's next command if it
    does not wait for the result. MCP clients wait for each tool result, so this is invisible in
    normal use; plan steps run one at a time (P7). Revisit if it denies too much in practice.
27. **A PSU that stops answering while energized ends `SAFE_STATE_FAILED`,** not `LATCHED`: its
    re-verification fails (→ safe-state), and the safe-state step can't switch it off either.
    That is the truth; the admin must check the bench physically and reset with `--force`.
28. **The chaos machine is service-level.** Rules run one at a time except `concurrent_commands`;
    narrow races (e.g. a session released between `touch` and `submit`) are covered by unit tests,
    not found by the machine. Run against the pre-fix P5 code, the machine found a protection
    write while `SAFE_STATE_FAILED`; the original finding-1 race was not reproduced in 200
    examples (its window needs a specific 4-step sequence).
29. **Safe-state audit records are written asynchronously** (ADR-0017 A6). If the process dies
    right after a pass, its last records can be missing; the physical outcome and the latch (both
    copies) are written first.
30. **`output_artifact` is `null`** for `action_run` / `action_status`: actions don't save their
    full output as an artifact yet (not done in P7; candidate for P8); the last ≤ 2 KiB are in
    `device_text`.
31. **The chaos machine is still service-level**; an MCP-level variant (same rules through the
    in-memory client) is not built yet. The MCP layer adds no state of its own (thin adapters).
32. **E2E tests use fixed local ports** (7451–7453, 7461). A busy port fails the test; stdio's
    admin API falls back to the next free port, HTTP does not (it is the address agents use).
33. **Windows:** `serve` maps Ctrl+Break to the shutdown sequence and the admin token file gets
    no ACL beyond the data directory's; both are untested until the Windows CI job runs.
34. **A long tool call keeps its lease** (ADR-0018). A tool call is bounded by its own timeouts,
    but a stuck device driver makes the call fail fast rather than hang, so a session cannot be
    kept alive indefinitely by one call.
35. **A run can't be queued behind another holder's lock** (ADR-0019 D6). `run.start` meets the
    control-lock gate (ARCHITECTURE §7), at `run_start` and again when a plan approval is decided;
    only the starter's own session lock passes to the run. An approval decided while someone else
    holds the lock rejects the run (`LOCKED_BY_OTHER`). *Owner may want to confirm this reading.*
36. **Fixed (ADR-0022, second audit).** Agent-controlled patterns (`serial.read`,
    `serial.expect`, action string params) were matched with `re`, which holds the GIL: a
    catastrophically backtracking pattern froze *every* thread, the lease watchdog and safe-state
    included. They now use the `regex` module with `concurrent=True` (the GIL is released) and a
    50 ms budget per match (`benchwarden.patterns`); a runaway pattern is a protocol error.
37. **Captures use `can.read`/`psu.measure` permission** as their policy gate (ADR-0019 D1); there
    is no separate `capture` rule. A bench that allows `can.read` on a bus allows tracing it.
38. **Teardown budget is checked between steps:** one teardown step can run past the 60 s budget
    by its own timeout.
39. **Progress is written to the store at every step** (one small SQLite update per step) so
    `runs show` and other processes see it; `run_status` reads the live runner.
40. **Report regeneration is offline-safe:** `benchwarden report` without a server writes the
    report files directly (SQLite allows a reader/writer next to a stopped server only).
41. **`benchwarden.analysis` under Pyodide is unproven here** (ADR-0020): the package is pure and
    its imports are limited to the stdlib, python-can and cantools, but whether those libraries
    import cleanly in Pyodide is for the web repo to prove against `tests/fixtures/analysis/`.
42. **Triage is not in run reports or MCP yet.** `services.traces.triage` exists; adding a
    `can_trace_triage` tool would be tool #32 (MCP_INTERFACE, snapshot, CHANGELOG).
43. **Checksum checks are heuristic:** without the algorithm, BenchWarden only flags a checksum
    signal that stays the same while the rest of the payload changes.
44. **Mutation testing has not run yet.** mutmut's `libcst` has no wheel for macOS x86_64 /
    Python 3.12 (it needs Rust to build), so the score comes from the first nightly run on Linux
    (ADR-0021).
45. **The demo's step timings depend on the machine.** It takes about 45 s on an idle laptop and
    83 s was seen on a heavily loaded 8 GB machine (the limit is 90 s).
46. **Item 10 (demo token) is resolved:** the demo creates its tokens offline on its own data
    directory (ADR-0021).
47. **Fixed (ADR-0022).** Audit finding 1 (High): a running `can.read` (one job of up to `max_read_duration`, 10 s)
    blocks the safe-state step on that bus, and the steps run in order, so PSU-off waited 7.7 s in
    a reproduction (NFR-PERF-3: 2 s); with a 10 s read the pass can end `SAFE_STATE_FAILED`.
48. **Fixed (ADR-0022).** Audit finding 2 (Medium): device checks on the submit path use the current epoch, not the
    gate's snapshot, so `set_protection` can reach the instrument after a pass has started (seen
    after LATCHED; INV-7).
49. **Fixed (ADR-0022).** Audit finding 3 (Medium): a policy reload does not mark devices for re-verification, so
    OVP stays at the old maximum + margin until `reverify_interval` (INV-9).
50. **Fixed (ADR-0022).** Audit finding 4 (Medium): a `psu.set` rule without a max only warns; the engine does not
    use the profile rating as a limit, so values above the rating are sent (INV-4/INV-9).
51. **Fixed (ADR-0022).** Audit finding 5 (High, deployment): INV-5 holds for MCP only. In the README quickstart the
    agent runs as the same OS user and could call `benchwarden approvals approve` or edit the
    policy through its shell tool. Documentation and deployment guidance needed.
52. **Fixed (2026-11-10).** The coverage gate failed for seven `analysis/` modules (`ask`,
    `events`, `failure`, `report`, `sigchecks`, `signals`, `testlog`; `signals.py` was at 77 % line
    and 66 % branch) since the Trace Triage work of 2026-10-12, so `scripts/check.py` ended red
    although every test passed. Seven `tests/unit/analysis/test_*_edges.py` files (56 tests, all
    through the public API with hand-built traces and DBCs) bring every module to at least 97 %
    branch coverage; the gate was not weakened. The few lines left are unreachable through the
    public behaviour (big-endian hosts, guards behind earlier reader errors). Found on the way:
    `signal_stats` raised `OverflowError` from `math.fsum` for hundreds of values near ±1e308 of
    one sign; the mean is now computed with scaled values.

53. **Fixed (2026-11-11, ADR-0028).** The 12-hour release soak of 2026-11-10 (NFR-REL-1) stopped
    after 1.5 h with the chaos machine's physical check "K4 closed while the PSU output is on"
    (1 example in 15,260; Hypothesis could not replay it: real threads). Cause: results of two
    allowed actuations on one state key committed in thread order, so the earlier command's late
    commit overwrote the later one (`psu.output off` landing after `psu.output on` recorded the
    output as off and known). The executor now commits in dispatch order (the latest dispatched
    command owns a key's value); unit reproduction added; the soak is rerun.

54. **Fixed (2026-11-24).** Soak run 3 (NFR-REL-1) stopped on 13 Nov after 7.98 h with
    `FlakyStrategyDefinition`. Under it was the chaos rule `small_run`: "the run did not finish"
    (`runner.join(20)`). Likely cause, with evidence: the host slept. The run took 28.7 h of
    wall-clock time for 7.98 h of monotonic time (about 20 h asleep); on macOS `Thread.join`
    counts wall-clock time, so after a wake it gives up at once, while the run itself had had no
    time to run. Measured on 23 Nov: 114 small runs, longest wait 0.19 s (median 0.037 s)
    against the 20 s limit. Hypothesis could not replay the failure, hence the `Flaky` error. A
    rare real hang is not ruled out by this; it would now show itself. Changes (test harness
    only; the 20 s limit and every invariant check are unchanged): the wait counts awake time
    (`join_awake`); a run that does not end fails with every thread's stack; the soak records
    `failure`, `wall_hours` and `host_sleep_hours`; `ps` for the memory reading is retried on
    EAGAIN (seen once right after a wake, 23 Nov). A 3-minute soak with `caffeinate -is` passed
    on 24 Nov.

55. **Fixed (2026-12-15, safety, ADR-0039).** OVP/OCP verification compared the level only, not
    whether the protection is switched on. Supplies with a separate switch that starts off (the
    RIGOL DP800 series, programming guide PGH03105-1110, p. 2-54, 2-58) passed as verified with
    their OVP off. Released in 0.1.0rc2; the `scpi-can` template uses
    `generic_scpi_psu` and shows a DP8xx address as its USB example. Found from the manual and
    reproduced in simulation, not on an instrument. Now the switch is sent and read back, a
    protection that is off or does not report its state disables the device, and a profile that
    declares OVP without its switch does not load (T-INV9-ovp-off). **Not released yet.**

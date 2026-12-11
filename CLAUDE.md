# CLAUDE.md: BenchWarden

BenchWarden is an open-source (Apache-2.0) Python MCP server and runtime that lets AI agents operate engineering test benches (power supplies, relays, CAN, serial) **unattended and inside enforced physical limits**. It provides:
- a policy engine (limits, interlocks, approvals)
- a safety runtime (leases, control lock, safe state, latch)
- a hash-chained audit
- deterministic plan execution for overnight runs, with morning reports

It is software-only and ships a full simulated bench.

## Read first, every session
1. `docs/STATUS.md`: where we are (phase, done/pending requirements, known issues). Create it in Phase 0 if missing.
2. The spec. It is the source of truth; do not contradict it:
   - `docs/PRD.md`: what and why, scope, non-goals
   - `docs/ARCHITECTURE.md`: design, pipeline, safety runtime, layout, decisions
   - `docs/REQUIREMENTS.md`: numbered requirements (MUST/SHOULD/COULD) and the **safety invariants INV-1…INV-14**
   - `docs/POLICY_SPEC.md`: bench/profile/policy/plan formats and evaluation semantics
   - `docs/MCP_INTERFACE.md`: the 32 MCP tools, envelope, resources, prompts
   - `docs/TEST_PLAN.md`: test layers, invariant test matrix, CI
   - `docs/DEMO.md`: the scenario `benchwarden demo` and the E2E test implement
3. `examples/`: the reference sim bench, policy, plans and device-profile seeds. These must always validate.

If the spec is ambiguous or two documents disagree: **stop and ask**. Do not pick silently. Record the resolution in an ADR (`docs/adr/NNNN-title.md`) and update the spec in the same commit.

## Non-negotiable rules (safety)
- **Never weaken, skip, delete or loosen an invariant test (INV-1…INV-14).** Never mark a requirement done while its tests fail. If an invariant seems wrong, stop and ask.
- **Single choke point:** only `core/executor.py` (normal ops), `core/safety.py` (safe-state) and `core/monitor.py` (reads) may dispatch to device workers. `mcp_server/`, `admin/` and `cli/` never import `drivers` or `core.executor` directly; they call `services/`. Keep the import-linter contracts green.
- **Default deny. Deny, never clamp.** Never round, clip or substitute a requested value to make it fit.
- **Fail closed:** audit write failure, unknown state, failed identity check or failed OVP verification → no actuation.
- **Safe-state is never blocked** by audit failures, queues or policy.
- **No shell, ever.** Actions run as argv lists of declared actions only. No `shell=True`, no `os.system`, no string-built commands.
- **No approval, reset, mode-change or policy-reload path via MCP.** Those live only in the admin API for human admin principals.
- **Secrets** (tokens) never appear in logs, audit, reports or tool outputs.
- **Stdio mode:** never print to stdout except MCP JSON-RPC. Logs go to stderr.
- Never claim BenchWarden is a safety function or certified. Keep the disclaimer (PRD §15).
- Never invent vendor-specific SCPI commands. Model profiles need a programming-manual reference and stay `verified: false` until hardware-tested.

## Tech stack (pin these; check before assuming APIs)
- Python ≥ 3.11 (dev on 3.12), `uv` for env/lock/run, hatchling, src layout, package `benchwarden`.
- **MCP Python SDK v2: `mcp>=2.2,<3`.** In v2, `FastMCP` was renamed: `from mcp.server import MCPServer`. Before writing MCP code, read the *installed* SDK's docs and examples (`uv run python -c "import mcp, inspect; print(mcp.__file__)"`, then read the package source and README). Do not rely on memory of v1 APIs. On stdio and stateless HTTP the SDK's `ctx.session_id` is `None`, so BenchWarden sessions are keyed by principal (ARCHITECTURE §8.3). The MCP logging capability is deprecated (2026-07-28 spec); do not use it.
- pydantic v2, PyYAML (`safe_load` only), Typer, Starlette + uvicorn, Jinja2, python-can 4.6.x, PyVISA (+ pyvisa-py; pyvisa-sim for tests), pyserial / pymodbus / cantools as extras.
- Dev: pytest, pytest-cov, hypothesis, mypy (strict), ruff, import-linter, pip-audit, pip-licenses, cyclonedx-bom.
- New runtime dependencies need a one-line justification in the commit message; heavy ones need an ADR.

## Commands
```bash
uv sync --all-extras                  # set up the environment
uv run python scripts/check.py        # FULL quality gate: ruff check + ruff format --check + mypy --strict + lint-imports + pytest + schema check
uv run pytest -q                      # tests (excludes hardware/soak by default)
uv run pytest -q tests/unit/test_x.py -k name   # focused test
uv run pytest -m slow                 # slow timing tests
uv run benchwarden validate --bench examples/sim-bench/bench.yaml --policy examples/sim-bench/policy.yaml
uv run benchwarden serve --transport http --bench examples/sim-bench/bench.yaml --policy examples/sim-bench/policy.yaml
uv run benchwarden demo               # scripted end-to-end demo (from Phase 8)
```
Run `scripts/check.py` before every commit. It must pass on Linux; keep code Windows-compatible (`pathlib`, no POSIX-only calls without a guard).

## Code conventions
- UI work: follow `docs/design/DESIGN.md` (tokens only, glyph + word for every state; ADR-0023).
- `mypy --strict` clean; no `Any` leaking from public functions; `# type: ignore[code]` only with a reason comment.
- Pydantic models for external data (configs, tool I/O). Frozen dataclasses or pydantic for internal value objects. No mutable globals or singletons; pass dependencies explicitly (composition in `services/bench.py`).
- Inject time: use the `Clock` protocol (`clock.py`), never `time.time()`/`datetime.now()` directly in core logic. Monotonic time for leases, deadlines and timeouts; UTC for audit.
- Errors: use the taxonomy in `errors.py` (codes from ARCHITECTURE §15). No bare `except:`. In safety paths, never swallow exceptions; log, audit and escalate.
- Small modules, explicit names, docstrings on public functions stating side effects. Comments explain *why*.
- Blocking I/O never runs on the event loop: device I/O goes through device workers; other blocking calls use `anyio.to_thread`.
- Every user-facing message (deny reasons, CLI errors) is one clear sentence plus a hint where useful.

## Testing rules
- TDD for `core/policy`, `core/executor.py`, `core/safety.py`, `core/audit.py`, `core/sessions.py` and `core/approvals.py`: write the failing test first. Coverage gate for these is ≥ 95% branch.
- Use `FakeClock`. Tests that need real threads or timing use short durations (≤ 0.5 s) and the `slow` marker. No unbounded sleeps.
- Use the simulator (`sim_world` fixture) to assert *physical truth* (actual PSU voltage, relay contacts), not just return values.
- Every MUST requirement maps to test IDs in `docs/STATUS.md`. Invariant tests follow the IDs in TEST_PLAN §3.
- No network except localhost. Hardware tests carry `@pytest.mark.hardware` and are skipped by default.
- The MCP tool snapshot (`tests/contract/snapshots/tools.json`) changes only together with `docs/MCP_INTERFACE.md` and a CHANGELOG entry.

## Workflow (per phase)
1. Read STATUS.md and the phase prompt. Produce a short plan (files, tests, open questions) and **wait for approval** before writing code.
2. Implement in small steps: test → code → `scripts/check.py` → commit (Conventional Commits, e.g. `feat(policy): interlock three-valued logic`).
3. At the end of the phase:
   - update `docs/STATUS.md` (requirements done, test IDs, known issues)
   - update `CHANGELOG.md` (Unreleased)
   - add ADRs for decisions
   - run the full gate
   - commit
4. **Stop and report:**
   - what was built
   - requirement IDs covered
   - test results and coverage
   - deviations from the spec and their ADRs
   - open questions
   - what the next phase needs

   Do not start the next phase on your own.

## Don'ts
- Don't publish to PyPI, push tags or create releases without explicit approval.
- Don't add telemetry, analytics or outbound network calls.
- Don't change public contracts (tool names/params, policy format, CLI flags, exit codes) without updating the spec, snapshots and CHANGELOG.
- Don't "fix" a failing safety test by changing the expected value. Find the bug or ask.
- Don't commit generated junk, data dirs (`.benchwarden/`), secrets or large binaries.

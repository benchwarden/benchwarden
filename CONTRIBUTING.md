# Contributing to BenchWarden

Thanks for helping. BenchWarden controls physical lab equipment, so contributions are held to a
high bar on safety, tests and clarity. Please read this page before you open a pull request.

## Ground rules

- **The safety invariants are the product.** INV-1…INV-14 in [`docs/REQUIREMENTS.md`](docs/REQUIREMENTS.md)
  each have dedicated tests (see [`docs/TEST_PLAN.md`](docs/TEST_PLAN.md) §3). Never delete, skip,
  loosen or re-baseline those tests. If an invariant looks wrong, open an issue first. Changing one
  needs an ADR and explicit approval from the project owner.
- **The spec is the source of truth.** It lives in `docs/` (PRD, ARCHITECTURE, REQUIREMENTS,
  POLICY_SPEC, MCP_INTERFACE, TEST_PLAN, DEMO). Behaviour changes update the spec in the same pull
  request. Significant decisions get an ADR in [`docs/adr/`](docs/adr/).
- **Public contracts** are tool names and parameters, the policy format, CLI flags and exit codes.
  A change to one also updates the spec, the contract snapshots and `CHANGELOG.md`.
- **Default deny, deny never clamp, fail closed, no shell.** See [`CLAUDE.md`](CLAUDE.md) for the
  full list of non-negotiable rules.
- **Device profiles** need a programming-manual reference, and stay `verified: false` until the
  hardware protocol in TEST_PLAN §7 has passed. Never invent vendor-specific SCPI commands.
- No telemetry, analytics or outbound network calls.

## Development setup

You need Python 3.11+ (3.12 recommended) and [uv](https://docs.astral.sh/uv/).

```bash
uv sync --all-extras                 # create the environment from uv.lock
uv run python scripts/check.py       # full quality gate; must pass before every commit
uv run pytest -q                     # tests (hardware and soak tests are excluded by default)
uv run pytest -m slow                # timing tests only
```

`scripts/check.py` runs these steps:
- `ruff check`
- `ruff format --check`
- `mypy --strict src`
- `lint-imports` (import-linter contracts)
- `pytest` with coverage
- the coverage gates: overall ≥ 85 % line coverage, and ≥ 95 % branch coverage for the policy
  engine, executor, safety runtime, audit, sessions and approvals

Code must work on Linux and Windows: use `pathlib`, and guard any POSIX-only call.

## Tests

- Safety-critical modules are developed test-first: `core/policy`, `core/executor.py`,
  `core/safety.py`, `core/audit.py`, `core/sessions.py`, `core/approvals.py`.
- Inject time through the `Clock` protocol and use `FakeClock` in tests. Tests that need real
  timing use short durations (≤ 0.5 s) and the `slow` marker.
- Use the simulator to assert physical truth (actual PSU voltage, relay contacts), not just return
  values.
- Hardware tests carry `@pytest.mark.hardware` and are skipped by default.

## Commits and pull requests

- Use [Conventional Commits](https://www.conventionalcommits.org/), for example
  `feat(policy): interlock three-valued logic` or `fix(audit): fsync before dispatch`.
- New runtime dependencies need a one-line justification in the commit message. Heavy ones need an
  ADR.
- Keep pull requests small and focused, and describe which requirements or invariants they touch.

### Developer Certificate of Origin (DCO)

All commits must be signed off under the [Developer Certificate of Origin 1.1](https://developercertificate.org/).
Sign-off certifies that you wrote the change, or otherwise have the right to submit it under the
project's license (Apache-2.0). Add the sign-off with `git commit -s`, which appends:

```
Signed-off-by: Your Name <your.email@example.com>
```

Use your real name and an email address you can be reached at. Pull requests with unsigned commits
can't be merged. To fix the last commit, run `git commit --amend -s`. To sign off a whole branch,
run `git rebase --signoff main`.

## Reporting security issues

Please don't open public issues for vulnerabilities. Follow [SECURITY.md](SECURITY.md).

## Code of conduct

This project follows the [Contributor Covenant 2.1](CODE_OF_CONDUCT.md).

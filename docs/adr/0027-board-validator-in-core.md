# ADR-0027: The board validator ships inside the core package (`benchwarden board`)

- **Status:** Accepted; decision 7 amended by ADR-0038 (the SN-B documents moved to `revisions/`)
- **Date:** 2026-11-09
- **Deciders:** project owner ("go, MVP phase A first, merge the validator into core")

## Context

The AI validation engineer (concept of 2026-11-06, ADR-0025 for its bench side) was built as a
separate prototype repository, `benchwarden-validator` (`bwvalidate`). It needed a BenchWarden
checkout next to it, `uv`, a hard-coded path to the owner's `.env` file and its own copies of the
design system. That is a developer setup, not something an engineer installs in an afternoon.

The MVP the owner wants is one install that runs end to end: `pip install benchwarden`, then a
20-second demo with no hardware and no API key, then the same flow on the engineer's own board
and instruments. Two packages would double the release work (versions, PyPI, docs, design copies)
for one user-facing product.

## Decision

1. **One package.** The validator moves into the core as `benchwarden.board` (the package name
   says what it validates: a board revision). The separate repository is superseded and will be
   archived; its README points here.

2. **CLI group `benchwarden board`** with two commands:
   - `benchwarden board run <board-dir> --bench bench.yaml --policy policy.yaml [--out DIR]
     [--data-dir DIR] [--fake] [--auto-approve]`: the six steps on one board.
   - `benchwarden board demo [--out DIR]`: copies the packaged SN-B example (documents and the
     simulated sensor-node bench) into `./benchwarden-board-demo/` and validates it with the
     canned FAKE MODEL. The copy stays, so the documents can be edited and rerun with `run`.

   The existing `benchwarden validate` (configuration validation) keeps its name; a second
   meaning of "validate" in the same CLI would confuse both. The alternative, renaming the
   configuration command to `check`, was rejected because it touches every document and test
   four days before the funding deadline, for no user benefit.

3. **The Anthropic SDK is an optional extra, `benchwarden[board]`.** The runtime itself does not
   need it; `--fake` and `demo` run without it. Without the extra, `run` stops with the install
   command. `all` includes it. The SDK is imported lazily in `board/llm.py` only.

4. **The bench server is always this interpreter's own installation:** `board/server.py` runs
   `[sys.executable, "-m", "benchwarden", "serve", ...]`. The validator and the bench runtime are
   therefore always the same version. The environment override of the prototype
   (`BWV_BENCHWARDEN_CMD`) is gone.

5. **Configuration moves to `BENCHWARDEN_*` names and the working directory:** the API key comes
   from `ANTHROPIC_API_KEY` or from `./.env` (override with `BENCHWARDEN_ENV_FILE`); the model
   and effort from `BENCHWARDEN_MODEL` and `BENCHWARDEN_EFFORT`. No path outside the project.

6. **Design system and report layout are read from the package itself:** `benchwarden/design/`
   (tokens, components, mark) and the run report's `core/reports/templates/report.css`. The
   validator's synced copies and its `design.lock.json` are gone, and the validator is no longer
   a target of `scripts/sync_design.py` (ADR-0026 amended).

7. **The packaged example** lives in `benchwarden/board/examples/sn-b/`: `docs/`, `datasheets/`
   and `bench/` (byte-identical copies of `examples/sensor-node-bench/bench.yaml` and
   `policy.yaml`, enforced by a test). The simulator's ground truth stays outside the repository,
   as ADR-0025 says; the example directory holds documents only (also tested).
   *Amended by ADR-0038:* the documents now sit in `revisions/rev-b/docs/` and
   `revisions/rev-c/docs/`, each revision with a `simulator.json` that names the simulated
   board's variant; `datasheets/` and `bench/` stay at the top.

8. **Architecture rules apply unchanged.** `benchwarden.board` joins `cli` and `demo` in the
   import-linter contract `cli-no-dispatch`: it never imports drivers, the executor, safety or the
   monitor. It reaches the bench only through MCP as an agent principal, and the admin API only
   for `--auto-approve` (demo). Its type-narrowing asserts became explicit fail-closed checks
   (`Stop` with an exit code), since the core forbids `assert` outside tests.

9. **Tests** move with the code: `tests/unit/board/` (guards, analysis, report golden files, the
   model client with a fake SDK, documents and plan YAML) and `tests/e2e/test_board.py` (the
   fake run on the SN-B sim bench with the expected verdicts, the generic sim bench without a
   meter, and `benchwarden board demo` through the Typer app). The `e2e` marker is registered;
   the tests run in the default selection (about 20 s each).

## Consequences

- `pip install benchwarden` now installs the whole flow; `benchwarden board demo` is the first
  thing a new user runs, before or instead of `benchwarden demo`.
- New optional dependency `anthropic>=1.0` (extra `board`), also in the dev group for the tests.
- `docs/reference/cli.md` gains the `board` commands (generated). CHANGELOG, README and STATUS
  updated; `tests/test_smoke.py` lists the new modules.
- The validator's status stays **prototype**: it has run only on the simulated board and, so
  far, only with the fake model. Reading PDFs and netlists, real instruments and the first run
  against the real model are the next phases (B and C of the MVP plan).
- `benchwarden-validator` is archived with a pointer; its Phase 1 design copies are moot.

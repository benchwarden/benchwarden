# ADR-0033: Release track: how the run file meets the existing ADRs

- **Status:** Accepted
- **Date:** 2026-11-23
- **Deciders:** project owner ("go" to the plan's recommendations D1 to D7)

## Context

`RELEASE_TRACK_RUN.md` (private run brief) asks for python-can, cantools and asammdf readers, web code in this
repository, Playwright tests, Tailwind and a founder line that names the owner's former
employer, a vehicle maker. Several of these conflict with accepted ADRs or with the marketing rules. The plan
listed each conflict with a recommendation; the owner approved all of them.

## Decision

- **D1, readers.** The engine reads ASC, BLF and CSV with the bounded standard-library readers
  of `benchwarden.analysis` and parses DBCs with its own parser (ADR-0024), not with python-can
  or cantools. Reasons: a 256-byte BLF hung python-can's reader, BLF decompression bombs passed
  it, an 88-byte DBC hung cantools, and python-can is LGPL, which must stay out of a browser
  bundle. The readers gain a streaming entry point over a binary file object, so a large file is
  never held in memory. python-can and cantools are used in tests only, as independent writers
  of the fixtures and for differential checks.
- **D2, MF4.** MF4 is read through python-can's `MF4Reader`, which needs asammdf
  (LGPL-3.0-or-later, with numpy). It is an optional extra `mf4`, imported only when an MF4 file
  is opened, CLI only and never in the browser. asammdf is the second reviewed LGPL dependency
  in `scripts/license_check.py`.
- **D3, web code.** The converter and the landing page live in the web repository,
  the benchwarden-tools repository (`converter/`, `site/`), next to the existing self-hosted
  Pyodide worker and the no-third-party-request check (ADR-0020). Each repository gets its own
  commits.
- **D4, wording.** The landing page says "Built by a former automotive ECU validation engineer"
  until the owner confirms in writing that naming the former employer is fine (marketing rule:
  no OEM names).
- **D5, styling.** Plain HTML and CSS on the brand tokens from the design master (ADR-0026); no
  Tailwind CDN, because it is a third-party script.
- **D6, browser tests.** The existing Chrome DevTools Protocol harness of the web repository on
  local Chrome replaces Playwright (no browser download). Safari timings need
  `sudo safaridriver --enable` by the owner; until then they are recorded as open.
- **D7, branch.** The work is on `release-track`, branched from `master` (the v1 console);
  `console-v2` is untouched.

## Consequences

- `engine/` depends on `analysis/` (allowed by `engine-is-pure`); `analysis/` stays a
  stdlib-only leaf and gains `Frame.direction` and the streaming readers, checked against the
  existing golden corpus.
- The engine joins the coverage gate at 95 % line and branch (stricter than the run file's 90 %
  for M1).
- The browser wheel (`scripts/build_analysis_wheel.py`) grows to include `engine/` for the
  converter, without `engine/mf4.py`'s dependencies.

# ADR-0026: One master for the design system across every surface

- **Status:** Accepted
- **Date:** 2026-11-09
- **Deciders:** project owner ("go", to the plan for one consistent design system across the MVP:
  one master plus a sync check, and the landing page joins the brand while keeping its blue hero)

## Context

ADR-0023 made `docs/design/` the source of the design system and kept the packaged copy in
`src/benchwarden/design/` byte-identical with a test. Other surfaces were added later: Trace
Triage (`benchwarden-tools`), the validator (`benchwarden-validator`), the website and the demo
video (`benchwarden-application`, private repository). Each took its own copy by hand. On 2026-11-09 an inventory
found: Trace Triage's tokens reformatted, the validator's report stylesheet forked from the core
one and drifting, the video typing hex values by hand with its font files missing, and the
landing page using a different palette and Google-hosted fonts.

## Decision

1. **The core repo is the master.** Tokens, components and logo files in `docs/design/`, fonts in
   `src/benchwarden/design/fonts/`, the shared report layout in
   `src/benchwarden/core/reports/templates/report.css`.
2. **`scripts/sync_design.py` writes byte-identical copies** into the sibling checkouts and a
   `design.lock.json` per target listing each copy's source and SHA-256. `--check` changes
   nothing and exits 1 on a stale, missing or edited copy. A missing checkout is skipped, so the
   script works on machines (and CI) that hold only some repos. The lock has no dates, so a sync
   with no master change writes nothing.
3. **Each consumer repo tests its own lock.** A hand edit fails that repo's tests, even where the
   core repo is absent. The website and video folders are not a repo; `--check` covers them.
4. **The validator's report stylesheet is the core layout plus an add-on.** It inlines
   `report-base.css` (the synced core `report.css`) and keeps only its additions (notices, AI
   text, findings, tickets, trace table). Desktop rendering is pixel-identical; on phones the
   facts list gains the core report's row spacing.
5. **Not in the core gate.** The sibling paths are machine-specific, so `--check` is run by hand
   after a master change, alongside committing the copies in each repo.

## Consequences

- A master change now reaches every surface with one command, and drift is caught in the repo
  where it happens.
- Copies are duplicated bytes (about 160 KB of fonts per web surface). That is the price of
  repos that build and deploy on their own.
- The landing page and the video move onto the copies in their `brand/` folders in the next step
  (the landing page keeps its blue hero as a background layer only).

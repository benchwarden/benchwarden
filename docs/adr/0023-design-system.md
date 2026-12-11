# ADR-0023: Design system adoption

- **Status:** Accepted
- **Date:** 2026-10-07
- **Deciders:** project owner (design pass; console scope, fonts, approval wording and surfaces
  chosen from the presented options)

## Context

The owner supplied the BenchWarden design system v0.1 (DESIGN.md, tokens, reference components,
mark). The repo's surfaces (the minimal `/admin/ui` page, the HTML run report, CLI output) used
ad-hoc colours and system fonts, and the tagline made an absolute claim about the limits,
which DESIGN.md §12 forbids as an over-claim.

## Decision

1. **Location.** `docs/design/` holds DESIGN.md, `tokens.css`, `tokens.json`, `components.css` and
   the mark SVGs. `src/benchwarden/design/` holds byte-identical copies of the CSS and SVGs (a test
   keeps them in sync) plus the fonts. CLAUDE.md points UI work at `docs/design/DESIGN.md`.
2. **Fonts are vendored, not fetched.** Barlow (400/500/600/700), Barlow Condensed (600) and
   JetBrains Mono (400/500), `@fontsource` 5.3.0 latin subsets as woff2 (~155 KB), SIL OFL 1.1, with
   the license texts next to them and a NOTICE entry. The console serves them itself; nothing on
   localhost makes a third-party request. The run report stays one self-contained file and uses the
   fallback font stacks (no 300 KB of embedded fonts per report).
3. **Console = the existing admin API.** The `/admin/ui` page is a vanilla-JS console (overview,
   approvals, runs, tokens) on the existing endpoints, with no new routes. One exception is
   the read-only allow-listed `/admin/ui/static/{name}`, which needs no token because the files
   hold no data. The page CSP is now `default-src 'none'` with `'self'` for script, style, font,
   image and connect, and no `'unsafe-inline'`. Text from the API (which can come from an agent)
   enters the page through `textContent` only. A test forbids HTML sinks in `console.js`.
4. **Latch UX (DESIGN.md §5).** A non-dismissable banner (`role="alert"`) on every view. **Reset
   latch…** opens a dialog that needs the "I have inspected the bench and the device under test"
   checkbox and the bench name typed exactly. For SAFE_STATE_FAILED it explains the forced reset
   and sends `force: true`. "Safe state now" stays a single click, so an e-stop is never slowed by
   a confirmation.
5. **"Approve once / Reject" in the UI, `deny` in the API and CLI.** DESIGN.md reserves DENIED for
   a policy refusal (an event). A human's "no" is labelled Reject so the two never read alike. The
   stored status and the API/CLI verb stay `denied`/`deny` (APR-2, CLI-1 unchanged).
6. **`request_hash` on admin approval rows** (additive), so an approval card shows what the
   approval is bound to (8 digits + `…`, the full value in the title).
7. **Status → state mapping.** Every run and case status maps to a design-system state
   (`core/reports/badges.py`, mirrored in `console.js` for run statuses):
   - case: passed ✓ allow · failed ✕ deny · flaky ≈ warn · error ✕ deny · skipped/aborted/pending ? unknown · running dot
   - run: completed ✓ allow · rejected ⊘ deny · pending_approval ◷ pending · queued/validating ? unknown · running dot · aborted/deadline_exceeded △ warn · error ✕ deny

   Tests require every `RunStatus`/`CaseStatus` member to be mapped in both places.
8. **Report.** `report.html` is light only (`data-theme="light"`), 960 px, A4 print with 15 mm
   margins and no row breaks. Tokens and components are inlined; values and IDs use mono;
   times read `2026-10-02 22:00:52 UTC`; hashes are shortened with the full value kept in the
   integrity section; thousands use a thin space. Every state shows a glyph and a word, so the report
   reads in greyscale. The Markdown and JSON reports are unchanged.
9. **CLI colour.** Only the verdict word is coloured, with the dark-set state colours: validate
   OK/FAILED, policy check ALLOW/DENIED/APPROVAL REQUIRED, audit OK/BROKEN/NOT VERIFIED, doctor
   labels, run/case statuses, and the demo's ✔/✘ and verdict words. Colour is used only when
   stdout is a terminal and neither `NO_COLOR` nor `TERM=dumb` is set. `--json`, pipes and tests
   see the unchanged plain text.
10. **Copy.** The tagline now reads "inside physical limits the agent can't override" in README,
    PRD §1, DEMO.md and START_HERE.md. The PRD §15 disclaimer stays verbatim; its "not a safety
    function" is a required negation, not a claim.

## Consequences

- The wheel grows by about 160 KB (fonts) and each report.html by about 20 KB (inlined CSS).
- The README shows the mark through a relative path. A PyPI long description would need an
  absolute URL once the repository is public.
- No MCP tool, resource, policy, plan, CLI flag or exit code changed.

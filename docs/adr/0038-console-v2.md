# ADR-0038: Bench console v2 on the bench API v1

- **Status:** Accepted; merged into release-track on 9 Dec 2026
- **Date:** 2026-12-07
- **Deciders:** owner (approach A and "a real sign-off", 27 Nov 2026; the approved design spec,
  internal); builder rulings 1 to 40 of the build ledger
- **Builds on:** ADR-0023 (console and design system), ADR-0026 (one design master), ADR-0031
  (boards in the console), ADR-0036 (validation engineer first), ADR-0037 (cloud control plane,
  local enforcement)
- **Amends:** ADR-0027 decision 7 (the SN-B example's documents now sit under `revisions/`),
  ADR-0031 (its console is replaced)

## Context

The bench console that `benchwarden serve` ships at `/admin/ui` was about 1 900 lines of vanilla
JavaScript: overview, approvals, runs, tokens and the boards area of ADR-0031. The owner had a
clickable prototype of the platform design and wanted it built as the product, on real data,
for the engineer's day: see what ran overnight and what needs a decision, understand each
failure from its evidence, decide, and sign a report that a requirements tool and a lead will
accept.

The constraints were fixed before the build:

- `pip install benchwarden` must not need Node.
- The console's Content Security Policy allows no inline script or style.
- No request leaves for a third party: no fonts, scripts or analytics from elsewhere.
- Approvals, latch reset, mode and policy reload stay human operations of the admin API, never
  reachable from MCP (INV-5).
- Nothing on screen is a number the bench did not measure or compute, unless it is labelled.
- The runtime must not slow down while the console is open.

## Decision

1. **Approach A: the design becomes the bench console.** One bench per console, at the same
   URL, on the existing admin API plus new read routes. The cloud app (approach B) waits for
   ADR-0037's order. The frontend talks only to a documented, versioned API, so the control
   plane can serve the same frontend later without a rewrite.

2. **TypeScript and Vite, built into the wheel.** The source is in `console/` (no UI framework:
   render functions and a hash router, eight views: Today, Bench, Live run, Boards, Findings,
   Report, Insights, Device models). `npm run build` writes `src/benchwarden/admin/ui/dist/`,
   which is committed. `scripts/console_build.py --check` compares a SHA-256 of the source with
   the one recorded in the build, so `scripts/check.py` catches a source change without a
   rebuild and without running Node. The source is the files git would commit under
   `console/` (`git ls-files`, with a plain walk when git is missing), never `node_modules/`,
   `coverage/` or `.DS_Store`. Text is hashed with LF line endings and `.gitattributes` keeps
   `console/` LF (images and fonts binary, as the build check reads them), so a Windows
   checkout gives the same digest. Dynamic widths and colours go through
   `el.style.setProperty` or classes. All copy is in `console/src/strings.ts`.

3. **The bench API v1.** Every route is under `/admin`, needs a human admin's token and answers
   `{error, code, hint}` on a refusal. `/status` carries `api_version` ("1.0"); the console runs
   only against major version 1. New routes: `/bench`, `/overview`, `/insights`, `/audit`,
   `/events` (Server-Sent Events: status at most once a second and only on change, new audit
   records, approval and run updates, ending when the token is revoked),
   `/boards/{id}/revisions`, `/boards/{id}/findings`, the finding decision, the revision report
   (HTML, CSV, JSON), the ticket download and the sign-off. `/runs/{id}` gained the run's cases
   and its audit range. `/bench` says whether the server can use the real model
   (`model_available`, never any part of the key) and which variant a simulated SN-B board
   behaves as. A stored job shows the documents it read and its test basis, from its folder.
   Every route that reads files, waits on a lock or drives the bench runs
   on a worker thread, off the event loop that also serves MCP, so a safe-state that waits for
   its pass never holds up `/status` or MCP:
   - bench: `/bench`, `/reset`, `/safe-state`, `/policy/reload`, `POST /runs/{id}/report`,
     `/audit`;
   - console reads: `/overview`, `/insights`, and the event stream's token check and
     per-second tick;
   - boards: `GET /boards`, board registration, `GET /boards/{id}`, the example import, `POST
     /boards/{id}/validate`, `/boards/{id}/revisions`, `/boards/{id}/findings`, `GET
     /boards/{id}/jobs/{job}`, the job's report download, the finding decision, the revision
     report, the ticket download and the sign-off.
   The other routes stay on the loop: `/status`, approvals, `/mode`, `/lock/release`, `/runs`,
   `/runs/{id}`, the abort and the tokens. They read the store or memory, and may append one
   small synced audit record. Each event stream keeps a cursor in the audit log (day file and byte
   offset), so a tick reads only the bytes written since the last one; a new day file, a line
   still being written and a truncated or replaced file are handled.
   `docs/ADMIN_API.md` lists every route with its shapes, errors and audit records. Contract
   tests check that no MCP tool has a counterpart.

4. **Revisions and one test basis per revision.** A board folder may hold
   `revisions/<label>/docs` (optionally `datasheets/` and `simulator.json`); the folder label is
   the key. A board without `revisions/` is one implicit revision named after the folder, and
   its files (`test-basis.json`, `decisions.json`, `signed/`) sit in the board folder itself.
   Each job records its revision. The first job of a revision extracts the test basis; later jobs
   reuse it while the documents' digest and the model source (`fake` or the model id) are the
   same, so a canned basis never feeds a real-model run. The SN-B example ships rev-b and rev-c.
   A revision's `simulator.json` switches a simulated SN-B board to its variant before the job,
   audited and refused while the bench is busy; the CLI applies it in memory and never copies the
   bench folder. `board run --revision LABEL` picks the revision (default: the latest). There is
   no route that imports a revision from a path: the console shows the layout to create.

5. **Findings are derived, never stored.** They are computed on each request from the results
   of the revision's counting jobs. A job counts only when it holds at least one PASS or FAIL, so
   a job that tested nothing never hides the last real results. Kinds:
   - *fail*: FAIL in the latest counting job. It is *new* when the nearest earlier PASS or FAIL
     verdict of the same criterion is a PASS (earlier jobs of the revision, then earlier
     revisions; NOT TESTED and missing cells are skipped).
   - *near limit*: a PASS within 10 % of the limit's size from the limit: at least
     `max - 10 % of |max|`, at most `min + 10 % of |min|`, or within 10 % of the band width from
     an edge. For a positive limit that is 90 % of a maximum or 110 % of a minimum; a limit of 0
     has no margin. A serial text check counts only through its time limit, as a maximum on the
     measured latency. The numbers are those the checks recorded, never parsed from display
     text. Each finding carries the rule's kind (`limit_kind`: max, min or band) from its
     criterion, and Today's wording uses it.
   - *flaky*: passed and failed within the revision, or passed only on a retry.
   - *not tested*: NOT TESTED in the latest job, with its reason.
   Hypotheses appear only on fails and are labelled "Agent hypothesis, not verified" (and FAKE
   MODEL for canned text). Across revisions, criteria match on requirement id and criterion id;
   one that has no match shows as "not in this revision", never as a pass or a fail. A finding's
   id is `<criterion id>:<kind>`, so a new test basis that uses one criterion id twice is
   refused when it is extracted or loaded, before a job plans anything. A stored job with such
   ids keeps its own report; the findings, decisions and revision report of its revision
   answer 409 with the ids that repeat (Ruling 37).

6. **Decisions are bound to the verdict and the value.** An engineer accepts a finding as known
   with a reason of 1 to 500 characters. The decision is appended to the revision's
   `decisions.json` (atomic write, one board lock) after its audit record. It binds to the
   finding's id, its verdict and its displayed measured text. A not-tested decision also binds
   the not-tested reason (`reason_bound`); one written before that field existed no longer
   applies, so its finding asks again. When a later job changes any of them, the decision no
   longer applies and the finding asks again; with simulator noise a retest usually asks again,
   which is intended. The audit record `finding_decision` carries who decided (`by`, `by_id`),
   the verdict, the measured text and the bound reason, and so does `finding_decision_failed`.
   A finding with a decision that applies leaves Today's "Needs you" queue. The console sends
   the finding as it read it (`expected`: job, verdict, measured text); when the finding has
   changed since, the decision is refused before its audit record, so nobody decides on a stale
   screen. Re-importing the example is refused while its copy holds decisions or a signed copy,
   and while a validation of it runs. An import is audited (`board_imported`) before it
   replaces the copy, and the copy is staged beside the board and renamed in.

7. **The revision report.** Rendered on request from the revision's latest counting job, its
   findings with their decisions and the signatures of its current draft, reusing
   `board/report.py`: an HTML page with a "Before you sign" checklist, a CSV with one row per
   criterion (UTF-8 with a byte order mark, formula cells neutralised) and the JSON the Report
   screen draws. PDF is the browser's print of the page. Per-job reports stay as they were.

8. **A two-person sign-off.** Two roles, *validated by* and *released by*, each signed with a
   named admin token whose label is the person's name.
   - The shared bootstrap admin token never signs. It is known by its record id in the token
     store, not by its label. A token found in `secrets/admin.token` at start is marked only
     when its value verifies and its record carries the bootstrap label, so a person's token
     copied there is never marked.
   - Signing needs a decision on every fail and not-tested finding. The console sends the job
     of the report the signer read; a sign-off on another job's report is refused before its
     audit record.
   - *Validated* freezes the draft: `signed/<n>/` gets the rendered `report.html`, the
     `decisions.json` and a `signature.json` with the report's SHA-256 and the decisions'
     SHA-256. From then on the draft's decisions are read-only.
   - *Released* needs *validated* of the same draft, by another person (another token id and
     another label), and recomputes both hashes; it refuses when either changed.
   - The audit record `report_signed` (who, role, when, both hashes, job) is written and synced
     before the copy. A failed copy writes `report_sign_failed`.
   - A new counting job starts draft n+1; the signed copy stays as it was. The live report
     checks the frozen hashes and shows a plain warning when they differ.
   The console calls it a sign-off and the record tamper-evident: the hashes sit in the
   hash-chained audit log and in the copy, so a change shows. It is not an electronic signature
   under any standard, and the product never says it is.

9. **Today and Insights count from stored data only.** Today's window defaults to 18:00 UTC the
   day before. Its counts are clipped to the window by audit time; a run's limit violations
   are cut in log order (seq prefixes), so a backward clock step can't move a record across
   the window's edge, and a run's share is never below 0. Commands are split into
   allowed, denied and needing approval, and the screen never asks the reader to subtract.
   Insights shows busy share by hour of the week, days per revision (from the earliest job start
   to the released sign-off, else the last finished job) and denied commands per reason and
   rule.

10. **Parity with the old console.** The Bench screen keeps every admin control the old console
    had (safe state now, mode, policy reload, lock release, sessions, tokens) with the same
    confirmations. The Boards page offers the latest job's report files (HTML, Markdown, plan
    YAML) as downloads, and Live run offers **Write report** for a run that ended, as the old
    console did. The product disclaimer stays visible word for word.

11. **A browser check, outside the gate.** `scripts/verify_console.mjs` drives the system
    Chrome headless over the DevTools protocol with Node's built-in WebSocket and fetch, no
    package added. It signs in through the console's form and visits every view at 1440 × 900
    and 360 × 780 in both themes. It fails on any console error, uncaught exception, CSP
    violation or page wider than the window. It is a manual check before a merge, not part of
    `scripts/check.py`.

## Consequences

- The console is a build artefact in the wheel. Changing `console/` needs Node and
  `npm run build`; the committed build check keeps source and build in step.
- The admin API is now the bench API v1 and a contract. A field or route that is removed or
  changed raises the major version, and the console refuses a major version it does not know.
- Each engineer needs a named admin token to sign. Operators revoke any older bootstrap admin
  token after upgrading, because the server only recognises the bootstrap token whose file is in
  `secrets/admin.token` (HARDWARE.md §8, ADMIN_API.md §1).
- Board folders gain files the engineer did not write: `test-basis.json`, `decisions.json` and
  `signed/`. A board registered by path is a link, so these land in the engineer's own folder.
- The browser check found real layout defects that unit tests could not see (jsdom has no
  layout), so it runs before the merge of any console change.
- STATUS records console v2 as merged into release-track. The focus list does not change: the
  real-model run on SN-B with `--revision rev-b` stays first.

## Out of scope

- The agent's own words: a chat with the agent and agent text in the decision feed. The feed
  shows deterministic audit records only, and nothing new goes into the audit or the MCP
  interface. A chat sends run data to a model provider and needs its own privacy decision.
- A per-job evidence series for one criterion inside a revision. The Findings chart uses the
  grid's per-revision values and says so.
- Importing a revision from a path through the API.
- Accounts, several benches, the cloud relay and `benchwarden connect` (ADR-0037), device models
  beyond a static preview (ADR-0036), a German UI, ReqIF export.

## Alternatives

- **Keep the vanilla console and add screens.** Rejected: 1 900 lines without types or tests for
  the views, and eight new screens with shared state on top.
- **A UI framework (React, Svelte).** Rejected: a larger bundle and a runtime the prototype's
  render-function shape does not need.
- **Build in CI or at install time.** Rejected: `pip install` would need Node, or the wheel would
  differ from what was reviewed.
- **Store findings.** Rejected: a stored finding can disagree with the results it came from.
  Deriving them keeps one source of truth; decisions are the only thing stored, and they bind to
  what they decided.
- **Playwright or Puppeteer for the browser check.** Rejected: a new dependency and a large
  browser download. The DevTools protocol over Node's built-ins does the same job.

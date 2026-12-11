# ADR-0031: The board validator runs from the console

- **Status:** Accepted; its console is replaced by console v2 (ADR-0038)
- **Date:** 2026-11-13
- **Deciders:** project owner ("a real MVP ... the demo video a recording of the MVP with all
  its functions")

## Context

Until now the AI validation engineer was a command line (`benchwarden board run|demo`,
ADR-0027) that started its own bench server. The admin console (APR-7, ADR-0023) showed the
bench side only: overview, approvals, runs, tokens. An engineer who wanted to validate a board
had two tools and a terminal; the plan approval was a printed command.

The product is one thing: a board goes in, a validated report comes out, with a human approval
in the middle. That belongs in the console the human already has open.

## Decision

1. **Boards are a console object.** `<data_dir>/boards/<id>/` holds a board (docs/,
   datasheets/). The packaged SN-B example is imported with one click; any directory on the
   machine is registered as a symbolic link, so the engineer's files stay where they are.
2. **A validation is a job on the server.** `POST /admin/boards/{id}/validate` runs the six-step
   pipeline on a worker thread against *this* server: over its own MCP URL, as an agent principal
   with a token minted for the job (`services/boards.py`). The pipeline takes an injected
   bench (`board.server.BenchServer` protocol) instead of starting a subprocess. One running job
   per board.
3. **The plan approval is a real approval.** The job never auto-approves. The approval appears
   in the Approvals view and, inline, on the board page with the same Approve once / Reject
   buttons, through the existing admin API. The human stays in the loop exactly as for any
   agent.
4. **Progress is polled, not pushed.** `GET /admin/boards/{id}/jobs/{job}?since=N` returns the
   console log (plain text, the lines since N), the current step and a snapshot of the pipeline
   state: documents, test basis, guards, plan, wiring, run id and approval, results with
   hypotheses, which report files exist. The page renders each step's panel as it lands and
   keeps the log scrolled. No new transport, no websockets, the same CSP.
5. **Reports are files.** `GET .../report?format=html|md|plan` serves the files the pipeline
   wrote, with a strict CSP of their own; the console downloads them with the token (the page's
   CSP allows no inline styles, so a report cannot be embedded in it).
6. **The look is the design system's.** Tokens and components only (checked by the design-asset
   tests); a six-step rail with the state glyphs; verdict badges with glyph and word; the log in
   the terminal component with only the verdict words coloured.
7. **The demo video is a recording of the console** (`benchwarden-application/video/record.mjs`, private repository:
   headless Chrome over the DevTools protocol, the real page, a caption bar and a cursor
   injected for the viewer, frames paced to wall-clock time).

## Consequences

- `benchwarden serve --transport http` plus the console is the whole MVP; the CLI stays for
  scripts and CI.
- A job's agent token lives in the server's memory for the job and is never returned by the
  API; the job summary carries no secrets (tested).
- A relative `--data-dir` reached the emulator as a relative image path and QEMU could not open
  it; the emulator now resolves its directories (found by this work, regression test added).
- Not yet: deleting boards from the console, cancelling a running job, more than one bench per
  server. The live-model option needs `ANTHROPIC_API_KEY` in the server's environment.

# ADR-0034: The free trace converter runs the engine in the browser

- **Status:** Accepted
- **Date:** 2026-11-23
- **Deciders:** release track M4 (`RELEASE_TRACK_RUN.md`, private run brief: ship the browser converter if the
  spike shows ASC and BLF work acceptably); measurements in `docs/spikes/M4_browser_engine.md`

## Context

M4 is a free BLF, ASC and CSV converter that leads to the release trace diff. It must keep the
promise "Your files never leave your machine": no upload, no third-party request, the existing
CSP (`connect-src 'self'`). benchwarden-tools already runs a self-hosted Pyodide in a Web Worker
for Trace Triage. `benchwarden.engine` (ADR-0032) reads ASC, BLF and CSV with the bounded
standard-library readers and writes all three, so it can run in Pyodide. Speed and memory on
large files were unknown, so a timeboxed spike measured them.

## Decision

The converter runs `benchwarden.engine` in the browser (benchwarden-tools, `src/converter/`,
pages under `/converter/` in English and German):

1. A module worker loads Pyodide and the engine wheel from the site (`public/engine/`, checked
   by its SHA-256).
2. The picked file is mounted read-only (WORKERFS) and streamed frame by frame through
   `read_frames` and the engine's writers.
3. The output goes back to the page in 4 MiB pieces; the BLF header is sent last, as a patch.
4. The page joins the pieces into a Blob and offers it as a download.

The free limit is 50 MB per file. MF4 and larger files point to the CLI
(`benchwarden convert`, ships with v0.1 on 20 Dec 2026). The spike measured, in headless Chrome
on a 2018 Intel i5 laptop: no crash up to 100 MB in and 505 MB out; WebAssembly memory flat at
36 to 43 MB; a 50 MB ASC to BLF in 17 to 18 s; a 50 MB BLF to ASC or CSV in 56 to 72 s.

## Consequences

- The browser writes the engine's own output, the same bytes the CLI writes; the CDP browser
  test (`npm run verify:converter`) checks this byte for byte.
- No server code and no upload path. The CDP test fails on any request that is not a
  same-origin static GET, or that carries file content.
- The engine wheel is published twice in benchwarden-tools (`public/analysis` for Trace Triage,
  `public/engine` for the converter); each is updated on its own, from a clean commit.
- Large BLFs are slow: about a minute per 50 MB on older laptops. The page shows progress and
  can cancel. Faster conversion needs engine work (frame conversion, writers), not page work.
- Safari, Firefox and Edge are not measured yet (Safari needs `sudo safaridriver --enable`).
- Routing: the converter is served by the tools project and the landing page by its own
  project; one domain (or a rewrite) is needed before the cross-links work.

## Alternatives

- **CLI-only converter:** no page to land on, and a pip install before any value. Kept for MF4
  and for files over 50 MB.
- **A server-side converter:** breaks the "files never leave your machine" promise and the
  CSP. Rejected.
- **python-can in Pyodide:** an LGPL dependency in the browser bundle and its unbounded readers
  (ADR-0033 D1). Rejected.
- **A JavaScript or WebAssembly reimplementation:** faster, but a second engine whose output
  could drift from the CLI's. Not now.

# Spike M4: the engine's readers and writers in the browser

- **Date:** 2026-11-23
- **Question:** can the free trace converter run `benchwarden.engine` (ASC, BLF and CSV readers
  and writers) in the browser, in the self-hosted Pyodide of benchwarden-tools, fast enough and
  without crashing the tab on a 50 MB file?
- **Answer:** yes. Ship the browser converter (decision below). All numbers on this page are
  measurements from this spike; nothing is estimated.

## Method

- **Engine:** the browser wheel `benchwarden_analysis-0.1.0rc1-py3-none-any.whl` built by
  `scripts/build_analysis_wheel.py` from commit ad16026 (M1), SHA-256 `b8cc5e27…`. A build from a
  clean `git archive ad16026` gives the same bytes. It holds `benchwarden/analysis/**` and
  `benchwarden/engine/**`, standard library only.
- **Runtime:** Pyodide 314.0.7, self-hosted, in a module Web Worker (benchwarden-tools
  `src/converter/convert.worker.ts`). The picked `File` is mounted read-only with WORKERFS, so the
  trace is read in place and never copied into WebAssembly memory. The glue
  (`src/converter/convert.py`) calls `read_frames(fh, fmt, limits=limits_for(size))` and streams
  the frames into `BlfWriter`, `asc_lines`, `csv_lines` or `decoded_csv_lines`. The output goes
  to JavaScript in 4 MiB pieces; the BLF header, completed at the end, comes back as one patch.
  The page joins the pieces into a Blob.
- **Data:** synthetic traces written with the engine's own writers (no real bus data): 80 ids
  (64 standard, 16 extended), 8 data bytes with 4 slowly changing and 4 random bytes, 50 to
  150 µs apart, Rx and Tx, channel 1. Sizes: BLF 10.0, 50.0 and 100.0 MB (766,694, 3,833,473 and
  7,666,947 frames, about 13 bytes per frame after zlib); ASC 10.4, 52.3 and 105.3 MB (161,290,
  806,451 and 1,612,903 frames, about 64 bytes per frame).
- **Browser:** headless Chrome 157.0.8103.79 driven over the DevTools protocol by
  `scripts/verify-converter.mjs --bench` (benchwarden-tools). The build is served locally by
  `scripts/serve.mjs` with the production headers of `vercel.json` (CSP, COOP/COEP), so the
  page is cross-origin isolated as in production. Each case runs in a new tab and a new worker.
  The bench drives the page's own worker directly, because the page refuses files over 50 MB.
- **Machine:** MacBook Pro 2018, Intel Core i5-8259U (4 cores, 8 threads), 8 GB RAM,
  macOS 14.7.6. The main session's test gate (pytest, one core) may have run at the same
  time, so the numbers are on the conservative side.
- **What is measured:**
  - boot: from the job's message to the worker until Pyodide runs and the wheel is installed
    (`loadPyodide`, the wheel's SHA-256 check, unpacking). The files come from localhost, so this
    is CPU time, not download time. "cold" means an empty HTTP cache (first case of a run).
  - convert: the conversion inside the worker, from the first byte read to the last piece sent.
  - wall: from posting the job to the Blob being ready in the page (boot included).
  - memory: peak RSS of Chrome's processes from `ps`, sampled every 250 ms (the largest single
    process, and the sum of all), the JS heap of the page and the worker (`Runtime.getHeapUsage`)
    and the size of the WebAssembly memory after the job. `performance.measureUserAgentSpecificMemory`
    was not used: it reports the current value, not the peak.
- **Correctness:** the browser test (`npm run verify:converter`) converts the fixtures of
  `tests/fixtures/converter/` (classic, CAN FD, extended, remote and error frames, two channels)
  in every direction through the real page and compares each download byte for byte with the
  same wheel's output under Node's Pyodide: all identical. The vitest round trips (A to B to A
  for the six pairs) give identical frames at every step.

## Results

### Load

| What | Value |
|---|---|
| Page load (navigation to the tool ready) | 196 to 403 ms |
| Worker boot, cold HTTP cache | 3.9 s and 4.1 s (two runs) |
| Worker boot, warm HTTP cache, new worker | 2.2 to 3.4 s |
| Transfer on first use | pyodide.asm.wasm 9.6 MB (3.6 MB gzip), python_stdlib.zip 2.5 MB, pyodide.asm.mjs 1.25 MB, wheel 0.14 MB |

On a real network the first use adds the download of these files; later visits use the cache.

### Conversion throughput (headless Chrome)

| Case | Input | Frames | Convert | MB/s | Frames/s | Wall | Output |
|---|---|---|---|---|---|---|---|
| BLF to ASC | 10.0 MB | 766,694 | 13.64 s | 0.73 | 56k | 17.6 s | 49.7 MB |
| ASC to BLF | 10.4 MB | 161,290 | 3.94 s | 2.64 | 41k | 6.9 s | 2.1 MB |
| BLF to CSV | 10.0 MB | 766,694 | 11.87 s | 0.84 | 65k | 14.4 s | 39.8 MB |
| BLF to ASC | 50.0 MB | 3,833,473 | 55.79 s / 67.00 s | 0.90 / 0.75 | 69k / 57k | 59.1 s / 71.7 s | 251.9 MB |
| ASC to BLF | 52.3 MB | 806,451 | 16.94 s / 18.48 s | 3.09 / 2.83 | 48k / 44k | 20.0 s / 20.9 s | 10.5 MB |
| BLF to CSV | 50.0 MB | 3,833,473 | 72.23 s / 58.85 s | 0.69 / 0.85 | 53k / 65k | 75.2 s / 61.4 s | 202.1 MB |
| BLF to ASC | 100.0 MB | 7,666,947 | 118.67 s | 0.84 | 65k | 123.3 s | 504.9 MB |
| ASC to BLF | 105.3 MB | 1,612,903 | 36.46 s | 2.89 | 44k | 39.0 s | 21.0 MB |
| BLF to CSV | 100.0 MB | 7,666,947 | 119.64 s | 0.84 | 64k | 124.2 s | 405.2 MB |

The 50 MB cases ran twice (first / second run); the spread between runs is up to 20 %. The time
follows the number of frames (41k to 69k frames per second), not the number of bytes: a BLF holds
about five times more frames per MB than an ASC.

Reference for the same 10 MB files on the same machine: Pyodide under Node 22 took 12.14 s (BLF
to ASC), 2.97 s (ASC to BLF) and 12.03 s (BLF to CSV); native CPython 3 took 7.06 s, 1.73 s and
6.70 s. The browser is about 1.9 times slower than native CPython. A native profile of BLF to ASC
(10 MB) shows where the time goes: 2.26 s in the analysis BLF reader, 1.90 s more in the engine's
conversion to `engine.Frame` (`from_analysis`, `ns_of`), 1.83 s in `asc_lines`.

### Memory

| Case | WebAssembly memory | JS heap (page + worker) | Peak RSS, largest process | Peak RSS, all Chrome processes (baseline before) |
|---|---|---|---|---|
| BLF to ASC 10 MB | 36 MB | 13 MB | 291 MB | 838 MB (570) |
| ASC to BLF 10 MB | 36 MB | 12 MB | 235 MB | 671 MB (519) |
| BLF to CSV 10 MB | 36 MB | 11 MB | 249 MB | 625 MB (509) |
| BLF to ASC 50 MB | 43 MB | 13 MB | 332 MB / 283 MB | 610 MB (404) / 759 MB (560) |
| ASC to BLF 50 MB | 36 MB | 11 MB / 13 MB | 256 MB / 266 MB | 570 MB (381) / 591 MB (392) |
| BLF to CSV 50 MB | 36 MB | 11 MB | 250 MB / 542 MB | 571 MB (400) / 860 MB (404) |
| BLF to ASC 100 MB | 43 MB | 11 MB | 291 MB | 566 MB (356) |
| ASC to BLF 100 MB | 36 MB | 13 MB | 254 MB | 535 MB (357) |
| BLF to CSV 100 MB | 36 MB | 13 MB | 258 MB | 491 MB (359) |

The WebAssembly memory stays at 36 to 43 MB whatever the file size: nothing is held whole in
Python. The output pieces are ArrayBuffers handed to the page and joined into a Blob; Chrome keeps
large Blobs in its blob storage, so a 505 MB result did not grow the tab's process beyond 291 MB.
No case crashed the tab or the worker.

### Safari and other browsers

Safari: not measured. `safaridriver` is present (`/usr/bin/safaridriver`) but a session fails
with "You must enable 'Allow remote automation' in the Developer section of Safari Settings".
The owner must run `sudo safaridriver --enable` (or enable remote automation in Safari's Develop
settings) before Safari can be measured. Firefox and Edge were not measured in this spike.

## Decision

Ship the browser converter (M4 step 2), with a free limit of 50 MB per file.

Reasons:

- The decision rule asked for a 50 MB file converting without crashing the tab, in tens of
  seconds at most. No case crashed, up to 100 MB in and 505 MB out. A 50 MB ASC converts to BLF
  in 17 to 18 s. A 50 MB BLF converts to text in 56 to 72 s on a 2018 laptop: at the upper edge of
  the rule, and only because a BLF packs about 3.8 million frames into 50 MB.
- Memory is flat (streaming read, streamed output), so the limit is time, not memory.
- The page shows a progress bar (bytes read and frames) and can cancel within one progress step
  (a SharedArrayBuffer flag; the worker stays warm).
- The conversion is the engine's own code: the same bytes as the CLI will write.

## Consequences and follow-ups

- The 50 MB limit is a product limit, not a technical one: 100 MB worked. It keeps the slowest
  case (BLF to text) near one minute on older laptops.
- The converter pages state the measured times honestly ("about a minute" for a 50 MB BLF).
- Speed-ups, if wanted later, are in the engine, not the page: the conversion to `engine.Frame`
  costs as much as the BLF parsing itself, and the writers format per frame in Python. A
  multi-worker split per BLF container is possible but not needed now.
- Safari must be measured once the owner enables safaridriver.

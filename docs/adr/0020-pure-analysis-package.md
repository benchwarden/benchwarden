# ADR-0020: A pure `benchwarden.analysis` package for CAN traces and DBCs

- **Status:** Accepted; amended by ADR-0024 (stdlib only: own ASC/BLF readers and DBC parser,
  limits, schema version, standalone wheel)
- **Date:** 2026-10-06
- **Deciders:** project owner (Phase 7 addendum; plan recommendations accepted: "accept your
  recommendations and proceed")

## Context

The CAN-trace code lived in `core/reports/cantrace.py` (summaries, ASC captures, reading by
path) and `services/traces.py` (DBC decoding from a file). The project owner wants the same
analysis to run in the browser (Pyodide) for a public Trace Triage tool, built in a separate web
repo. That needs a package that is pure (no clock, no I/O, no logging), dependency-light and
independent of the server runtime, with golden files proving identical results elsewhere.
ARCHITECTURE §4 listed the trace code under `core/reports/`, so the layout changes.

## Decision

1. **New top-level package `src/benchwarden/analysis/`**: `model.py` (frozen dataclasses with
   `to_dict()`), `errors.py`, `load.py`, `dbc.py`, `summary.py`, `triage.py`.
   `core/reports/cantrace.py` is removed; `services/traces.py` keeps only the file I/O around
   it (reading trace files, the bench's DBC files, mapping errors). Reports (RPT-4), captures
   (`can_read save_artifact`), `can_trace_summary` and `can_read` DBC decoding call into it;
   nothing in `analysis` calls back.
2. **Purity is enforced twice**: the import-linter contract `analysis-is-pure` forbids every
   other BenchWarden package (core, drivers, services, mcp_server, admin, cli, config, demo,
   serve, errors, clock, ids); `tests/unit/analysis/test_purity.py` allows only a stdlib list
   without clock, file, network, process or logging modules, plus `can` and `cantools`, and no
   `print`/`open`/`input`/`eval`/`exec` calls. cantools stays optional (lazy import, `dbc`
   extra).
3. **Inputs are `str`/`bytes`/file-like, never paths.** A `str` is always trace text. Readers
   stream (`FrameStream`, single pass, at most `MAX_FRAMES`, `truncated` afterwards) so a large
   trace is never held in memory as frame objects. ASC and BLF timestamps are relative to the
   trace start (BLF: minus the file's start time), so the formats agree. CSV is BenchWarden's own
   format: `timestamp,id,data_hex[,extended][,dlc][,error]`.
4. **`summarize_trace(frames, dbc=None)`** keeps the `can_trace_summary` shape exactly (no MCP
   contract change); ids are keyed by (id, id type); with a DBC, `per_id` entries gain `name`.
   The MCP tool still accepts only `.asc`/`.blf` artifacts, as documented.
5. **`triage_trace(frames, dbc=None, *, bitrate=None)`** reports, grouped per kind and id
   (and signal), with the count and the first 50 timestamps and frame indices:
   - `error_frames`;
   - `missing` (a gap of 2x the cycle or more; `round(gap / cycle) - 1` frames) and `late`
     (over 1.5x). The cycle is `GenMsgCycleTime` from the DBC, else the observed median gap;
     ids with fewer than 3 frames and no DBC cycle are not checked;
   - `absent`: DBC messages with a cycle time that never appear;
   - `dlc_mismatch` and `unknown_id` (with a DBC; the id type is part of the identity);
   - `counter_break` and `checksum_stuck`, `heuristic: true`, only for signals named like a
     counter (`counter|cnt|alive|rolling|seq`, unsigned, at most 32 bits: +1 per frame, wrapping
     at the signal range) or a checksum (`crc|checksum|chk`: must change when the rest of the
     payload changes; the algorithm is unknown, so it is not verified);
   - `bus_load` only with a bitrate: bits per frame without stuffing and with worst-case
     stuffing (classic CAN formula), their mean as the estimate, and the busiest whole second.
     CAN FD frames are counted at the nominal bitrate and error frames are left out (both
     noted).
6. **Determinism.** `to_dict()` rounds floats (timestamps and seconds to 6 decimals,
   milliseconds/rates to 3, percentages to 2) and orders every list. The golden corpus
   `tests/fixtures/analysis/` (synthetic traces in ASC, BLF and CSV written by our generator,
   our own DBC, `cases.json`, expected `*.summary.json` / `*.triage.json` as canonical JSON with
   sorted keys) is the contract for other runtimes; its README explains the comparison.
7. `analysis/` joins the 95 % line and branch coverage gate.

## Consequences

- The browser tool can load `benchwarden.analysis` without pydantic, the store or the runtime.
  Whether python-can (and cantools) import cleanly under Pyodide is for the web repo to prove
  with these golden files; this repo only guarantees the package stays pure.
- python-can's ASC writer stamps its header with the writing time; that is the library's, not
  ours, and only `to_asc` (captures) is affected. The corpus generator pins those header lines.
- No requirement or invariant changes; no MCP tool, parameter or output changes.
- Run reports do not yet include triage findings per trace; `services.traces.triage` exists for
  a later phase.

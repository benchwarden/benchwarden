# BenchWarden engine: specification (v0.1)

The engine is the one data path behind the release diff, the free converter and the later
checks: **parse → decode → validate → compare → export**. ADR-0032 decides it; ADR-0033 records
how it reuses `benchwarden.analysis`. Requirement IDs here are `RT-ENG-n` (core) and `RT-CHK-n`
(checks); their tests are listed in TEST_PLAN §10 and tracked in STATUS ("Release track").

## 1. Package layout

```
src/benchwarden/engine/
  __init__.py      the public API (everything below that a caller needs)
  model.py         Frame, DecodedSignal, Event, Timeline, TraceMeta, Finding
  readers.py       format detection, open_trace(path) and read_frames(file, fmt)
  mf4.py           MF4 through python-can's MF4Reader (optional extra `mf4`, imported lazily)
  decode.py        DbcSet: one or more DBCs, J1939-aware message lookup, signal decoding
  j1939.py         29-bit J1939 identifier fields
  timeline.py      build_timeline(): one streaming pass from frames to a Timeline
  writers.py       ASC, BLF and CSV writers (deterministic; the converter and evidence slices)
  canonical.py     canonical JSON (the byte-identical output rule)
  checks/          cycle_time.py, error_frames.py, signal_range.py, config.py (M2)
  diff/            align.py, compare.py, divergence.py, evidence.py, plots.py, model.py (M3)
  report/          the self-contained HTML report, EN and DE (M3)
```

**Purity (RT-ENG-1).** The import-linter contract `engine-is-pure` forbids `core`, `drivers`,
`services`, `mcp_server`, `admin`, `cli`, `config`, `demo`, `serve` and `board`. The engine may
use `benchwarden.analysis` and the standard library; `engine/mf4.py` alone imports `can`
(python-can) and only when an MF4 file is opened. No network, no subprocess, no clock: results
never contain the wall-clock time. File access uses `pathlib` and every handle is closed by a
`with` block.

## 2. Data model

All value objects are immutable. Times inside the engine are **integer nanoseconds**
(`timestamp_ns`) on the trace's own axis (ASC and BLF: from the measurement start; CSV: as
written; MF4: from the file start). Integers keep the JSON exact across platforms.

- **Frame** (`NamedTuple`, created up to millions of times): `timestamp_ns`, `channel`
  (the file's own name, Vector numbering, `None` when the format has none), `arbitration_id`,
  `is_extended`, `is_fd`, `dlc` (the data length in bytes), `data`, `is_error_frame`,
  `direction` (`"rx"`, `"tx"` or `None`; always `None` for error frames), `is_remote`.
- **DecodedSignal**: `message`, `signal`, `timestamp_ns`, `value` (a number), `raw` (the integer
  before scaling), `unit`, `label` (the `VAL_` text when the DBC has one for the value).
- **Event**: `kind` (`error_frame`, `gap`, `first_frame`, `last_frame`, `state_change`),
  `timestamp_ns`, `channel`, `subject` (message or signal name, or the hex id), `details`
  (a small sorted mapping).
- **TraceMeta**: `file` (the base name only), `format`, `sha256`, `bytes`, `frames`,
  `error_frames`, `first_ts_ns`, `last_ts_ns`, `channels`, `frames_per_id`
  (`"<channel>:<hex id>[x]"` → count), `unknown_ids` (ids the DBCs do not know, with counts),
  `truncated`.
- **Timeline**: the trace kept compactly for checks and comparison. Per key
  `(channel, id, extended)`: timestamps (`array('q')`), DLCs (`array('B')`) and, for ids the DBCs
  know, payload rows of 8 or 64 bytes; per channel the error-frame timestamps; the events; the
  meta. Remote frames are requests, not transmissions of the message: they are counted and kept
  apart (`remote_ns`) and take no part in timing, decoding or the cycle-time check. `timeline.signal(message, signal)` decodes one signal column on demand and returns
  timestamps and values (`array('q')`, `array('d')`).
- **Finding** (shared by checks and the diff): `id`, `rule`, `severity` (`error`, `warning`,
  `info`), `message` (one sentence), `subject` (`channel`, `id`, `extended`, `message`,
  `signal`), `t_start_ns`, `t_end_ns`, `evidence` (sorted facts, numbers and short strings).

## 3. Inputs

| Format | Suffix | Reader | Notes |
|---|---|---|---|
| Vector ASC | `.asc` | `analysis.asc`, streaming over the file | Rx/Tx kept as `direction` |
| Vector BLF | `.blf` | `analysis.blf`, streaming container by container | every size checked before use (ADR-0024) |
| ASAM MDF 4 | `.mf4`, `.mdf` | python-can `MF4Reader` (asammdf) | optional extra `mf4`; CLI only |
| BenchWarden CSV | `.csv` | `analysis.load` CSV | `timestamp,id,data_hex[,extended][,dlc][,error][,fd][,channel][,remote]` |
| DBC | `.dbc` | `analysis.dbc` | several DBCs may be given |

The format comes from the suffix (case-insensitive); an unknown suffix is an input error. Every
parse problem raises an `AnalysisError` subclass with a one-sentence message and a hint.

**Unknown ids (RT-ENG-4)** are never dropped: they stay in the Timeline (timestamps and DLCs)
and are counted in `TraceMeta.unknown_ids`.

**Several DBCs (RT-ENG-5).** Messages are looked up in the order the DBCs were given; when two
DBCs define the same `(id, extended)`, the first wins and the conflict is listed in
`DbcSet.conflicts`.

## 4. J1939 (RT-ENG-6)

Built in: for every 29-bit identifier the engine derives **priority** (bits 26-28), **PGN**,
**source address** (bits 0-7) and the PDU format. PDU1 (PF < 240): the PDU specific byte is the
destination address and is not part of the PGN (PGN = DP, EDP and PF, PS = 0). PDU2 (PF ≥ 240):
the PS byte is the group extension and part of the PGN.

**SPNs are decoded only from a J1939 DBC the user supplies.** A DBC message whose
`VFrameFormat` is `J1939PG` (or any extended message of a DBC whose `ProtocolType` is `J1939`)
matches frames by PGN, ignoring priority and source address. BenchWarden ships **no SPN
definitions** (they are SAE-licensed).

## 5. Streaming (RT-ENG-2)

Readers never load a whole file: ASC is read line by line with a line limit, BLF object header
by object header with each container inflated on its own (bounded by `Limits`), CSV row by row,
MF4 in python-can's chunks. `build_timeline` consumes the frame iterator once. What the Timeline
keeps is about 18 bytes per classic frame of a known id and 9 bytes per frame of an unknown id;
`max_frames` (default 50 million) bounds it and sets `truncated`; more than `max_ids`
(65,536) distinct keys is an input error (random data reads as many ids); events are collected
lazily and only the earliest `max_events` (100,000) are kept. CSV lines are bounded like ASC
lines (`max_line_bytes`). MF4 frames pass the same `check_frame` as every other reader. A slow-marked test streams a
generated file far larger than the reader's buffers and checks the peak memory.

## 6. Determinism (RT-ENG-7)

Same inputs and the same BenchWarden version give byte-identical JSON:

- `canonical.dumps`: sorted keys, `(",", ":")` separators, UTF-8, a final newline, no NaN or
  Infinity (refused), floats rounded to 6 significant decimals where they are measurements;
- every list has a documented sort key (time, then a stable subject key);
- no wall-clock times, no absolute paths (base names only), no random ids (finding ids are
  derived from rule, subject and time).

## 7. Writers (export)

- **ASC**: Vector layout, `base hex timestamps absolute`, the header date derived from the data
  (the 1970 epoch for relative traces), never the writing time. Unlike `analysis.to_asc`,
  timestamps keep the trace's own axis, so evidence slices line up with the report.
- **BLF**: a `LOGG` header and zlib `LOG_CONTAINER`s of `CAN_MESSAGE2`, `CAN_FD_MESSAGE_64` and
  `CAN_ERROR_EXT` objects; the header's start and stop times come from the first and last
  frame. python-can reads the output (differential test).
- **CSV**: the BenchWarden CSV above; with a DBC, a decoded "long" CSV
  `timestamp,channel,id,message,signal,value,unit,label`. Cells that start with `= + - @`, a tab
  or a CR get a leading `'` (no spreadsheet formula).
- **Nothing is clamped or substituted.** ASC and BLF store channel numbers 0 to 255 and times
  from 0: a frame with a negative time or a channel name such as `CAN2` is refused with a
  `TraceFormatError` (a CSV keeps both). The one documented default: a frame without a channel
  (a CSV without the column) is written as channel 1.

## 8. Checks (M2)

Pure functions `check(timeline, dbcs, config) -> list[Finding]`, sorted by `t_start_ns`, rule
and subject. `CheckConfig` holds every threshold (defaults below).

- **RT-CHK-1 cycle time** (`cycle_time.*`): for DBC messages with `GenMsgCycleTime` P and a gap
  g between consecutive frames: `early` g < P·(1 − tol), `late` P·(1 + tol) < g < k·P,
  `timeout` g ≥ k·P (also a silence from the last frame to the trace end), `missing` the message
  never appears (or only as remote requests). Defaults tol = 0.25, k = 3. One finding per message and rule, with the count,
  the first occurrence and the worst gap; the first timeout per id is its own finding.
  Severities: timeout and missing `error`, late and early `warning`.
- **RT-CHK-2 error frames** (`error_frames.*`): per channel one `error_frames.count` finding
  (count, first and last occurrence, `warning`), and one `error_frames.burst` per burst
  (at least 2 error frames, each within 100 ms of the previous; `error` from 16 frames, else
  `warning`).
- **RT-CHK-3 signal range** (`signal.*`): `out_of_range` for decoded values outside the DBC
  [min, max] when min < max (one finding per run of consecutive frames, the worst value,
  `error`); `stuck` for a counter-named signal (`counter|cnt|alive|rolling|seq`, whole words)
  that keeps one value for at least `stuck_frames` frames (default 5) and for any signal listed
  in `stuck_signals` that keeps one value for at least `stuck_for_s` (default 2 s) while its
  message is still sent (`error` for counters, `warning` otherwise).

Each check has a fixture and its expected findings JSON under `tests/fixtures/engine/`.

## 9. Test-vector policy (RT-ENG-8)

- Fixtures are small and generated in code (`tests/fixtures/engine/generate.py`, fixed seeds):
  ASC and BLF through python-can's writers, MF4 through python-can's `MF4Writer` (asammdf), CSV
  and DBCs written as text. No real customer data, ever.
- Generated trace files are written to a temporary directory by a session fixture; only the
  DBCs and the expected JSON are checked in. A test regenerates the expected JSON and compares
  byte for byte.
- Readers are checked three ways: per-format vectors, cross-format equality (the same frames
  written as ASC, BLF, CSV and MF4 read back identically), and the existing hostile corpus of
  `tests/fixtures/analysis/` through the streaming entry points.

## 10. Coverage and performance

`engine/` is in the coverage gate at 95 % line and branch. STATUS records throughput (MB/s) and
peak memory per format for a generated file of about 100 MB.

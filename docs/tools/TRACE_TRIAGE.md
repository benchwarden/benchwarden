# Trace Triage: "Why did my test fail?"

Status: v1 spec (2026-10-10), workspace redesign (2026-10-12: §2, §3, §5, §6). Owner
decisions: the core job is failure triage for ECU validation/test engineers. It is delivered as
a browser tool with nothing to install. The AI explanation runs through our own server, and
the tool lives in its own repo,
`benchwarden-tools`. This repo provides the analysis (the pure `benchwarden.analysis` package
and its browser wheel). The report contract below is shared by both repos.

## 1. The engineer and the job

An ECU validation engineer has a failed test: a red step in the test report and a CAN trace from
the bench or HIL. Today they open the trace in CANalyzer or a log viewer and scroll for 30 to
90 minutes, looking for what happened around the failure:
- Did the ECU reset?
- Did a message stop?
- Is a signal stuck or out of range?
- What is different from the last good run?

Then they write a ticket by hand.

Trace Triage does that first pass in under a minute and says what to look at first.

## 2. Flow

Updated 2026-10-12 (workspace redesign). The page has three states: Start, Progress and the
Workspace (§3).

1. **Start.** The headline asks "Why did your CAN test fail?". One large drop zone takes every
   file at once:
   - the **failing trace**: Vector ASC or BLF, or BenchWarden CSV;
   - optional: the **DBC** (message and signal names, cycle times, value ranges), a
     **passing run** (reference trace), the **test log** (JUnit XML or a plain log with
     timestamps), or the **failure time** typed in.

   Roles are assigned automatically from the file names and contents. Each file shows as a
   role chip with a **Swap** action to correct the guess.
2. Below the drop zone, a **gallery of the 3 built-in samples** (§6): each card has a title, a
   one-line story and **Open**. A sample needs no files and no download.
3. The analysis **starts by itself** about 300 ms after a trace arrives, after the size check.
   Adding a DBC, a passing run or a test log later re-runs it on its own; the previous
   conversation and explanation are archived, not mixed with the new run. Hovering the drop
   zone or a sample card starts the worker and the Pyodide download, so the first run feels
   instant.
4. **Progress**: a checklist that shows only real steps: loading the runtime, loading the
   package, "Reading 4 352 frames…" (a live counter), then the analysis steps the engine names
   (`on_stage`, §4.1).
5. **Workspace** (§3): the deterministic verdict and story appear at once, with no consent and
   nothing sent. The analysis runs in the browser, in a Web Worker under Pyodide.
6. **AI explanation** (§5): after a one-time consent remembered in this browser, the AI
   explanation appears automatically. Only the findings are sent, never the trace or the DBC.
7. **Ask your trace** (§7) and **Copy bug report** (a ticket text with title, steps, what
   happened, evidence, attachments list).

Opening a result uses the browser history (`pushState`), so Back returns to Start. The landing
content (how it works, privacy, FAQ) stays below the fold of the page.

## 3. The workspace

A full-width app layout: a top bar, the conversation on the left (about 420 px) and a live
canvas on the right that follows the conversation.

**Top bar**
- The file chips with their roles.
- Hints that say what each missing file adds: "+ Passing run → compare", "+ DBC → signal
  names", "+ Test log → exact failure time", "Set failure time".
- An "AI on" / "AI off" chip (it also revokes the consent, §5).
- **Copy bug report** and **New analysis**.

**Left: the conversation, top to bottom**
1. **Verdict card** (deterministic): the headline, a confidence badge, the failure time and
   where it came from (test log, typed in, or inferred). The ranked causes (at most 5) are
   listed under it; each keeps its title, its timing relative to the failure ("40 ms
   before"), the node, message and signal involved, and 2 to 4 evidence facts with real units.
2. **"What happened"**, the story (deterministic, built in the page from the report):
   - the ordered steps within [-2 s, +1 s] of the failure, about 8 at most, the rest folded
     into "N more events";
   - each step shows its time, the gap to the step before ("+40 ms") and one plain sentence;
     the end of a span is its own step, worded per kind (e.g. "12.80 s EngineECU back, boot
     message EngineBoot");
   - facts from the passing run are asides, never steps;
   - no arrows between steps; a footnote says "Timing shows what happened when, not what
     caused what.";
   - clicking a step focuses the canvas on it.
3. **The AI message** (§5): before consent, a consent card with "View what is sent"; after
   consent, "In plain words", "What to check next" and "What this can't tell you". Every
   sentence has **Show me** chips that focus the canvas on the events it cites, and times in
   any AI text are links that move the canvas crosshair or window.
4. **Suggested questions** as chips.
5. **Q&A turns** (§7): plots the AI asks for appear on the canvas, and the turn shows a "Shown
   on canvas" chip. The "Engine queries" disclosure stays.
6. **Composer**, sticky at the bottom, with the Ask privacy line (§7.1).

**Right: the canvas, in tabs**
- **Timeline** (default):
  - synced lanes per node or message (silence spans, events) with the failure line;
  - pinned plots for the signals in the causes, all on one x-axis, with the DBC range and the
    problem spans marked;
  - one crosshair shared by every plot; dragging (brush) zooms in;
  - the passing run as a dashed ghost line (`reference_points`, §4.1), labelled "passing run,
    aligned on its own start";
  - zooming or panning past the stored points fetches full-resolution points from the local
    engine (`show_plot` in the worker: no model call, nothing sent);
  - plots added by the AI sit at the top, labelled "Added for your question N";
  - a brush selection offers **Ask about 12.2–12.9 s** (fills in the composer) and **Use 12.60
    s as the failure time**.
- **Compare**: the failing run against the passing run (when a reference is given): messages
  missing or new, cycle-time changes, signal ranges that changed, bus load.
- **All checks**: the triage findings (missing, late, absent, DLC, unknown id, counter,
  checksum, error frames) as a health list, one row per message, and the summary.
- **Bug report**: the deterministic draft as a preview, with **Copy**.

**Narrow screens** (under 900 px): a "Story | Canvas" switch. Tapping a step or a time link
switches to the canvas and shows "Back to story". Touch targets are at least 44 px.

**Motion**: focus and highlights never pulse; only the RUNNING dot animates, and
`prefers-reduced-motion` is respected.

States use the design system (docs/design/DESIGN.md): glyph + word + colour, mono values, real
units; light or dark follows the OS. Copy is engineer to engineer, with no over-claims.
Deterministic checks decide; AI only explains.

## 4. The report contract: `FailureReport` (schema_version 1)

Produced by `benchwarden.analysis.analyze_failure(...)` and rendered by the web tool. JSON with
stable key order, no NaN or Infinity, times in seconds from the start of the failing trace.

```text
FailureReport
  schema_version: 1
  kind: "failure_report"
  inputs:
    trace:      {name, format, frames, duration_s, channels[], truncated}
    dbc:        {name, messages, signals} | null
    reference:  {name, format, frames, duration_s} | null
    test_log:   {name, format, steps, failed_steps} | null
  failure: {time_s | null, source: "test_log" | "user" | "inferred" | "none",
            step | null, message | null}
  verdict: {headline, cause_kind | null, confidence: "high" | "medium" | "low"}
  causes[]:                                   # ranked, at most 5
    {rank, kind, title, detail, at_s, until_s | null, relation_to_failure | null,
     node | null, message: {id, extended, channel, name | null} | null,
     signal | null, evidence: [{label, value}], score (0..1), timeline_refs: [event ids]}
  timeline[]:                                 # sorted by t_s, at most 300 events
    {id, t_s, until_s | null, kind, severity: "info" | "warn" | "fail", label,
     message: {...} | null, signal | null}
  signals[]:                                  # at most 6, for the top causes (4.1)
    {message: {...}, signal, unit | null, dbc_min | null, dbc_max | null,
     window: [from_s, to_s], points: [[t_s, value], ...] (at most 600, min/max-preserving),
     reference_points: [[t_s, value], ...] | null (the passing run, see 4.1),
     marks: [{from_s, to_s, kind, label}]}
  comparison | null:
    {reference_name, missing_ids[], new_ids[], cycle_changes[], signal_range_changes[],
     bus_load: {failing_pct | null, reference_pct | null}}
  steps[]:                                    # from the test log
    {name, status: "passed" | "failed" | "error" | "skipped", t_s | null, message | null}
  bug_report: {title, body_markdown}
  triage: <TriageFindings.to_dict()>          # the existing checks
  summary: <TraceSummary.to_dict()>
  omitted: {...}
```

Cause kinds in v1:
- `ecu_reset`: a node goes silent at least 3 cycles on all its messages, then its alive counter
  restarts near 0 and/or a boot or version message appears.
- `node_silent`: silent without a restart until the end.
- `supply_dip`: a DBC signal named like a supply voltage (`*Volt*`, `KL30`, `Batt*`; whole
  words) drops below 9.0 V or by more than 2 V in a step.
- `signal_out_of_range`: a decoded value outside the DBC [min, max] (when min < max).
- `signal_stuck`: a signal at a constant invalid or extreme value while it changed in the
  reference run, or while its message's other signals change.
- `message_missing`: messages missing near the failure (from the existing checks).
- `error_burst`: error frames clustered within 100 ms.
- `differs_from_reference`: a message or signal behaving differently from the passing run.

Ranking: severity of the kind, closeness to the failure time (events within [-2 s, +0.5 s] of
the failure first), and the evidence count. Causal links are stated as timing, never as a proven
cause: "EngineECU reset 40 ms after the supply fell to 6.4 V".

### 4.1 Details decided in the implementation (v1)

The exact rules, thresholds and field descriptions are generated into
docs/reference/analysis.md ("Failure triage", "Failure report output") from the code and
`schemas/analysis/failure_report.schema.json`. What the contract above leaves open:

- **Call.** `analyze_failure(trace, fmt, *, dbc, reference, reference_fmt, test_log,
  test_log_fmt, failure_time_s, bitrate, limits, progress, trace_name, dbc_name, reference_name,
  test_log_name)`. The four `*_name` arguments (added) give the file names shown in `inputs`
  and in the bug report's attachments. `progress(frames)` counts the frames of both traces
  (failing first) and is also called between analysis steps, so cancelling works after the
  reading too. `on_stage(name)` (added 2026-10-12, optional, also on `AskSession.analyze`) is
  called as each step starts, so the page can name the real steps: `reading`, `events`,
  `decoding` (with a DBC), `comparing` (with a reference), `ranking`, in that order.
  `sample_inputs(id).as_kwargs()` is a built-in sample (§6), ready to pass.
- **Time axis.** Seconds as in the failing trace (ASC and BLF: from the measurement start). A
  CSV whose timestamps are Unix times (from 1990 on) is shifted so its first frame is 0.
- **Test logs.** JUnit XML: each `testcase` is a step; its time is the attribute or property
  `trace_time_s` (seconds on the trace axis), else `timestamp` (ISO 8601, the start) plus
  `time`, else the suite's `timestamp` plus the earlier durations (an estimate, noted). Plain
  text: one step per line, `[<time>] <STATUS> <name>[: <message>]`, the time in seconds or ISO
  8601, STATUS one of PASS/PASSED/OK/FAIL/FAILED/ERROR/SKIP/SKIPPED; other lines are ignored. ISO
  times are aligned with the trace's start date (ASC `date` line, BLF header, CSV Unix times) by
  wall-clock time; zones are ignored. DTDs are refused. `steps[].t_s` is the time of the step's
  verdict (its end).
- **`failure.step` / `message`** name the first failed step of the test log whatever the
  `source` (also when the time is typed in or inferred).
- **Added fields** (additive, schema_version stays 1): `causes[].heuristic` (true without a DBC:
  resets guessed from timing and counter-like bytes); top-level `notes[]` (one sentence each:
  what was not checked or guessed). `timeline[].kind` is a cause kind or `test_step`.
- **Plots of causes about whole messages** (added 2026-10-12). A cause that names no signal
  (`ecu_reset` without a counter restart, `node_silent`, `message_missing`,
  `differs_from_reference` "never sent", and `error_burst` when a node resets or goes silent
  within 1 s of it) plots the most telling signal of its message: not a counter or checksum;
  one with a unit first, then one with a DBC range, then DBC order; the first of those that
  changes inside the window (in the failing run, else in the reference), else the first. A
  message never sent also plots the first signal of `comparison.signal_range_changes` (one with
  a unit first). A message only the passing run sent has `points: []` and its
  `reference_points`. Marks follow the timeline: a plot shows the events of its signal, the
  events about its whole message, its node's resets and silences (a silence to the end of the
  trace runs to the window end) and error bursts linked to them. Causes that name a signal
  keep their plots as before.
- **`signals[].reference_points`** (added 2026-10-12, additive): the same signal in the passing
  reference, over the same window numbers and with the same limits as `points` (at most
  `max_signal_points`, min/max-preserving). Null without a reference, or when the reference
  has no decodable frames of the message; an empty list when it has none inside the window.
  **Time-axis caveat:** the reference stays on its own axis, in seconds from its own start;
  nothing aligns the two runs, so the page labels it "passing run, aligned on its own start".
  It is for the page only: it is never sent to the server (§5, §7.1).
- **Shapes left open above.** `comparison.missing_ids[]` / `new_ids[]`: `{message, frames}`;
  `cycle_changes[]`: `{message, failing_ms, reference_ms}` (observed median gap, changed by 20 %
  and 0.5 ms or more); `signal_range_changes[]`: `{message, signal, unit, failing: [min, max],
  reference: [min, max]}` (moved by more than 5 % of the range); `bus_load`: the busiest
  channel's estimate in each run. `omitted`: `causes`, `timeline_events`, `signals`, `steps`,
  and `comparison_<list>` when a comparison list was cut.
- **Kinds in practice.** An out-of-range value with a `VAL_` label is titled with the label
  ("BrakeStatus.Pressure invalid (255)"). `signal_stuck` covers in-range values labelled
  invalid ("Signal not available", "SNA", ...) and, with a reference, a DBC limit the passing run
  never showed. `differs_from_reference` covers a labelled state the passing run reached and the
  failing run never did ("EngineStatus.EngineState never reached RUN (2)") and ids the failing
  run never sent; its `at_s` is the passing run's time on the same axis.
- **Supply dips** are judged only for signals whose median is 10 to 16 V (12 V systems).

## 5. The AI explanation (our server)

Updated 2026-10-12 (explain v2: automatic after consent, structured and cited).

- **Consent.** The first time, the conversation shows a consent card with "View what is sent"
  (the exact payload). Accepting is remembered in this browser under a versioned
  `localStorage` key; a new consent version asks again. The "AI on" chip revokes it. When
  storage is blocked, the page asks every time. The consent covers only the explanation; Ask
  your trace keeps its own privacy copy (§7.1). Nothing is sent to `/api/*` before consent, and
  the deterministic verdict and story never need it.
- **Automatic call.** After consent, the explanation is requested by itself when a result
  opens: at most one automatic call per payload (keyed by its SHA-256, cached in
  `sessionStorage`), never while an analysis is running. A 429 or any failure falls back
  quietly to the deterministic story.
- **Request.** `POST /api/explain` with `{report, question | null}`, at most 64 KiB, no raw
  frames. `report` is the allow-list of the FailureReport: no `triage`, `summary` or signal
  points, never `signals[].reference_points`, and never file names. It now includes `timeline[].id` and `causes[].timeline_refs`
  (ids matching `^e\d{1,3}$`) so the answer can cite events. Tests prove the exclusions.
- **Response.** Claude structured output (a static JSON schema shared by the page and the
  server):

  ```text
  {headline,
   story:       [{text, refs: [event ids]}],
   next_checks: [{text, refs: [event ids]}],
   unknowns:    [text],
   explanation_markdown}            # the same content as Markdown, for copying
  ```

  plus `model`. The server drops every ref that is not the id of an event it sent. A refusal,
  a `max_tokens` cut or invalid JSON falls back to the deterministic story, without an error
  banner.
- **Server rules.** It stores nothing, logs no payloads, rate-limits per client, has a daily
  cap, and caps tokens. Without a key it answers 503. A local fake mode returns a deterministic
  structured story, labelled as a fake, so local runs and browser checks work without a key.
- **Display.** "In plain words" (the story, 2 to 4 sentences), "What to check next" and "What
  this can't tell you" (the unknowns). Each sentence carries **Show me** chips for its refs;
  times in the text are links to the canvas. The answer is labelled "Written by AI from the
  findings above. Check it against the trace."
- **Samples cost nothing.** The 3 built-in samples (§6) ship stored explanations, generated
  once with the real model and labelled "Written by AI (stored for this sample)"; opening a
  sample makes no call. Until they are generated, a sample shows the fake model's story,
  labelled as such.
- Page copy (replaces the design system's "Your files never leave your machine" for this tool):
  *"Your trace and DBC stay in your browser. With AI on, only the findings (no raw frames, no
  file names) go to our server and Anthropic's API to explain them. You can turn it off at any
  time."*

## 6. The built-in samples

Three synthetic cases (no OEM content), each a failing and a passing ASC trace at 500 kbit/s, a
DBC and a JUnit log, made by `benchwarden.analysis.sample` (`SAMPLES`, `sample_inputs(id)`).
The gallery reads `schemas/analysis/samples.json` (id, title, story), generated from `SAMPLES`.
The exact frames are in docs/reference/analysis.md ("The built-in samples"); the expected
reports are goldens (`tests/fixtures/analysis/sample/`).

### 6.1 `brownout`: "Brown-out reset while cranking"

A 20 s trace:
- `EngineStatus` (0x100, 10 ms, EngineECU): AliveCounter (4 bit), EngineState
  (0 OFF, 1 CRANK, 2 RUN), Checksum.
- `BatteryMonitor` (0x1A0, 20 ms, PowerMgmt): BattVoltage (0.01 V).
- `BrakeStatus` (0x200, 20 ms, BrakeCtrl): Pressure (0–200 bar, 255 = invalid), AliveCounter.
- `DoorStatus` (0x3A0, 50 ms, BodyCtrl).
- `EngineBoot` (0x6A0, sent once at start-up, EngineECU): SwVersion.
- The test runs a crank profile at 12.0 s. In the failing run the voltage falls to 6.4 V at
  12.25 s. EngineECU stops sending at 12.29 s, its boot frame appears at 12.80 s and the
  counter restarts at 0. BrakeCtrl reports Pressure 255 (invalid) from 12.40 s to 13.10 s. The
  step `check_engine_running` fails at 12.60 s.
- In the passing run the voltage only falls to 8.6 V and nothing resets.

Expected top cause: `ecu_reset` of EngineECU, 40 ms after `supply_dip` to 6.4 V, 310 ms before
the failure. Second: Brake pressure invalid (255). Confidence high.

### 6.2 `busoff`: "Error burst, then WheelSpeed goes silent"

A 15 s trace:
- `WheelSpeed` (0x0C8, 20 ms, ChassisCtrl): WheelSpeedFL, WheelSpeedFR (0.01 km/h),
  AliveCounter; `ChassisStatus` (0x0D0, 100 ms, ChassisCtrl): EscState, AliveCounter.
- `EngineStatus` (0x100, 10 ms, EngineECU), `BrakeStatus` (0x200, 20 ms, BrakeCtrl),
  `DoorStatus` (0x3A0, 50 ms, BodyCtrl).
- The car accelerates to 30 km/h by 7.0 s. In the failing run 32 error frames, 4 ms apart, hit
  the bus from 8.000 s to 8.124 s; ChassisCtrl sends its last frame at 7.98 s and nothing
  after, while the other nodes carry on. `check_wheel_speed` fails at 8.60 s.
- The passing run has no error frames and WheelSpeed runs to the end.

Expected: `node_silent` of ChassisCtrl until the end of the trace, 620 ms before the failure,
then `error_burst` (32 error frames in 124 ms). Confidence high. There is no bus-off cause
kind: the report states the silence and the burst side by side, as timing, and the sample's
title does not claim a bus-off. Plot: `WheelSpeed.WheelSpeedFL` (km/h), the most telling
signal of the silent message, stopping at 30 km/h at 7.98 s, with the silence (7.98 s to the
end of the window) and the error burst marked, over the passing run's ghost line.

### 6.3 `flash`: "BmsLimits missing after a firmware flash"

A 10 s trace, recorded after the flash:
- `BmsStatus` (0x2F0, 100 ms, BatteryMgmt): PackVoltage, BmsState (INIT, STANDBY, READY),
  AliveCounter; `BmsLimits` (0x2F1, 100 ms, BatteryMgmt); `BmsBoot` (0x6F0, once): SwMajor,
  SwMinor, SwPatch.
- `ChargerStatus` (0x310, 100 ms, OnBoardCharger): ChargeCurrent.
- The test log flashes the BMS (`flash_bms_firmware`, ending at 0.0 s), waits for READY
  (0.52 s) and fails `check_bms_limits` at 2.00 s. The new firmware (2.0.0) never sends
  BmsLimits and the charger stays at 0 A.
- In the passing run (firmware 1.4.2) BmsLimits comes every 100 ms from 0.52 s and the charger
  ramps to 16 A.

Expected top cause: `differs_from_reference`, "BmsLimits was never sent" (its time is the
passing run's first frame, 0.52 s, 1.48 s before the failure). Confidence medium. The
comparison lists BmsLimits as missing and the changed ranges of ChargeCurrent and the BmsBoot
version. Plots: `BmsLimits.MaxChargeCurrent` from the passing run only (`points` is empty,
`reference_points` holds 32 A from 0.52 s, the "never sent" mark at 0.52 s), and
`ChargerStatus.ChargeCurrent`, the first changed signal range with a unit: 0 A here, ramping to
16 A in the passing run.

## 7. Ask your trace (v1)

After the analysis, the engineer can ask questions in plain words. For example:
- "What did BrakeCtrl do in the 2 s before the reset?"
- "Plot BattVoltage and EngineState from 11 s to 14 s."
- "Which messages stopped when EngineECU reset?"

Claude answers in words and plots, and every fact in the answer comes from the local engine.

### 7.1 How it works (the trace stays in the browser)

1. The browser sends the question and the conversation so far to `POST /api/ask` on our server.
   The server adds a fixed system prompt, a trimmed FailureReport summary (the §5 allow-list)
   and the **fixed tool list** (7.2), then calls Claude once.
2. If Claude wants data, the response holds `tool_use` blocks. The browser runs each one on
   the local engine (`AskSession.call`) and sends back `tool_result` blocks with the small
   answers. Then it calls `/api/ask` again. Every round is one stateless request; the browser
   holds the conversation.
3. When Claude answers (`end_turn`), the page shows the text and renders any plots that Claude
   asked for with `show_plot`, from the full-resolution local data.

**What leaves the browser:**
- the question;
- the engine's answers to Claude's queries: names, times, statistics, events, and value series
  of at most 60 points.

**What never leaves the browser:** raw frames, the trace and DBC files, and full-resolution
plot data.

Page copy: *"Ask your trace sends your question and the engine's answers (names, times,
statistics, at most 60 values per series) to our server and Anthropic's API. Your trace and DBC
stay in your browser."*

### 7.2 The engine tools (fixed, bounded)

The specs live in one place: `benchwarden.analysis.ask.TOOL_SPECS`, written to
`schemas/analysis/ask_tools.json` (a test keeps them identical). The web repo copies that file
with the wheel, and the server sends only that list. Every result is JSON. The part sent to
the model is at most 8 KiB; longer lists are cut and report how much was omitted. Bad arguments
return `{"error": "<one sentence>", "hint": ...}` and never raise. Times are seconds on the
failing trace's axis.

| Tool | Arguments | Returns (to the model) |
|---|---|---|
| `overview` | none | trace and DBC meta, channels, duration, nodes with their messages, top messages by count, the failure and the verdict, cause titles |
| `find_signals` | `query`, `limit ≤ 20` | matching message and signal names: id, sender, unit, DBC range, value labels |
| `signal_stats` | `message`, `signal`, `from_s?`, `to_s?` | n, min/max (with times), mean, first/last, number of changes, out-of-range spans, time spent per labelled value |
| `signal_series` | `message`, `signal`, `from_s`, `to_s`, `max_points ≤ 60` | min/max-preserving points |
| `when` | `message`, `signal`, `op` (`<`, `<=`, `>`, `>=`, `==`, `!=`, `changes`), `value?`, `from_s?`, `to_s?`, `limit ≤ 20` | the spans (or change times) where the condition holds |
| `message_timing` | `message` (name or id), `from_s?`, `to_s?` | count, cycle (DBC or observed), gaps of ≥ 1.5 cycles (≤ 20), first/last |
| `node_activity` | `node`, `from_s?`, `to_s?` | per message: count, first/last, silences; the node's overall silences |
| `events` | `from_s?`, `to_s?`, `kinds?` | timeline events of the FailureReport in the window (≤ 50) |
| `compare_signal` | `message`, `signal`, `from_s?`, `to_s?` | the same statistics on the failing and the reference trace (needs a reference) |
| `show_plot` | `series: [{message, signal}] ≤ 4`, `from_s`, `to_s`, `title` | `{shown: true}` plus each series' stats. The UI gets the full-resolution points (≤ 2000 per series) |

#### 7.2.1 Details decided in the implementation (v1)

The exact rules are generated into docs/reference/analysis.md ("Ask your trace") from
`benchwarden.analysis.ask`. What the table above leaves open:

- **Calls.** `AskSession.open(trace, fmt, *, dbc, reference, reference_fmt, report, limits,
  progress, bitrate, trace_name, dbc_name, reference_name)`; `AskSession.analyze(<the arguments
  of analyze_failure>)` returns `(FailureReport, AskSession)` from one read of the files (both
  use `failure.prepare`). Without `report`, the session runs the failure analysis itself when
  `overview`, `events` or `show_plot` first needs it. `call(name, args)` takes a mapping or JSON
  text and returns `ToolResult(for_model, for_ui)`; `call_json` returns that as JSON text.
  `suggested_questions(report, *, dbc=None)`: the DBC (added, optional) names the sending ECU.
- **Arguments.** Unchanged names. `limit` (default 10 for `find_signals`, 20 for `when`) and
  `max_points` (default 60, at least 2) are optional; `message` is a string or an integer;
  `when.value` is a number or a value label (`"RUN"`); `events.kinds` are the cause kinds and
  `test_step`. Windows are `[from_s, to_s]`, both included, default the failing trace's first
  and last frame, and must overlap it; `from_s < to_s` when both are given.
- **Lookups.** Messages by DBC name (exact, then ignoring case), `0x1A0` or `416` (standard id
  first); a message on several channels is read on the one with the most frames. Signals by
  exact name, then ignoring case. Errors name close matches (difflib), or the message that
  has a signal of that name.
- **Spans** (`when`, out-of-range): from the first frame where the condition holds to the next
  frame where it does not; when the message was silent (≥ 3 cycles) right after, `to_s` is the
  run's last frame and `silent_until_s` the next frame. **Time at a labelled value**: each frame
  holds until the next one, at most one cycle. **Gaps** (`message_timing`): ≥ 1.5 cycles,
  overlapping the window, `missing = round(gap / cycle) - 1`, a final `to_s: null` when the
  message never came back. **Silences** (`node_activity`): ≥ 3 cycles; the node is silent when
  none of its cyclic messages sends meanwhile.
- **`compare_signal`** applies the same window to each trace's own axis (default: each whole
  trace). **`events`** lists fail, then warn, then info events up to 50, in time order.
- **`show_plot`'s `for_ui`**: `{title, window, series: [...]}`, each series in the shape of the
  report's `signals[]` item (`message`, `signal`, `unit`, `dbc_min`, `dbc_max`, `window`,
  `points` ≤ 2000, `reference_points` ≤ 2000 or null, `marks`); the marks are the report
  timeline's events of that signal, the events about its whole message, the resets and
  silences of its node and the error bursts within 1 s of those (as in §4.1), labelled with
  the event's label. `reference_points` follows §4.1 (the passing run on its own axis) and is never
  part of `for_model`.
- **Size.** 8 KiB is measured on compact JSON (`ask.dumps`, UTF-8). Each list has a cap; if the
  result is still larger, the largest list is cut further. `omitted` counts the dropped items
  per list, keyed by its path (`"messages"`, `"failing.labelled"`). Strings are cut to 200
  characters.

### 7.3 The server endpoint `POST /api/ask`

- **Request:** `{messages, report}`.
  - `messages` is the Anthropic message list kept by the browser. User turns are a question
    (≤ 500 characters) or `tool_result` blocks: at most 8 per turn, each ≤ 8 KiB, answering
    `tool_use` ids from the previous assistant turn. Assistant turns are echoed unchanged from
    earlier responses (thinking blocks included).
  - `report` is the §5 allow-list.
  - The body is at most 256 KiB, with at most 10 questions and 12 tool rounds per question.
- **Response:** `{stop_reason, content, model}`, where `content` is the assistant blocks as
  returned.
- **Limits:**
  - one model call per request;
  - the explain endpoint's rate limits and daily cap;
  - the system prompt and tool list are fixed on the server and cached;
  - questions that are not about the trace get a short refusal from the model, as the system
    prompt instructs.
- **Model:** `ASK_MODEL` (default `claude-opus-5`) with adaptive thinking, medium effort and the
  server-side refusal fallbacks.
- **No key:** 503, as for explain.
- **Local `--fake-anthropic`:** a scripted fake model that calls `overview`, `find_signals`,
  `signal_stats` and `show_plot` for the first signal it can match in the question, then
  answers from those results. It is labelled as a fake, so the whole loop can be tried without
  a key.

### 7.4 The UI

- Ask lives in the workspace conversation (§3): 3 suggested questions as chips (from
  `benchwarden.analysis.ask.suggested_questions(report)`) and the composer at the bottom.
- The conversation shows each question and the answer (Markdown, rendered safely). Plots the
  model asks for with `show_plot` are pinned on the canvas ("Added for your question N") and
  the turn shows a "Shown on canvas" chip.
- An "Engine queries" disclosure per answer lists every tool call, its arguments and what was
  returned, so the engineer can check each number.
- Each answer is labelled *"Written by AI from the engine's answers. Check it against the
  trace."*, with a Copy button.
- "View what is sent" is available before the first question.
- Progress shows "Querying EngineStatus.AliveCounter…" while tools run.
- Stop cancels the loop.

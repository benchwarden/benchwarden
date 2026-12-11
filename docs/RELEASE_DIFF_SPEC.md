# BenchWarden release diff: specification (v0.1)

Two traces of the same test go in: run **A** passed, run **B** failed. One or more DBCs describe
the bus. Out come what changed, the first point where the runs diverge, the likely cause
(labelled as likely, with its evidence) and a report. Requirement IDs are `RT-DIFF-n`; tests in
TEST_PLAN §10. The engine underneath is `docs/ENGINE_SPEC.md`.

## 1. Alignment (RT-DIFF-1)

Each run gets an origin t0 on its own axis; every compared time is **aligned time**
`t - t0` (integer ns).

- Default: t0 is the first frame of the run.
- `--anchor id:<hex>[x]`: t0 is the first frame with that id (`x` = extended id).
- `--anchor signal:<Message>.<Signal><op><value>`, op one of `=`, `!=`, `>`, `>=`, `<`, `<=`:
  t0 is the first frame where the condition becomes true (an edge: false or absent before,
  true now). `<value>` is a number or a `VAL_` label.

The anchor must exist in both runs, else the diff stops with an input error (exit 2). The
report states the mode, both origins and the offset `B.t0 - A.t0` on the file axes.

## 2. Differences (RT-DIFF-2)

Each difference is a `Finding` (ENGINE_SPEC §2) with `rule` `diff.<kind>`, sorted by aligned
time, then rule, then subject.

| Kind | When | Severity |
|---|---|---|
| `id_only_in_pass` | an id with at least 3 frames in A has none in B | error |
| `id_only_in_fail` | an id with at least 3 frames in B has none in A | warning |
| `message_dropout` | an id sent in both stops in B for at least 3 of A's median periods while A kept sending it (2 frames or more) in that aligned interval; its time is when B's next frame was due (last frame + A's period). A recording that simply ends earlier is not a dropout. | error |
| `cycle_time_changed` | the median period of an id differs by more than 20 % and 1 ms | warning |
| `dlc_changed` | the set of DLCs seen for an id differs | warning |
| `error_frames_new` | B has error frames on a channel where A has none, or more than twice A's count | error |
| `signal_out_of_range_new` | B has values outside the DBC [min, max] for a signal A kept inside it | error |
| `signal_deviation` | a signal's value in B differs from A's at the same aligned time beyond the tolerance for 3 consecutive B frames | warning |
| `signal_states_changed` | a labelled signal (`VAL_`) reached states in one run that it never reached in the other | warning |
| `finding_new` | a check finding (M2) in B with no finding of the same rule and subject in A; not for rules a kind above already covers (out of range, error frames), a timeout of an id with a dropout, or late/early of an id with a cycle-time change | its own severity |
| `finding_changed` | the same rule and subject in both, with a count at least twice A's | warning |

**Signal tolerance.** `max(2 × scale, 2 % of the DBC range)`; without a DBC range, 2 % of A's
observed span, at least `2 × scale`. Counter- and checksum-named signals
(`counter|cnt|alive|rolling|seq|crc|checksum|chk`, whole words) are never compared by value:
their values differ between any two runs by design.

**Relevant difference.** A difference of severity `error` or `warning`. `info` differences are
listed but do not change the exit code.

## 3. First divergence (RT-DIFF-3)

The earliest aligned time of any relevant difference that has a time (`id_only_in_pass` and
`signal_states_changed` have none; the others have the first B frame, or the last A-matching
frame, where they start). Ties are broken by severity, then rule order of the table above, then
subject.

The **story** is the 3 to 5 events before the divergence from either run, within 10 s, each
tagged `pass` or `fail`: error frames, gaps, the first or last frame of an id, and state changes
of labelled signals. An event both runs have (same kind, subject and label within 50 ms) is one
item tagged `both`. The divergence itself closes the story.

## 4. Likely cause (RT-DIFF-4)

The likely cause is **always labelled "likely"** and lists its evidence (each a fact with its
time and run). It is the first divergence's difference, described in plain words, with:

- the facts of that difference (times, periods, values, counts);
- the other relevant differences that start within 1 s after it on the same message or node
  (named as "follows", never as "caused by");
- for a dropout: whether the other messages of the same sender (`BO_` transmitter) stopped too
  (a silent ECU) or kept sending (a single message stopped).

It is **`undetermined`** when (i) there is no relevant difference with a time, (ii) two relevant
differences of different kinds start within 50 ms of each other on different messages, or (iii)
the runs are aligned on the first frame and B starts more than 1 s later than A relative to an
id both share (the alignment itself is in doubt). The report then says why and suggests an
anchor.

## 5. Ranking (RT-DIFF-5)

The top 10 differences: severity (error, warning, info), then aligned time, then rule and
subject. All differences stay in `diff.json`; the report shows the top 10 and the rest folded.

## 6. Evidence bundle (RT-DIFF-6)

For each top difference with a time: the frames of both runs within ±10 s of it (aligned), as
ASC files that keep each trace's own timestamps (ENGINE_SPEC §7), at
`evidence/<NN>-<kind>/pass.asc` and `fail.asc`. `evidence/manifest.json` lists every slice with
its window, frame count and sha256, the input files' and DBCs' sha256 and the tool version.
The slices are written while each trace streams past (one pass per run), at most 500,000 frames
per slice; a cut slice ends with a `// cut at` comment line.

## 7. `diff.json` schema v1 (RT-DIFF-7)

Canonical JSON (ENGINE_SPEC §6). JSON Schema: `schemas/engine/diff.schema.json`.

```json
{
  "schema": "benchwarden.diff",
  "schema_version": 1,
  "tool": {"name": "benchwarden", "version": "0.1.0"},
  "inputs": {
    "pass": {"file": "pass.blf", "format": "blf", "sha256": "…", "bytes": 0, "frames": 0,
             "error_frames": 0, "first_ts_ns": 0, "last_ts_ns": 0, "channels": ["1"],
             "ids": 0, "unknown_ids": 0, "truncated": false},
    "fail": {"…": "same shape"},
    "dbcs": [{"file": "body.dbc", "sha256": "…", "messages": 0, "conflicts": []}]
  },
  "options": {"anchor": null, "lang": "en", "cycle_tolerance": 0.25, "timeout_cycles": 3},
  "alignment": {"mode": "first_frame", "anchor": null, "pass_t0_ns": 0, "fail_t0_ns": 0,
                "offset_ns": 0},
  "summary": {"verdict": "differences_found", "relevant": 0,
              "counts": {"error": 0, "warning": 0, "info": 0}},
  "first_divergence": {
    "t_ns": 0, "difference": "<finding id>",
    "story": [{"run": "pass", "t_ns": 0, "kind": "gap", "subject": "…", "details": {}}],
    "likely_cause": {"status": "likely", "statement": "…", "evidence": [], "follows": [],
                     "reason": null}
  },
  "likely_cause": {"…": "the same object; present also without a divergence"},
  "differences": [],
  "top": ["<finding id>"],
  "findings": {"pass": [], "fail": []},
  "evidence": [{"difference": "<finding id>", "dir": "evidence/01-message_dropout",
                "window_ns": [0, 0], "pass_frames": 0, "fail_frames": 0}],
  "omitted": {"differences": 0}
}
```

`first_divergence` is `null` when there is no relevant difference with a time; the top-level
`likely_cause` is always present (the same object as inside `first_divergence`).
`likely_cause.status` is `likely` or `undetermined`; then `reason` is `no_divergence`,
`alignment` or `ambiguous`, `statement` says why, and `evidence` may be empty.
`summary.verdict` is `no_relevant_difference` or `differences_found`. Remote frames are requests
and take no part in timing (ENGINE_SPEC §2).

## 8. Report (RT-DIFF-8)

One self-contained HTML file: inline CSS, inline SVG plots, no script, no external request
(fonts fall back to the system stacks, as the run report does). English or German
(`--lang en|de`). Sections:

1. **Summary**: the verdict, counts by severity, the first divergence in one sentence, the
   likely cause with the word "likely" and its evidence.
2. **First divergence**: the story as a short timeline, both runs side by side.
3. **Findings**: the top 10 (severity glyph and word, aligned time, subject, what changed); the
   rest folded in a `<details>`.
4. **Signals around the divergence**: up to 4 plots, both runs overlaid on the aligned axis,
   ±10 s, at most 600 points per run (min and max per bucket).
5. **Inputs**: files, formats, sha256, frames, channels, DBCs, options, alignment, tool version.

Footer: "Generated with BenchWarden" and "BenchWarden is a test-analysis tool. It is not a
safety function and is not certified." (German: "Erstellt mit BenchWarden"; "BenchWarden ist ein
Werkzeug zur Testanalyse. Es ist keine Sicherheitsfunktion und nicht zertifiziert.")

## 9. CLI contract (RT-DIFF-9)

```
benchwarden diff PASS FAIL --dbc FILE [--dbc FILE ...] [--anchor SPEC] [--lang en|de]
                 --out DIR [--force] [--json]
```

- Writes `DIR/report.html`, `DIR/diff.json` and `DIR/evidence/`. `DIR` must not exist or be
  empty; `--force` replaces those three outputs and nothing else.
- `--json` prints the summary (verdict, counts, first divergence) as JSON to stdout.
- Exit codes: **0** no relevant difference; **1** relevant differences found; **2** input error
  (unreadable or unknown trace, bad DBC, anchor not found, bad option, output directory not
  empty) and any internal error, so a crash is never read as "differences found". Errors are
  one sentence plus a hint on stderr.
- Installed with the package (`benchwarden` entry point). `mf4` inputs need
  `pip install "benchwarden[mf4]"`; without it the error says so (exit 2).

```
benchwarden convert SOURCE TARGET [--dbc FILE ...] [--force]
```

Converts between BLF, ASC and CSV (MF4 is read only); with `--dbc` and a `.csv` target, writes
the decoded long CSV. Writes through a `.part` file and renames it. Exit 0, or 2 on an error.

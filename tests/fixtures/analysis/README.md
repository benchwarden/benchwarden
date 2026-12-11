# Analysis golden corpus

Expected results of `benchwarden.analysis` (ADR-0020), for this repo's tests and for any other
runtime of the same package (e.g. the browser under Pyodide) to prove identical results.

## Files

- `bus.asc`, `bus.blf`, `bus.csv`: the same synthetic 2 s trace in three formats, written by
  `generate.py` (python-can writers). What it contains is listed in `generate.py`.
- `ecu.dbc`: a DBC written for this corpus (no third-party content).
- `cases.json`: the cases: `name`, `trace`, `format` (`asc`/`blf`/`csv`), `dbc` (file or null),
  `bitrate` (bit/s or null).
- `<name>.summary.json`: `summarize_trace(read_trace(trace, format), dbc).to_dict()`.
- `<name>.triage.json`: `triage_trace(read_trace(trace, format), dbc, bitrate=bitrate).to_dict()`.

Both outputs carry `schema_version` and validate against `schemas/analysis/summary.schema.json`
and `schemas/analysis/triage.schema.json` (fields and units: docs/reference/analysis.md).
`analyze_trace(...)` returns the same two results from one pass.

## Comparing

Serialise the result with sorted keys, a 2-space indent and a trailing newline (Python:
`json.dumps(data, sort_keys=True, indent=2, ensure_ascii=False) + "\n"`) and compare the text
byte for byte. Floats are rounded inside `to_dict()`, so the text is platform-independent.

The trace bytes are passed to the loaders directly (`str`/`bytes`/file-like); the package never
opens files itself.

## Regenerating

- Inputs: `uv run python tests/fixtures/analysis/generate.py` (only when the corpus changes).
- Expected outputs: `BW_UPDATE_GOLDEN=1 uv run pytest tests/unit/analysis`; review the diff.

## Failure reports of the built-in samples

`sample/` holds the expected `analyze_failure(...).to_dict()` of the built-in samples
(`benchwarden.analysis.sample_inputs(id)`, docs/tools/TRACE_TRIAGE.md §6): the brown-out sample
and its variants, `failure_report.busoff.json` and `failure_report.flash.json`.
`sample/cases.json` lists, per golden `sample/<name>.json`, the sample (`sample`, default
`brownout`), which trace is analysed (`trace`, or `reference` to analyse the passing run), the
keyword arguments dropped from `sample_inputs(id).as_kwargs()` and those added. They validate against
`schemas/analysis/failure_report.schema.json`; compare them byte for byte as above (with
`allow_nan=False`). `BW_UPDATE_GOLDEN=1 uv run pytest tests/unit/analysis` regenerates them.

## Ask your trace on the built-in sample

`sample/ask_calls.json` is a scripted list of `[name, args]` tool calls (docs/tools/TRACE_TRIAGE.md
§7.2) on `AskSession.analyze(**sample_inputs().as_kwargs())`; `sample/ask_results.json` holds each
call with its `for_model` and `for_ui`, compared byte for byte as above (bad calls included: they
return `{"error", "hint"}`). `BW_UPDATE_GOLDEN=1 uv run pytest tests/unit/analysis/test_ask.py`
regenerates it.

## Other runtimes and hostile input

`hostile.py` builds hostile inputs in memory (standard library only) and `run_case()` checks
one: the documented error or bounded output, within a time budget; `failure_cases()` and
`run_failure_case()` do the same for `analyze_failure` (hostile test logs: DTDs, entity bombs,
floods, garbage; hostile traces through the failure path), and `ask_cases()` with
`run_ask_case()` run every "Ask your trace" tool, hostile arguments included, on those traces.
pytest runs them (`tests/unit/analysis/test_hostile.py`, `test_ask.py`), and so does the Pyodide
check, together with the golden cases, on the standalone wheel:

    uv run python scripts/build_analysis_wheel.py --out dist
    npm i --no-save --no-package-lock pyodide@314.0.7
    node scripts/pyodide_check.mjs dist/benchwarden_analysis-*-py3-none-any.whl

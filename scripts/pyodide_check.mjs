// Run benchwarden.analysis under Pyodide (Node), the way the browser Trace Triage tool runs it.
//
//   uv run python scripts/build_analysis_wheel.py --out dist
//   npm i --no-save pyodide@314.0.7            # or PYODIDE_MODULE=/path/to/pyodide.mjs
//   node scripts/pyodide_check.mjs dist/benchwarden_analysis-<version>-py3-none-any.whl [--perf FILE.asc]
//
// The wheel is unpacked into Pyodide's site-packages from the local file (no network, no
// micropip); Pyodide itself comes from the npm package. Then:
// - importing benchwarden.analysis must load nothing outside the standard library;
// - every case of tests/fixtures/analysis/cases.json must match its golden JSON byte for byte;
// - analyze_failure on the built-in samples (tests/fixtures/analysis/sample/cases.json) must
//   match their golden failure reports byte for byte;
// - "Ask your trace": an AskSession on the sample must answer the calls of
//   tests/fixtures/analysis/sample/ask_calls.json exactly as ask_results.json, and TOOL_SPECS must
//   equal schemas/analysis/ask_tools.json;
// - every case of tests/fixtures/analysis/hostile.py (cases(), failure_cases() and ask_cases())
//   must end with the documented error or bounded output within PYODIDE_BUDGET_FACTOR (default 4)
//   times its CPython time budget.
// Exits non-zero on any failure. Prints timings; never touches the network itself.

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const CORPUS = path.join(ROOT, "tests", "fixtures", "analysis");
const args = process.argv.slice(2);
const wheel = args.find((a) => a.endsWith(".whl"));
const perfIndex = args.indexOf("--perf");
const perfFile = perfIndex >= 0 ? args[perfIndex + 1] : null;
const factor = Number(process.env.PYODIDE_BUDGET_FACTOR ?? "4");
if (!wheel || !fs.existsSync(wheel)) {
  console.error("Pass the wheel built by scripts/build_analysis_wheel.py.");
  process.exit(2);
}

const { loadPyodide } = await import(process.env.PYODIDE_MODULE ?? "pyodide");
const t0 = Date.now();
const py = await loadPyodide();
console.log(`pyodide ${py.version}, ${py.runPython("import sys; sys.version.split()[0]")}, loaded in ${Date.now() - t0} ms`);

py.FS.mkdirTree("/check/corpus/sample");
py.FS.writeFile("/check/analysis.whl", fs.readFileSync(wheel));
for (const sub of ["", "sample"]) {
  for (const name of fs.readdirSync(path.join(CORPUS, sub))) {
    const file = path.join(CORPUS, sub, name);
    if (fs.statSync(file).isFile()) py.FS.writeFile(`/check/corpus/${sub ? sub + "/" : ""}${name}`, fs.readFileSync(file));
  }
}
py.FS.writeFile("/check/ask_tools.json", fs.readFileSync(path.join(ROOT, "schemas", "analysis", "ask_tools.json")));
if (perfFile) py.FS.writeFile("/check/perf.asc", fs.readFileSync(perfFile));

py.globals.set("budget_factor", factor);
py.globals.set("perf", Boolean(perfFile));
const report = py.runPython(`
import json, site, sys, time, zipfile, importlib.util
from pathlib import Path

target = site.getsitepackages()[0]
zipfile.ZipFile("/check/analysis.whl").extractall(target)  # a pure wheel: unpacking installs it

before = set(sys.modules)
start = time.perf_counter()
import benchwarden.analysis as A
import_s = time.perf_counter() - start
new = sorted(set(sys.modules) - before)
foreign = [m for m in new if m.split(".")[0] not in sys.stdlib_module_names and m.split(".")[0] != "benchwarden"]
failures = [f"import loaded non-stdlib modules: {foreign}"] if foreign else []

corpus = Path("/check/corpus")
golden = 0
for case in json.loads((corpus / "cases.json").read_text()):
    trace = (corpus / case["trace"]).read_bytes()
    dbc = A.load_dbc((corpus / case["dbc"]).read_bytes()) if case["dbc"] else None
    s = A.summarize_trace(A.read_trace(trace, case["format"]), dbc).to_dict()
    t = A.triage_trace(A.read_trace(trace, case["format"]), dbc, bitrate=case["bitrate"]).to_dict()
    for kind, got in (("summary", s), ("triage", t)):
        text = json.dumps(got, sort_keys=True, indent=2, ensure_ascii=False) + "\\n"
        if text != (corpus / f"{case['name']}.{kind}.json").read_text(encoding="utf-8"):
            failures.append(f"golden {case['name']}.{kind}.json differs")
        golden += 1

sample = corpus / "sample"
failure_s = {}
for case in json.loads((sample / "cases.json").read_text()):
    kwargs = dict(A.sample_inputs(case.get("sample", "brownout")).as_kwargs())
    kwargs["trace"] = kwargs[case["trace"]]
    for name in case["drop"]:
        del kwargs[name]
    kwargs.update(case["set"])
    start = time.perf_counter()
    got = A.analyze_failure(**kwargs).to_dict()
    failure_s[case["name"]] = round(time.perf_counter() - start, 3)
    text = json.dumps(got, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False) + "\\n"
    if text != (sample / f"{case['name']}.json").read_text(encoding="utf-8"):
        failures.append(f"golden sample/{case['name']}.json differs")
    golden += 1

_, session = A.AskSession.analyze(**A.sample_inputs().as_kwargs())
ask_s = {}
got = []
for name, args in json.loads((sample / "ask_calls.json").read_text()):
    start = time.perf_counter()
    got.append({"name": name, "args": args, **session.call(name, args).to_dict()})
    ask_s[name] = round(ask_s.get(name, 0.0) + time.perf_counter() - start, 3)
text = json.dumps(got, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False) + "\\n"
if text != (sample / "ask_results.json").read_text(encoding="utf-8"):
    failures.append("golden sample/ask_results.json differs")
golden += 1
if json.loads(Path("/check/ask_tools.json").read_text()) != list(A.TOOL_SPECS):
    failures.append("schemas/analysis/ask_tools.json differs from TOOL_SPECS")

spec = importlib.util.spec_from_file_location("hostile", corpus / "hostile.py")
hostile = importlib.util.module_from_spec(spec)
sys.modules["hostile"] = hostile
spec.loader.exec_module(hostile)
times = {}
for case in hostile.cases():
    start = time.perf_counter()
    problem = hostile.run_case(case, A, budget_factor=budget_factor)
    times[case.name] = round(time.perf_counter() - start, 3)
    if problem:
        failures.append(f"hostile {case.name}: {problem}")
for case in hostile.failure_cases():
    start = time.perf_counter()
    problem = hostile.run_failure_case(case, A, budget_factor=budget_factor)
    times[case.name] = round(time.perf_counter() - start, 3)
    if problem:
        failures.append(f"hostile {case.name}: {problem}")
for case in hostile.ask_cases():
    start = time.perf_counter()
    problem = hostile.run_ask_case(case, A, budget_factor=budget_factor)
    times["ask " + case.name] = round(time.perf_counter() - start, 3)
    if problem:
        failures.append(f"hostile ask {case.name}: {problem}")

perf_s = None
if perf:
    data = Path("/check/perf.asc").read_bytes()
    start = time.perf_counter()
    result = A.triage_trace(A.read_trace(data, "asc"), bitrate=500_000)
    perf_s = [result.frames, round(time.perf_counter() - start, 2)]

json.dumps({
    "version": A.__version__, "import_s": round(import_s, 3), "modules": len(new),
    "golden": golden, "failure_s": failure_s, "ask_s": ask_s, "hostile": times, "perf": perf_s,
    "failures": failures,
})
`);
const result = JSON.parse(report);
console.log(`benchwarden.analysis ${result.version}: import ${result.import_s} s, ${result.modules} modules`);
console.log(`golden files compared: ${result.golden}`);
for (const [name, seconds] of Object.entries(result.failure_s)) console.log(`analyze_failure ${name}: ${seconds} s`);
for (const [name, seconds] of Object.entries(result.ask_s)) console.log(`ask ${name}: ${seconds} s`);
for (const [name, seconds] of Object.entries(result.hostile)) console.log(`hostile ${name}: ${seconds} s`);
if (result.perf) console.log(`perf: triage of ${result.perf[0]} frames in ${result.perf[1]} s`);
for (const failure of result.failures) console.error(`FAIL ${failure}`);
console.log(result.failures.length ? `${result.failures.length} failure(s)` : "all checks passed");
process.exit(result.failures.length ? 1 : 0);

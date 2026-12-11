"""The standalone `benchwarden-analysis` wheel for the browser (ADR-0020,
scripts/build_analysis_wheel.py): only `benchwarden/__init__.py` and `benchwarden/analysis/**`,
the licenses, no dependencies, and it runs the golden corpus with nothing but the standard
library on the path: the trace goldens, the failure reports of the built-in samples and the
"Ask your trace" golden call sequence."""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import subprocess
import sys
import zipfile
from pathlib import Path
from types import ModuleType

import benchwarden

ROOT = Path(__file__).resolve().parents[1]


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "build_analysis_wheel", ROOT / "scripts" / "build_analysis_wheel.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_wheel_holds_only_the_analysis_and_engine_packages_and_the_licenses(
    tmp_path: Path,
) -> None:
    wheel = _load().build(tmp_path)
    version = benchwarden.__version__
    assert wheel.name == f"benchwarden_analysis-{version}-py3-none-any.whl"
    info = f"benchwarden_analysis-{version}.dist-info"
    sources = sorted(p.name for p in (ROOT / "src/benchwarden/analysis").glob("*.py"))
    # failure triage and the built-in sample run in the browser too
    failure = {"failure.py", "events.py", "sigchecks.py", "signals.py", "report.py"}
    assert failure | {"testlog.py", "sample.py", "ask.py"} <= set(sources)
    with zipfile.ZipFile(wheel) as zf:
        names = zf.namelist()
        assert sorted(names) == sorted(
            [
                "benchwarden/__init__.py",
                "benchwarden/disclaimer.py",
                *(f"benchwarden/analysis/{n}" for n in sources),
                *(
                    f"benchwarden/{q.relative_to(ROOT / 'src/benchwarden').as_posix()}"
                    for q in (ROOT / "src/benchwarden/engine").rglob("*.py")
                    if "__pycache__" not in q.parts
                ),
                f"{info}/METADATA",
                f"{info}/WHEEL",
                f"{info}/RECORD",
                f"{info}/licenses/LICENSE",
                f"{info}/licenses/NOTICE",
            ]
        )
        assert names[-1] == f"{info}/RECORD"
        assert zf.read(f"{info}/licenses/LICENSE") == (ROOT / "LICENSE").read_bytes()
        assert zf.read(f"{info}/licenses/NOTICE") == (ROOT / "NOTICE").read_bytes()
        metadata = zf.read(f"{info}/METADATA").decode()
        assert "License-Expression: Apache-2.0" in metadata and "Requires-Dist" not in metadata
        assert f"Version: {version}" in metadata
        assert "Tag: py3-none-any" in zf.read(f"{info}/WHEEL").decode()
        init = zf.read("benchwarden/__init__.py").decode()
        assert f'__version__ = "{version}"' in init and "import" not in init
        for line in zf.read(f"{info}/RECORD").decode().splitlines():
            path, digest, size = line.split(",")
            if path.endswith("RECORD"):
                continue
            data = zf.read(path)
            expected = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=")
            assert digest == "sha256=" + expected.decode() and int(size) == len(data)


def test_the_build_is_reproducible(tmp_path: Path) -> None:
    build = _load().build
    first = build(tmp_path / "a").read_bytes()
    assert build(tmp_path / "b").read_bytes() == first


PROBE = """
import json, sys
sys.path.insert(0, sys.argv[1])
before = set(sys.modules)
import benchwarden.analysis as A
from pathlib import Path
corpus = Path(sys.argv[2])
results = []
for case in json.loads((corpus / "cases.json").read_text()):
    trace = (corpus / case["trace"]).read_bytes()
    dbc = A.load_dbc((corpus / case["dbc"]).read_bytes()) if case["dbc"] else None
    s, t = A.analyze_trace(A.read_trace(trace, case["format"]), dbc, bitrate=case["bitrate"])
    for kind, got in (("summary", s.to_dict()), ("triage", t.to_dict())):
        text = json.dumps(got, sort_keys=True, indent=2, ensure_ascii=False) + "\\n"
        expected = (corpus / f"{case['name']}.{kind}.json").read_text(encoding="utf-8")
        results.append(text == expected)
sample = corpus / "sample"
for case in json.loads((sample / "cases.json").read_text()):
    kwargs = dict(A.sample_inputs(case.get("sample", "brownout")).as_kwargs())
    kwargs["trace"] = kwargs[case["trace"]]
    for name in case["drop"]:
        del kwargs[name]
    kwargs.update(case["set"])
    got = A.analyze_failure(**kwargs).to_dict()
    text = json.dumps(got, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False) + "\\n"
    results.append(text == (sample / f"{case['name']}.json").read_text(encoding="utf-8"))
_, session = A.AskSession.analyze(**A.sample_inputs().as_kwargs())
calls = json.loads((sample / "ask_calls.json").read_text())
got = [{"name": n, "args": a, **session.call(n, a).to_dict()} for n, a in calls]
text = json.dumps(got, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False) + "\\n"
results.append(text == (sample / "ask_results.json").read_text(encoding="utf-8"))
specs = corpus.parents[2] / "schemas" / "analysis" / "ask_tools.json"
results.append(json.loads(specs.read_text(encoding="utf-8")) == list(A.TOOL_SPECS))
print(json.dumps({"file": A.__file__, "version": A.__version__, "ok": results,
                  "foreign": sorted(m for m in set(sys.modules) - before
                                    if m.split(".")[0] not in sys.stdlib_module_names
                                    and m.split(".")[0] != "benchwarden")}))
"""


def test_the_wheel_runs_the_corpus_with_only_the_standard_library(tmp_path: Path) -> None:
    wheel = _load().build(tmp_path)
    # -S: no site-packages, so neither the repo's benchwarden nor python-can can be found.
    out = subprocess.run(  # noqa: S603 - fixed argv: this interpreter and a constant probe
        [
            sys.executable,
            "-S",
            "-I",
            "-c",
            PROBE,
            str(wheel),
            str(ROOT / "tests/fixtures/analysis"),
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
    )
    result = json.loads(out.stdout)
    assert result["file"].startswith(str(wheel))
    assert result["version"] == benchwarden.__version__
    # the trace corpus, the failure-report goldens, the Ask-your-trace calls and tool specs
    assert len(result["ok"]) == 8 + 8 + 2
    assert all(result["ok"]) and result["foreign"] == []


def test_the_wheel_can_import_the_engine_report(tmp_path: Path) -> None:
    wheel = _load().build(tmp_path)
    out = subprocess.run(  # noqa: S603 - fixed argv: this interpreter and a constant probe
        [
            sys.executable,
            "-S",
            "-I",
            "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); import benchwarden.engine.report",
            str(wheel),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert out.returncode == 0, out.stderr

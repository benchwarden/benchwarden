"""RT-DIFF-1 to RT-DIFF-8: the release diff on injected-fault pairs (T-DIFF-align, -dropout,
-cycle, -errors, -range, -same, -first, -undetermined, -top, -evidence, -schema, -repeat,
-report). Traces are written with the engine's own (deterministic) writers, so each pair's
`diff.json` is a byte-exact golden file. BW_UPDATE_GOLDEN=1 rewrites them after a review."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest

from benchwarden.disclaimer import DISCLAIMER
from benchwarden.engine import Frame, to_asc_bytes, write_blf
from benchwarden.engine.diff import DiffInputError, diff_files, parse_anchor, write_diff
from benchwarden.engine.report import render_html

from .conftest import gen

GOLDEN = Path(__file__).parents[2] / "fixtures" / "engine" / "diff"
SCHEMA = Path(__file__).parents[3] / "schemas" / "engine" / "diff.schema.json"
S = 1_000_000_000
F = gen.Faults
PAIRS: dict[str, F] = {
    "dropout": F(dropout=(0x100, 1.0, 1.3)),
    "node_silent": F(dropouts=((0x100, 1.0, 1.4), (0x300, 1.0, 1.4))),
    "cycle": F(cycle_ms=(0x200, 200, 0.6)),
    "errors": F(bursts=(("1", 1.5, 20, 1.0),)),
    "range": F(speed_override=(1.2, 1.25, 400.0)),
    "same": F(),
    "ambiguous": F(dropout=(0x100, 1.0, 1.3), bursts=(("2", 1.02, 3, 1.0),)),
}


def _write(frames: list[Frame], path: Path) -> Path:
    if path.suffix == ".blf":
        with path.open("wb") as fh:
            write_blf(frames, fh)
    else:
        path.write_bytes(to_asc_bytes(frames))
    return path


@pytest.fixture(scope="module")
def pairs(tmp_path_factory: pytest.TempPathFactory) -> dict[str, tuple[Path, Path]]:
    d = tmp_path_factory.mktemp("pairs")
    passing = _write(gen.scenario(), d / "pass.blf")
    out = {}
    for name, faults in PAIRS.items():
        fail = _write(gen.scenario(faults, seed=2), d / f"{name}.asc")
        out[name] = (passing, fail)
    return out


def _run(
    pairs: dict[str, tuple[Path, Path]],
    name: str,
    out: Path,
    anchor: str | None = None,
    lang: str = "en",
) -> dict:  # type: ignore[type-arg]
    a, b = pairs[name]
    result = diff_files(a, b, [gen.BUS_DBC, gen.J1939_DBC], anchor=anchor, lang=lang)
    out.mkdir(parents=True, exist_ok=True)
    write_diff(result, out, a, b)
    (out / "report.html").write_text(render_html(result, lang), encoding="utf-8")
    return json.loads((out / "diff.json").read_text())


@pytest.mark.parametrize("name", sorted(PAIRS))
def test_golden_diff_json(name: str, pairs: dict[str, tuple[Path, Path]], tmp_path: Path) -> None:
    _run(pairs, name, tmp_path)
    text = (tmp_path / "diff.json").read_text()
    path = GOLDEN / f"{name}.json"
    if os.environ.get("BW_UPDATE_GOLDEN") == "1":
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    assert text == path.read_text(encoding="utf-8")


def _rules(d: dict) -> set[str]:  # type: ignore[type-arg]
    return {x["rule"] for x in d["differences"]}


def test_dropout(pairs: dict[str, tuple[Path, Path]], tmp_path: Path) -> None:
    """T-DIFF-dropout, T-DIFF-first: the dropout is the first divergence and the likely cause."""
    d = _run(pairs, "dropout", tmp_path)
    assert d["summary"]["verdict"] == "differences_found"
    div = d["first_divergence"]
    first = next(x for x in d["differences"] if x["id"] == div["difference"])
    assert first["rule"] == "diff.message_dropout" and first["subject"]["id"] == 0x100
    assert 0.995 * S <= div["t_ns"] <= 1.005 * S  # the frame due at 1.0 s
    cause = div["likely_cause"]
    assert cause["status"] == "likely" and cause["statement"].startswith(
        "Likely cause: EngineData (0x100) stopped"
    )
    assert "only this message stopped" in cause["statement"]
    assert 3 <= len(div["story"]) <= 6 and div["story"][-1]["kind"] == "divergence"
    assert {s["run"] for s in div["story"][:-1]} <= {"pass", "fail", "both"}
    assert any(s["run"] == "both" for s in div["story"])  # shared events are merged
    assert (
        first["t_start_ns"] == round(div["t_ns"])
        and first["evidence"]["last_frame_ns"] < div["t_ns"]
    )


def test_node_silent(pairs: dict[str, tuple[Path, Path]], tmp_path: Path) -> None:
    d = _run(pairs, "node_silent", tmp_path)
    cause = d["first_divergence"]["likely_cause"]
    assert (
        cause["status"] == "likely"
        and "the whole node EngineECU likely went silent" in cause["statement"]
    )
    assert cause["follows"]


def test_cycle(pairs: dict[str, tuple[Path, Path]], tmp_path: Path) -> None:
    """T-DIFF-cycle."""
    d = _run(pairs, "cycle", tmp_path)
    change = next(x for x in d["differences"] if x["rule"] == "diff.cycle_time_changed")
    assert change["subject"]["id"] == 0x200
    assert change["evidence"]["period_pass_ns"] == 100_000_000


def test_errors(pairs: dict[str, tuple[Path, Path]], tmp_path: Path) -> None:
    """T-DIFF-errors."""
    d = _run(pairs, "errors", tmp_path)
    new = next(x for x in d["differences"] if x["rule"] == "diff.error_frames_new")
    assert new["evidence"] == {"error_frames_pass": 0, "error_frames_fail": 20}
    assert new["t_start_ns"] == 1.5 * S
    assert d["first_divergence"]["difference"] == new["id"]


def test_range(pairs: dict[str, tuple[Path, Path]], tmp_path: Path) -> None:
    """T-DIFF-range."""
    d = _run(pairs, "range", tmp_path)
    assert {"diff.signal_out_of_range_new", "diff.signal_deviation"} <= _rules(d)
    first = next(x for x in d["differences"] if x["id"] == d["first_divergence"]["difference"])
    assert first["rule"] == "diff.signal_out_of_range_new" and first["subject"]["signal"] == "Speed"
    assert d["first_divergence"]["likely_cause"]["status"] == "likely"


def test_same(pairs: dict[str, tuple[Path, Path]], tmp_path: Path) -> None:
    """T-DIFF-same: two clean runs (different jitter) have no relevant difference."""
    d = _run(pairs, "same", tmp_path)
    assert d["summary"] == {
        "verdict": "no_relevant_difference",
        "relevant": 0,
        "counts": {"error": 0, "warning": 0, "info": 0},
    }
    assert d["first_divergence"] is None and d["likely_cause"]["reason"] == "no_divergence"
    assert d["evidence"] == [] and (tmp_path / "evidence" / "manifest.json").is_file()


def test_ambiguous(pairs: dict[str, tuple[Path, Path]], tmp_path: Path) -> None:
    """T-DIFF-undetermined: two kinds of change within 50 ms on different messages."""
    d = _run(pairs, "ambiguous", tmp_path)
    cause = d["first_divergence"]["likely_cause"]
    assert cause["status"] == "undetermined" and cause["reason"] == "ambiguous"
    assert "within 50 ms" in cause["statement"]


def test_alignment(tmp_path: Path) -> None:
    """T-DIFF-align: a failing trace that starts with an unrelated frame 2 s early is in doubt
    on the first frame and fine on an anchor; anchors that don't exist are input errors."""
    frames = gen.scenario()
    shifted = [Frame(0, "1", 0x7AA, dlc=1, data=b"\x00")] + [
        f._replace(timestamp_ns=f.timestamp_ns + 2 * S) for f in frames
    ]
    a = _write(frames, tmp_path / "a.blf")
    b = _write(shifted, tmp_path / "b.asc")
    dbcs = [gen.BUS_DBC]
    plain = diff_files(a, b, dbcs)
    assert plain.alignment.offset_ns == 0 and plain.cause.reason == "alignment"
    anchored = diff_files(a, b, dbcs, anchor="id:0x100")
    assert anchored.alignment.mode == "anchor" and anchored.alignment.offset_ns == 2 * S
    assert anchored.cause.reason != "alignment"
    edge = diff_files(a, b, dbcs, anchor="signal:EngineData.EngineState=Run")
    assert edge.alignment.offset_ns == 2 * S
    numeric = diff_files(a, b, dbcs, anchor="signal:EngineData.Speed>=60")
    assert numeric.alignment.pass_t0_ns > 0
    with pytest.raises(DiffInputError, match="not found in the passing trace"):
        diff_files(a, b, dbcs, anchor="id:0x7AA")
    with pytest.raises(DiffInputError, match="not in the DBCs"):
        diff_files(a, b, dbcs, anchor="signal:EngineData.Nope=1")
    with pytest.raises(DiffInputError, match="neither a number nor a label"):
        diff_files(a, b, dbcs, anchor="signal:EngineData.EngineState=Flying")
    with pytest.raises(DiffInputError, match="can't be read"):
        parse_anchor("frame 12")
    assert parse_anchor("id:18FF0017x").extended and parse_anchor("signal:A.B != 3").op == "!="


def test_empty_trace(tmp_path: Path) -> None:
    a = _write(gen.scenario(), tmp_path / "a.blf")
    b = _write([], tmp_path / "b.blf")
    with pytest.raises(DiffInputError, match="has no frames"):
        diff_files(a, b, [gen.BUS_DBC])


def test_top_and_evidence(pairs: dict[str, tuple[Path, Path]], tmp_path: Path) -> None:
    """T-DIFF-top, T-DIFF-evidence."""
    d = _run(pairs, "range", tmp_path)
    rank = {"error": 0, "warning": 1, "info": 2}
    by_id = {x["id"]: x for x in d["differences"]}
    tops = [by_id[i] for i in d["top"]]
    assert len(tops) <= 10
    assert [rank[x["severity"]] for x in tops] == sorted(rank[x["severity"]] for x in tops)
    manifest = json.loads((tmp_path / "evidence" / "manifest.json").read_text())
    assert manifest["inputs"]["pass"]["sha256"] == d["inputs"]["pass"]["sha256"]
    for entry in d["evidence"]:
        lo, hi = entry["window_ns"]
        asc = (tmp_path / entry["dir"] / "fail.asc").read_text()
        stamps = [float(m.group(1)) for m in re.finditer(r"^(\d+\.\d+) (?:\d+|CANFD) ", asc, re.M)]
        assert len(stamps) == entry["fail_frames"]
        t0 = d["alignment"]["fail_t0_ns"]
        assert all(lo <= round(s * 1e9) - t0 <= hi for s in stamps)
    assert manifest["slices"] and all(len(s["fail_sha256"]) == 64 for s in manifest["slices"])


def test_schema(pairs: dict[str, tuple[Path, Path]], tmp_path: Path) -> None:
    """T-DIFF-schema."""
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads(SCHEMA.read_text())
    for name in ("dropout", "same", "ambiguous"):
        jsonschema.validate(_run(pairs, name, tmp_path / name), schema)


def test_repeat_is_byte_identical(pairs: dict[str, tuple[Path, Path]], tmp_path: Path) -> None:
    """T-DIFF-repeat, T-ENG-repeat."""
    _run(pairs, "dropout", tmp_path / "1")
    _run(pairs, "dropout", tmp_path / "2")
    for rel in ("diff.json", "report.html", "evidence/manifest.json"):
        assert (tmp_path / "1" / rel).read_bytes() == (tmp_path / "2" / rel).read_bytes(), rel


@pytest.mark.parametrize("lang", ["en", "de"])
def test_report_structure(lang: str, pairs: dict[str, tuple[Path, Path]], tmp_path: Path) -> None:
    """T-DIFF-report: sections, footer, the word "likely", no script, no external URL."""
    _run(pairs, "node_silent", tmp_path, lang=lang)
    page = (tmp_path / "report.html").read_text()
    assert page.startswith("<!doctype html>") and f'<html lang="{lang}">' in page
    for section in ("s-summary", "s-first", "s-findings", "s-signals", "s-inputs"):
        assert f'id="{section}"' in page
    assert "<script" not in page.lower() and "src=" not in page
    assert not re.search(r"(?:https?:)?//[a-z0-9]", page.replace("http://www.w3.org/2000/svg", ""))
    assert "@import" not in page and "url(" not in page
    assert "<svg viewBox" in page and 'class="rd-fail"' in page
    if lang == "en":
        assert "Generated with BenchWarden" in page and DISCLAIMER in page
        assert "Likely cause" in page and "went silent" in page
    else:
        assert (
            "Erstellt mit BenchWarden" in page
            and "keine Sicherheitsfunktion und nicht zertifiziert" in page
        )
        assert (
            "Wahrscheinliche Ursache" in page
            and "verstummt" in page
            and "bleibt im fehlgeschlagenen Lauf" in page
        )


@pytest.mark.parametrize("name", ["same", "ambiguous", "cycle", "errors", "range"])
def test_reports_render_in_both_languages(
    name: str, pairs: dict[str, tuple[Path, Path]], tmp_path: Path
) -> None:
    for lang in ("en", "de"):
        _run(pairs, name, tmp_path / lang, lang=lang)
        page = (tmp_path / lang / "report.html").read_text()
        assert "</html>" in page


def test_untrusted_text_is_escaped(tmp_path: Path) -> None:
    dbc = gen.BUS_DBC.read_text().replace('"km/h"', '"<b>km/h</b>"')
    path = tmp_path / "x.dbc"
    path.write_text(dbc)
    a = _write(gen.scenario(), tmp_path / "a.blf")
    b = _write(gen.scenario(F(speed_override=(1.2, 1.25, 400.0)), seed=2), tmp_path / "b.asc")
    page = render_html(diff_files(a, b, [path]))
    assert "<b>km/h</b>" not in page and "&lt;b&gt;km/h&lt;/b&gt;" in page

"""Regressions for the M6 safety review (each test names its finding): hostile traces stay
bounded, nothing is clamped or substituted silently, and no failure escapes as a traceback."""

from __future__ import annotations

import io
import json
import os
import time
import tracemalloc
from pathlib import Path

import pytest
from typer.testing import CliRunner

from benchwarden.analysis.errors import TraceFormatError
from benchwarden.cli.main import app
from benchwarden.engine import (
    DbcSet,
    Frame,
    TimelineOptions,
    build_timeline,
    load_dbc_bytes,
    load_dbc_file,
    read_frames,
    to_asc_bytes,
    write_blf,
)
from benchwarden.engine.diff import diff_timelines
from benchwarden.engine.diff.align import Alignment
from benchwarden.engine.diff.divergence import MAX_LISTED, likely_cause, story
from benchwarden.engine.model import Event, Finding, Subject

from .conftest import gen

MS = 1_000_000
S = 1_000_000_000
runner = CliRunner()


def _dbcs() -> DbcSet:
    return DbcSet([load_dbc_file(gen.BUS_DBC)])


def test_1_error_frame_floods_keep_events_bounded() -> None:
    frames = [Frame(i * 1000, "1", 0, is_error_frame=True) for i in range(200_000)]
    tracemalloc.start()
    try:
        tl = build_timeline(frames, _dbcs(), options=TimelineOptions(max_events=1000))
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert len(tl.events) == 1000 and tl.events_omitted == 199_000
    assert tl.events[0].timestamp_ns == 0 and tl.events[-1].timestamp_ns == 999_000
    assert peak < 20 * 1024 * 1024


def test_1_too_many_ids_is_an_input_error() -> None:
    frames = [Frame(i, "1", i, dlc=1, data=b"\x00") for i in range(100)]
    with pytest.raises(TraceFormatError, match="more than 50 distinct"):
        build_timeline(frames, _dbcs(), options=TimelineOptions(max_ids=50))


def test_2_story_is_not_quadratic() -> None:
    a = build_timeline([Frame(0, "1", 0x7AA, dlc=1, data=b"\x00")], _dbcs())
    b = build_timeline([Frame(0, "1", 0x7AA, dlc=1, data=b"\x00")], _dbcs())
    n = 20_000
    a.events = tuple(Event("gap", i * 100_000, "1", f"P{i}") for i in range(n))
    b.events = tuple(Event("gap", i * 100_000, "1", f"F{i}") for i in range(n))
    div = Finding("diff.message_dropout", "error", "m", Subject("1", 0x1), 5 * S)
    start = time.perf_counter()
    items = story(a, b, Alignment("first_frame", None, 0, 0), div)
    assert time.perf_counter() - start < 2.0
    assert len(items) == 6


def test_3_state_lists_are_bounded() -> None:
    text = gen.BUS_DBC.read_text().replace(
        "VAL_ 256 EngineState", 'VAL_ 256 Speed 0 "Stopped" ;\nVAL_ 256 EngineState'
    )
    dbcs = DbcSet([load_dbc_bytes("v.dbc", text.encode())])
    a = build_timeline(gen.scenario(), dbcs)
    b = build_timeline(gen.scenario(gen.Faults(speed_override=(0.0, 2.0, 150.0)), seed=2), dbcs)
    r = diff_timelines(a, b)
    states = next(f for f in r.differences if f.rule == "diff.signal_states_changed")
    assert len(states.evidence["states_only_pass"]) == 20 and states.evidence["states_omitted"] > 0
    assert "more" in states.message and len(states.message) < 2000


def _csv(tmp_path: Path, rows: list[str]) -> Path:
    path = tmp_path / "in.csv"
    path.write_text("timestamp,id,data_hex,channel\n" + "\n".join(rows) + "\n")
    return path


@pytest.mark.parametrize(
    ("row", "match"),
    [
        ("0.1,0x100,01,99999999", "can't be written to ASC or BLF"),
        ("0.1,0x100,01,CAN2", "can't be written to ASC or BLF"),
        ("-0.5,0x100,01,1", "times start at 0"),
    ],
)
def test_4_7_unwritable_frames_are_refused_not_changed(
    row: str, match: str, tmp_path: Path
) -> None:
    src = _csv(tmp_path, [row])
    for target in ("out.blf", "out.asc"):
        r = runner.invoke(app, ["convert", str(src), str(tmp_path / target)])
        assert r.exit_code == 2 and match in r.output, r.output
        assert not (tmp_path / target).exists()
    assert [p.name for p in tmp_path.iterdir()] == ["in.csv"]  # no temporary file left
    assert runner.invoke(app, ["convert", str(src), str(tmp_path / "ok.csv")]).exit_code == 0


def test_7_channel_zero_round_trips() -> None:
    f = Frame(0, "0", 0x10, dlc=1, data=b"\x01", direction="rx")
    buf = io.BytesIO()
    write_blf([f], buf)
    assert list(read_frames(io.BytesIO(buf.getvalue()), "blf")) == [f]
    assert list(read_frames(io.BytesIO(to_asc_bytes([f])), "asc")) == [f]


def test_4_an_internal_error_in_convert_is_exit_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import benchwarden.engine as engine

    def boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(engine, "write_blf", boom)
    src = _csv(tmp_path, ["0.1,0x100,01,1"])
    r = runner.invoke(app, ["convert", str(src), str(tmp_path / "x.blf")])
    assert r.exit_code == 2 and "Internal error (RuntimeError: boom)" in r.output


def test_5_remote_only_ids_do_not_crash_the_diff() -> None:
    a = [Frame(i * 10 * MS, "1", 0x100, dlc=8, data=bytes(8)) for i in range(50)]
    a += [Frame(i * 10 * MS, "1", 0x7AC, dlc=1, data=b"\x00") for i in range(50)]
    b = [Frame(i * 10 * MS, "1", 0x100, dlc=8, is_remote=True) for i in range(50)]
    b += [Frame(i * 10 * MS, "1", 0x7AC, dlc=1, data=b"\x00") for i in range(50)]
    r = diff_timelines(build_timeline(sorted(a), _dbcs()), build_timeline(sorted(b), _dbcs()))
    assert "diff.id_only_in_pass" in {f.rule for f in r.differences}
    from benchwarden.engine.diff import DiffInputError, parse_anchor

    with pytest.raises(DiffInputError, match="not found"):
        diff_timelines(
            build_timeline(sorted(a), _dbcs()),
            build_timeline(sorted(b), _dbcs()),
            anchor=parse_anchor("id:0x100"),
        )


@pytest.mark.posix_only
def test_6_a_planted_part_symlink_is_not_followed(tmp_path: Path) -> None:
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me")
    (tmp_path / "out.asc.part").symlink_to(victim)
    src = _csv(tmp_path, ["0.1,0x100,01,1"])
    r = runner.invoke(app, ["convert", str(src), str(tmp_path / "out.asc")])
    assert r.exit_code == 0 and victim.read_text() == "keep me"
    assert not (tmp_path / "out.asc").is_symlink() and "100" in (tmp_path / "out.asc").read_text()


def test_9_a_hostile_scale_is_not_an_internal_error(tmp_path: Path) -> None:
    text = gen.BUS_DBC.read_text().replace(
        "SG_ Speed : 0|16@1+ (0.01,0) [0|300]", "SG_ Speed : 0|16@1+ (1e305,0) [0|300]"
    )
    dbc = tmp_path / "h.dbc"
    dbc.write_text(text)
    a, b = tmp_path / "a.asc", tmp_path / "b.asc"
    a.write_bytes(to_asc_bytes(gen.scenario()))
    b.write_bytes(to_asc_bytes(gen.scenario(seed=2)))
    r = runner.invoke(
        app, ["diff", str(a), str(b), "--dbc", str(dbc), "--out", str(tmp_path / "o")]
    )
    assert r.exit_code in (0, 1) and "Internal error" not in r.output


def test_10_csv_lines_are_bounded() -> None:
    data = b"timestamp,id,data_hex\n0.1,0x1," + b"0" * 200_000 + b"\n"
    with pytest.raises(TraceFormatError, match="longer than"):
        list(read_frames(io.BytesIO(data), "csv"))


def test_11_evidence_slices_are_streamed_and_cut(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import benchwarden.engine.diff.evidence as ev

    monkeypatch.setattr(ev, "MAX_SLICE_FRAMES", 5)
    a, b = tmp_path / "a.blf", tmp_path / "b.asc"
    with a.open("wb") as fh:
        write_blf(gen.scenario(), fh)
    b.write_bytes(to_asc_bytes(gen.scenario(gen.Faults(dropout=(0x100, 1.0, 1.3)), seed=2)))
    out = tmp_path / "o"
    r = runner.invoke(app, ["diff", str(a), str(b), "--dbc", str(gen.BUS_DBC), "--out", str(out)])
    assert r.exit_code == 1
    entry = json.loads((out / "diff.json").read_text())["evidence"][0]
    assert entry["pass_frames"] == 5 and entry["fail_frames"] == 5
    assert "// cut at 5 frames" in (out / entry["dir"] / "fail.asc").read_text()
    manifest = json.loads((out / "evidence" / "manifest.json").read_text())
    import hashlib

    slice_ = manifest["slices"][0]
    assert (
        slice_["fail_sha256"]
        == hashlib.sha256((out / entry["dir"] / "fail.asc").read_bytes()).hexdigest()
    )


def test_12_mf4_frames_are_checked(tmp_path: Path) -> None:
    from benchwarden.engine import open_frames

    path = gen.write_trace(
        [Frame(0, "1", 0x900, dlc=1, data=b"\x01", direction="rx")], tmp_path / "bad.mf4"
    )
    with pytest.raises(TraceFormatError, match="out of range"), open_frames(path) as frames:
        list(frames)


def test_13_cause_lists_are_bounded() -> None:
    tl = build_timeline([Frame(0, "1", 0x100, dlc=8, data=bytes(8))], _dbcs())
    div = Finding("diff.message_dropout", "error", "m", Subject("1", 0x100), S)
    others = [
        Finding(
            "diff.signal_deviation",
            "warning",
            f"m{i}",
            Subject("1", 0x100, False, "EngineData", f"S{i}"),
            S + i * MS,
        )
        for i in range(30)
    ]
    cause = likely_cause(tl, tl, Alignment("anchor", "id:0x100", 0, 0), [div, *others], div)
    assert cause.status == "likely" and len(cause.follows) == MAX_LISTED
    assert cause.data["follows_omitted"] == 30 - MAX_LISTED
    rivals = [
        Finding("diff.error_frames_new", "error", f"e{i}", Subject(str(i)), S + i)
        for i in range(30)
    ]
    ambiguous = likely_cause(tl, tl, Alignment("anchor", "id:0x100", 0, 0), [div, *rivals], div)
    assert ambiguous.reason == "ambiguous" and len(ambiguous.evidence) == MAX_LISTED + 1
    assert os.sep  # keep os imported for posix markers


def test_12_errors_while_reading_mf4_are_trace_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from can.io.mf4 import MF4Reader

    from benchwarden.engine import open_frames

    path = gen.write_trace(gen.scenario(duration_s=0.1), tmp_path / "ok.mf4")

    def broken(self: object) -> object:
        raise ValueError("cannot convert float NaN to integer")

    monkeypatch.setattr(MF4Reader, "__iter__", broken)
    with (
        pytest.raises(TraceFormatError, match="can't be read \\(ValueError\\)"),
        open_frames(path) as frames,
    ):
        list(frames)

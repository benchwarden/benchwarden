"""Edge cases of the diff, the evidence, the plots and the report (branch coverage of
RT-DIFF-1 to RT-DIFF-8 through the public functions and small hand-built timelines)."""

from __future__ import annotations

from pathlib import Path

from benchwarden.engine import DbcSet, Frame, build_timeline, load_dbc_file, to_asc_bytes
from benchwarden.engine.checks import CheckConfig, check_signal_range
from benchwarden.engine.diff import diff_timelines, parse_anchor
from benchwarden.engine.diff.align import Alignment
from benchwarden.engine.diff.evidence import _collect, plan_slices
from benchwarden.engine.diff.plots import Plot, plots
from benchwarden.engine.model import Finding, Subject
from benchwarden.engine.report import _svg, render_html

from .conftest import gen

MS = 1_000_000
S = 1_000_000_000
F = gen.Faults


def _dbcs() -> DbcSet:
    return DbcSet([load_dbc_file(gen.BUS_DBC)])


def _engine(
    t: int, speed: int = 5000, counter: int = 0, channel: str = "1", length: int = 8
) -> Frame:
    data = speed.to_bytes(2, "little") + bytes([130, 2, counter, 0, 0, 0])
    return Frame(t, channel, 0x100, dlc=length, data=data[:length])


def test_two_stuck_runs_and_undecodable_signals() -> None:
    frames = [
        _engine(i * 10 * MS, counter=(0 if i < 6 else 1 if i < 12 else i % 16)) for i in range(20)
    ]
    frames.append(Frame(300 * MS, "1", 0x200, dlc=1, data=b"\x01"))  # too short for BodyStatus
    found = [
        f
        for f in check_signal_range(build_timeline(frames, _dbcs()), CheckConfig())
        if f.rule == "signal.stuck"
    ]
    assert [f.evidence.get("runs_total") for f in found] == [2, None]


def test_small_and_silent_keys_are_skipped() -> None:
    a = [_engine(i * 10 * MS) for i in range(100)] + [
        Frame(5 * MS, "1", 0x7A0, dlc=1, data=b"\x00")
    ] * 2
    a += [Frame(i * 50 * MS, "1", 0x7A1, dlc=1, data=b"\x00") for i in (0, 1)]  # 2 frames in both
    b = [_engine(i * 10 * MS) for i in range(100)] + [
        Frame(i * 50 * MS, "1", 0x7A1, dlc=1, data=b"\x00") for i in (0, 1)
    ]
    b += [_engine(1500 * MS, length=4)]  # a short frame: not decodable
    r = diff_timelines(build_timeline(sorted(a), _dbcs()), build_timeline(sorted(b), _dbcs()))
    rules = sorted(f.rule for f in r.differences)
    assert rules == ["diff.dlc_changed", "diff.finding_new"]  # and the late frame is a timeout
    assert not [f for f in r.differences if f.subject.id in (0x7A0, 0x7A1)]


def test_a_gap_in_both_runs_is_not_a_dropout_and_gradual_cycle_changes() -> None:
    a = [_engine(t * MS) for t in [*range(0, 500, 10), *range(900, 1500, 10)]]
    b = [_engine(t * MS + 2 * MS) for t in [*range(0, 500, 10), *range(900, 1500, 10)]]
    r = diff_timelines(build_timeline(a, _dbcs()), build_timeline(b, _dbcs()))
    assert "diff.message_dropout" not in {f.rule for f in r.differences}
    # periods alternate 10 / 25 ms in the failing run: the median changes, no 3 consecutive gaps do
    c = []
    t = 0
    for i in range(80):
        c.append(_engine(t * MS))
        t += 25 if i % 3 == 0 else 13
    r2 = diff_timelines(build_timeline(a[:50], _dbcs()), build_timeline(c, _dbcs()))
    change = next(f for f in r2.differences if f.rule == "diff.cycle_time_changed")
    assert change.t_start_ns == 0


def test_signal_anchor_over_two_channels() -> None:
    frames = [_engine(i * 10 * MS, speed=100 * i, channel="1") for i in range(50)]
    frames += [_engine(i * 10 * MS + MS, speed=200 * i, channel="2") for i in range(50)]
    frames += [Frame(0, "3", 0x100, dlc=2, data=b"\x00\x00")]  # a channel with nothing decodable
    tl = build_timeline(sorted(frames), _dbcs())
    r = diff_timelines(tl, tl, anchor=parse_anchor("signal:EngineData.Speed>=10"))
    assert r.alignment.pass_t0_ns == 5 * 10 * MS + MS  # channel 2 reaches 10 km/h first


def test_evidence_windows() -> None:
    timed = Finding("diff.message_dropout", "error", "m", Subject("1", 0x100), 15 * S)
    untimed = Finding("diff.id_only_in_pass", "error", "m", Subject("1", 0x1), None)
    slices = plan_slices([untimed, timed])
    assert [s.dir for s in slices] == ["evidence/01-message_dropout"] and slices[0].window_ns == (
        5 * S,
        25 * S,
    )


def test_collect_keeps_only_the_window(tmp_path: Path) -> None:
    path = tmp_path / "t.asc"
    path.write_bytes(to_asc_bytes([_engine(t * S) for t in range(30)]))
    (inside,) = _collect(path, [(10 * S, 12 * S)], 0)
    assert [f.timestamp_ns for f in inside] == [10 * S, 11 * S, 12 * S]


def test_plots_outside_the_window_and_unknown_messages() -> None:
    a = build_timeline([_engine(i * S, speed=100 * i) for i in range(40)], _dbcs())
    al = Alignment("first_frame", None, 0, 0)
    far = Finding(
        "diff.message_dropout", "error", "m", Subject("1", 0x100, False, "EngineData"), 100 * S
    )
    assert plots(a, a, al, far, [far]) == []  # no frame within ±10 s
    unknown = Finding("diff.message_dropout", "error", "m", Subject("1", 0x7AA), 5 * S)
    assert plots(a, a, al, unknown, [unknown]) == []
    near = Finding(
        "diff.message_dropout", "error", "m", Subject("1", 0x100, False, "EngineData"), 25 * S
    )
    got = plots(a, a, al, near, [near])
    assert got and all(15 * S <= t <= 35 * S for t, _ in got[0].pass_points)
    short = build_timeline([_engine(0, length=4)], _dbcs())
    assert plots(short, short, al, near, [near]) == []


def test_svg_with_one_run_only() -> None:
    p = Plot("M.S", "V", 0, (-S, S), [], [(0.0, 1.0), (1e8, 2.0)])
    assert 'class="rd-pass"' not in _svg(p, "en") and 'class="rd-fail"' in _svg(p, "en")
    q = Plot("M.S", "", 0, (-S, S), [(0.0, 1.0), (1e8, 1.0)], [])  # flat: the axis still spans
    assert 'class="rd-fail"' not in _svg(q, "de") and "0,000 s" not in _svg(q, "de")


def test_alignment_doubt_is_worded_in_both_languages() -> None:
    frames = gen.scenario()
    late = [Frame(0, "1", 0x7AA, dlc=1, data=b"\x00")] + [
        f._replace(timestamp_ns=f.timestamp_ns + 2 * S) for f in frames
    ]
    r = diff_timelines(build_timeline(frames, _dbcs()), build_timeline(late, _dbcs()))
    assert r.cause.reason == "alignment"
    assert "--anchor" in render_html(r, "en") and "--anchor" in render_html(r, "de")

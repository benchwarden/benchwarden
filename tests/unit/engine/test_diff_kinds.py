"""RT-DIFF-2 per difference kind, on timelines built in memory (pure, fast), and every kind
rendered in both report languages."""

from __future__ import annotations

from benchwarden.engine import DbcSet, Frame, build_timeline, load_dbc_file
from benchwarden.engine.diff import DiffResult, diff_timelines, parse_anchor
from benchwarden.engine.report import describe, render_html

from .conftest import gen

S = 1_000_000_000
F = gen.Faults


def _dbcs() -> DbcSet:
    return DbcSet([load_dbc_file(gen.BUS_DBC), load_dbc_file(gen.J1939_DBC)])


def _diff(a: list[Frame], b: list[Frame], anchor: str | None = None) -> DiffResult:
    dbcs = _dbcs()
    return diff_timelines(
        build_timeline(a, dbcs, file="a.blf", fmt="blf", sha256="a" * 64),
        build_timeline(b, dbcs, file="b.asc", fmt="asc", sha256="b" * 64),
        anchor=parse_anchor(anchor) if anchor else None,
    )


def _rules(r: DiffResult) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for f in r.differences:
        out.setdefault(f.rule, []).append(f.subject.text())
    return out


def _both_languages(r: DiffResult) -> None:
    for f in r.differences:
        assert describe(f, "de") and describe(f, "en") == f.message
    en, de = render_html(r, "en"), render_html(r, "de")
    assert "</html>" in en and "</html>" in de
    assert render_html(r, "xx") == en  # an unknown language falls back to English


def test_ids_only_in_one_run() -> None:
    r = _diff(gen.scenario(), gen.scenario(F(silent=(0x300,), extra_ids=(0x555,)), seed=2))
    rules = _rules(r)
    assert rules["diff.id_only_in_pass"] == ["1:0x300"]
    assert rules["diff.id_only_in_fail"] == ["1:0x555"]
    assert "diff.finding_new" in rules  # cycle_time.missing of FdData is new in the failing run
    only_pass = next(f for f in r.differences if f.rule == "diff.id_only_in_pass")
    assert only_pass.t_start_ns is None and only_pass.severity == "error"
    _both_languages(r)


def test_dlc_changed() -> None:
    b = [
        f._replace(dlc=3, data=f.data + b"\x00")
        if f.arbitration_id == 0x200 and f.timestamp_ns > S and not f.is_remote
        else f
        for f in gen.scenario(seed=2)
    ]
    r = _diff(gen.scenario(), b)
    dlc = next(f for f in r.differences if f.rule == "diff.dlc_changed")
    assert dlc.evidence == {"dlc_pass": [2], "dlc_fail": [2, 3]} and dlc.t_start_ns is not None
    _both_languages(r)
    r2 = _diff(b, gen.scenario())  # a DLC the failing run lacks: no time
    dlc2 = next(f for f in r2.differences if f.rule == "diff.dlc_changed")
    assert dlc2.t_start_ns is None


def test_states_and_labelled_deviation() -> None:
    r = _diff(gen.scenario(), gen.scenario(F(state_fault_at=1.5), seed=2))
    states = next(f for f in r.differences if f.rule == "diff.signal_states_changed")
    assert (
        states.evidence["states_only_fail"] == ["Fault"]
        and states.evidence["first_new_state_ns"] is not None
    )
    dev = next(
        f
        for f in r.differences
        if f.rule == "diff.signal_deviation" and f.subject.signal == "EngineState"
    )
    assert dev.evidence["label_fail"] == "Fault"
    assert dev.evidence["label_pass"] == "Run"  # noqa: S105  (a signal label, not a secret)
    assert "Fault instead of Run" in dev.message
    _both_languages(r)
    back = _diff(gen.scenario(F(state_fault_at=1.5)), gen.scenario(seed=2))
    states = next(f for f in back.differences if f.rule == "diff.signal_states_changed")
    assert (
        states.evidence["states_only_pass"] == ["Fault"]
        and states.evidence["first_new_state_ns"] is None
    )
    _both_languages(back)


def test_new_and_changed_check_findings() -> None:
    a = gen.scenario(F(dropout=(0x200, 0.5, 0.55)))
    b = gen.scenario(
        F(
            dropouts=(
                (0x200, 0.5, 0.55),
                (0x200, 0.9, 0.95),
                (0x200, 1.3, 1.35),
                (0x200, 1.7, 1.75),
            ),
            counter_frozen_from=1.0,
        ),
        seed=2,
    )
    r = _diff(a, b)
    changed = next(f for f in r.differences if f.rule == "diff.finding_changed")
    assert changed.evidence == {"rule": "cycle_time.late", "count_pass": 1, "count_fail": 4}
    new = next(f for f in r.differences if f.rule == "diff.finding_new")
    assert new.evidence["rule"] == "signal.stuck" and new.severity == "error"
    assert new.message.startswith("New in the failing run: The counter EngineData.AliveCounter")
    _both_languages(r)


def test_cycle_change_hides_its_late_findings_and_skips_flat_signals() -> None:
    r = _diff(gen.scenario(), gen.scenario(F(cycle_ms=(0x200, 200, 0.6)), seed=2))
    assert set(_rules(r)) == {"diff.cycle_time_changed"}
    titles = [p.title for p in r.plots]
    assert titles == ["BodyStatus.DoorState"]  # CabinTemp is the same constant in both: skipped
    assert "<svg viewBox" in render_html(r, "de")


def test_message_dropout_to_the_end() -> None:
    r = _diff(gen.scenario(), gen.scenario(F(dropout=(0x100, 1.5, 9.0)), seed=2))
    drop = next(f for f in r.differences if f.rule == "diff.message_dropout")
    assert drop.evidence["to_end"] is True and "the end of the trace" in drop.message
    _both_languages(r)


def test_error_frames_more_than_twice() -> None:
    a = gen.scenario(F(bursts=(("1", 1.0, 2, 1.0),)))
    r = _diff(a, gen.scenario(F(bursts=(("1", 1.0, 2, 1.0), ("1", 1.5, 3, 1.0))), seed=2))
    assert "diff.error_frames_new" in _rules(r)
    r2 = _diff(a, gen.scenario(F(bursts=(("1", 1.0, 3, 1.0),)), seed=2))
    assert "diff.error_frames_new" not in _rules(r2)  # 3 is not more than twice 2


def test_signals_without_a_dbc_range_use_the_observed_span() -> None:
    text = gen.BUS_DBC.read_text().replace("[0|300]", "[0|0]")
    from benchwarden.engine import load_dbc_bytes

    dbcs = DbcSet([load_dbc_bytes("r.dbc", text.encode())])
    a = build_timeline(gen.scenario(), dbcs)
    b = build_timeline(gen.scenario(F(speed_override=(1.2, 1.25, 400.0)), seed=2), dbcs)
    r = diff_timelines(a, b)
    dev = next(f for f in r.differences if f.rule == "diff.signal_deviation")
    assert dev.subject.signal == "Speed" and 0.02 < float(dev.evidence["tolerance"]) < 1.0


def test_unknown_ids_and_messages_without_signals_are_compared_by_timing_only() -> None:
    a = [Frame(i * 10_000_000, "1", 0x7AB, dlc=1, data=b"\x00") for i in range(100)]
    b = [Frame(i * 10_000_000, "1", 0x7AB, dlc=1, data=b"\x01") for i in range(50)]
    assert _rules(_diff(a, b)) == {}  # the failing recording just ends earlier: not a dropout
    other = [Frame(i * 10_000_000, "1", 0x7AC, dlc=1, data=b"\x01") for i in range(100)]
    a += other
    b = sorted(b + other, key=lambda f: f.timestamp_ns)
    r = _diff(sorted(a, key=lambda f: f.timestamp_ns), b)
    assert set(_rules(r)) == {"diff.message_dropout"}
    assert r.plots == []  # unknown id: nothing to decode
    assert "<p>" in render_html(r)


def test_anchor_on_a_signal_never_reached_in_one_run() -> None:
    import pytest

    from benchwarden.engine.diff import DiffInputError

    with pytest.raises(DiffInputError, match="not found in the failing trace"):
        _diff(
            gen.scenario(F(state_fault_at=1.5)),
            gen.scenario(seed=2),
            anchor="signal:EngineData.EngineState=Fault",
        )

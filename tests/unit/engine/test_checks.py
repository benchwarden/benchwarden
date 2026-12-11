"""RT-CHK-1/2/3: the checks against their fixtures' expected findings (T-CHK-cycle,
T-CHK-errors, T-CHK-range, T-CHK-stuck). Set BW_UPDATE_GOLDEN=1 to rewrite the JSON files
after a reviewed change."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from benchwarden.engine import DbcSet, Frame, build_timeline, dumps, load_dbc_file
from benchwarden.engine.checks import (
    CheckConfig,
    check_cycle_time,
    check_error_frames,
    check_signal_range,
    is_checksum,
    is_counter,
    run_checks,
)

from .conftest import gen

GOLDEN = Path(__file__).parents[2] / "fixtures" / "engine" / "checks"
MS = 1_000_000

CASES = {
    "cycle": (
        gen.Faults(
            dropout=(0x100, 1.0, 1.1),
            cycles=((0x200, 150, 1.0), (gen.J1939_ID, 60, 1.0)),
            silent=(0x300,),
        ),
        CheckConfig(),
        check_cycle_time,
    ),
    "errors": (
        gen.Faults(bursts=(("1", 0.5, 2, 10.0), ("1", 1.5, 16, 1.0), ("2", 1.9, 1, 1.0))),
        CheckConfig(),
        check_error_frames,
    ),
    "range": (gen.Faults(speed_override=(1.0, 1.05, 400.0)), CheckConfig(), check_signal_range),
    "stuck": (
        gen.Faults(counter_frozen_from=1.2),
        CheckConfig(stuck_signals=("BodyStatus.CabinTemp",), stuck_for_s=1.0),
        check_signal_range,
    ),
}


def _dbcs() -> DbcSet:
    return DbcSet([load_dbc_file(gen.BUS_DBC), load_dbc_file(gen.J1939_DBC)])


@pytest.mark.parametrize("name", sorted(CASES))
def test_expected_findings(name: str) -> None:
    faults, config, check = CASES[name]
    tl = build_timeline(gen.scenario(faults), _dbcs())
    text = dumps([f.to_dict() for f in sorted(check(tl, config), key=lambda f: f.order())])
    path = GOLDEN / f"{name}.json"
    if os.environ.get("BW_UPDATE_GOLDEN") == "1":
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    assert text == path.read_text(encoding="utf-8")


def _rules(findings: list) -> list[tuple[str, str]]:  # type: ignore[type-arg]
    return [(f.rule, f.subject.text()) for f in findings]


def test_cycle_time_findings() -> None:
    """T-CHK-cycle: timeout, late, early, missing."""
    faults, config, _ = CASES["cycle"]
    found = check_cycle_time(build_timeline(gen.scenario(faults), _dbcs()), config)
    rules = _rules(found)
    assert ("cycle_time.timeout", "1:0x100") in rules
    assert ("cycle_time.late", "2:0x200") in rules
    assert ("cycle_time.early", "1:0x18FF0017x") in rules
    assert ("cycle_time.missing", "-:0x300") in rules
    timeout = next(f for f in found if f.rule == "cycle_time.timeout")
    assert timeout.severity == "error" and timeout.evidence["count"] == 1
    assert timeout.t_start_ns is not None and 990 * MS <= timeout.t_start_ns <= 1000 * MS
    assert "timed out 1 time:" in timeout.message
    missing = next(f for f in found if f.rule == "cycle_time.missing")
    assert missing.t_start_ns is None and missing.severity == "error"


def test_a_clean_bus_has_no_cycle_findings() -> None:
    assert check_cycle_time(build_timeline(gen.scenario(), _dbcs()), CheckConfig()) == []


def test_silence_to_the_end_is_a_timeout() -> None:
    tl = build_timeline(gen.scenario(gen.Faults(dropout=(0x100, 1.5, 9.0))), _dbcs())
    found = [f for f in check_cycle_time(tl, CheckConfig()) if f.rule == "cycle_time.timeout"]
    assert len(found) == 1 and found[0].evidence["silent_to_end"] is True
    assert found[0].t_end_ns == tl.meta.last_ts_ns


def test_several_timeouts_are_counted() -> None:
    frames = [Frame(t * MS, "1", 0x100, dlc=8, data=bytes(8)) for t in (0, 10, 100, 110, 300, 310)]
    found = check_cycle_time(build_timeline(frames, _dbcs()), CheckConfig())
    timeout = next(f for f in found if f.rule == "cycle_time.timeout")
    assert timeout.evidence["count"] == 2 and timeout.evidence["worst_gap_ns"] == 190 * MS
    assert "2 times" in timeout.message


def test_error_frames() -> None:
    """T-CHK-errors."""
    faults, config, _ = CASES["errors"]
    found = check_error_frames(build_timeline(gen.scenario(faults), _dbcs()), config)
    counts = {
        f.subject.channel: f.evidence["count"] for f in found if f.rule == "error_frames.count"
    }
    assert counts == {"1": 18, "2": 1}
    bursts = [(f.evidence["count"], f.severity) for f in found if f.rule == "error_frames.burst"]
    assert bursts == [(2, "warning"), (16, "error")]
    first = next(f for f in found if f.rule == "error_frames.count" and f.subject.channel == "1")
    assert first.t_start_ns == 500 * MS


def test_out_of_range() -> None:
    """T-CHK-range."""
    faults, config, _ = CASES["range"]
    found = check_signal_range(build_timeline(gen.scenario(faults), _dbcs()), config)
    oor = [f for f in found if f.rule == "signal.out_of_range"]
    assert len(oor) == 1
    f = oor[0]
    assert (
        f.subject.signal == "Speed" and f.evidence["frames"] == 5 and f.evidence["worst"] == 400.0
    )
    assert f.evidence["runs_total"] == 1 and "[0, 300] km/h" in f.message


def test_stuck() -> None:
    """T-CHK-stuck: a frozen alive counter (error) and an opt-in signal (warning)."""
    faults, config, _ = CASES["stuck"]
    found = check_signal_range(build_timeline(gen.scenario(faults), _dbcs()), config)
    stuck = {(f.subject.signal, f.severity) for f in found if f.rule == "signal.stuck"}
    assert ("AliveCounter", "error") in stuck and ("CabinTemp", "warning") in stuck
    clean = check_signal_range(build_timeline(gen.scenario(), _dbcs()), CheckConfig())
    assert [f for f in clean if f.rule == "signal.stuck"] == []


def test_runs_are_capped() -> None:
    frames = []
    for i in range(40):
        speed = 40_000 if i % 2 else 100  # 400 km/h every other frame
        frames.append(
            Frame(
                i * 10 * MS,
                "1",
                0x100,
                dlc=8,
                data=speed.to_bytes(2, "little") + bytes([130, 2, i % 16, 0, 0, 0]),
            )
        )
    found = check_signal_range(build_timeline(frames, _dbcs()), CheckConfig(max_runs_per_signal=3))
    oor = [f for f in found if f.rule == "signal.out_of_range"]
    assert (
        len(oor) == 3
        and oor[0].evidence["runs_total"] == 20
        and "runs_total" not in oor[1].evidence
    )


def test_signals_without_a_range_are_not_checked() -> None:
    dbc = gen.BUS_DBC.read_text().replace("[0|300]", "[0|0]")
    from benchwarden.engine import load_dbc_bytes

    dbcs = DbcSet([load_dbc_bytes("r.dbc", dbc.encode())])
    tl = build_timeline(gen.scenario(gen.Faults(speed_override=(1.0, 1.05, 400.0))), dbcs)
    assert not [f for f in check_signal_range(tl, CheckConfig()) if f.rule == "signal.out_of_range"]


def test_run_checks_sorts_and_names() -> None:
    faults = gen.Faults(
        dropout=(0x100, 1.0, 1.1), bursts=(("1", 1.5, 3, 1.0),), speed_override=(0.5, 0.52, 400.0)
    )
    found = run_checks(build_timeline(gen.scenario(faults), _dbcs()))
    assert found == sorted(found, key=lambda f: f.order())
    assert {f.rule for f in found} >= {
        "cycle_time.timeout",
        "error_frames.burst",
        "signal.out_of_range",
    }
    assert run_checks(build_timeline(gen.scenario(), _dbcs())) == []


def test_config_and_names() -> None:
    d = CheckConfig(stuck_signals=("A.B",)).to_dict()
    assert d["stuck_signals"] == ["A.B"] and d["cycle_tolerance"] == 0.25
    assert is_counter("AliveCounter") and is_counter("Msg_Cnt") and not is_counter("Encounter")
    assert is_checksum("CRC_Body") and is_checksum("MsgChecksum") and not is_checksum("Chunk")


def test_error_frames_without_a_channel() -> None:
    frames = [Frame(0, None, 0, is_error_frame=True)]
    found = check_error_frames(build_timeline(frames, _dbcs()), CheckConfig())
    assert [f.message for f in found] == ["The bus has 1 error frame, the first at 0.000 s."]


def test_two_stuck_runs_and_undecodable_signals() -> None:
    def engine(t: int, counter: int, length: int = 8) -> Frame:
        data = (5000).to_bytes(2, "little") + bytes([130, 2, counter, 0, 0, 0])
        return Frame(t, "1", 0x100, dlc=length, data=data[:length])

    frames = [engine(i * 10 * MS, 0 if i < 6 else 1 if i < 12 else i % 16) for i in range(20)]
    frames.append(Frame(300 * MS, "1", 0x200, dlc=1, data=b"\x01"))  # too short for BodyStatus
    found = [
        f
        for f in check_signal_range(build_timeline(frames, _dbcs()), CheckConfig())
        if f.rule == "signal.stuck"
    ]
    assert [f.evidence.get("runs_total") for f in found] == [2, None]

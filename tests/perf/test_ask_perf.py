"""Ask your trace stays cheap (docs/tools/TRACE_TRIAGE.md §7): `AskSession.open` reads the
failing and the passing trace as `analyze_failure` does (`failure.prepare`), so it costs at most
1.5 times that reading (measured at 1M + 1M frames: about 0.8x, as it skips the triage when a
report is given); and the first `signal_stats` on a signal of a 1M-frame message (decode, cache,
statistics and time per labelled value) takes at most 2 s (measured: about 0.4 s). With `CI` set
the limits are relaxed by half.
"""

from __future__ import annotations

import os
import time

import pytest

from benchwarden.analysis import AskSession, load_dbc
from benchwarden.analysis.failure import prepare
from benchwarden.analysis.sample import DBC, sample_trace

SLACK = 1.5 if os.environ.get("CI") else 1.0
SECONDS = 910.0  # about 200k frames per trace
HEARTBEAT_DBC = (
    'VERSION ""\nNS_ :\nBS_:\nBU_: ECU X\nBO_ 256 Heartbeat: 8 ECU\n'
    ' SG_ AliveCounter : 0|4@1+ (1,0) [0|15] "" X\n'
    ' SG_ Mode : 8|8@1+ (1,0) [0|3] "" X\n'
    'BA_DEF_ BO_ "GenMsgCycleTime" INT 0 65535;\nBA_DEF_DEF_ "GenMsgCycleTime" 0;\n'
    'BA_ "GenMsgCycleTime" BO_ 256 10;\n'
    'VAL_ 256 Mode 0 "Off" 1 "Idle" 2 "Run" 3 "Fault" ;\n'
)


def _heartbeat(frames: int) -> str:
    """One 10 ms message for `frames` frames; Mode cycles Off, Idle, Run every 100 frames."""
    rows = ["base hex  timestamps absolute", "Begin Triggerblock"]
    for i in range(frames):
        rows.append(f"{i / 100:.6f} 1  100 Rx   d 8 {i % 16:02X} {(i // 100) % 3:02X} 00 00 00 "
                    "00 00 00")  # fmt: skip
    rows.append("End TriggerBlock")
    return "\n".join(rows) + "\n"


@pytest.mark.slow
def test_open_costs_at_most_one_and_a_half_times_the_reading_of_analyze_failure() -> None:
    failing = sample_trace(failing=True, duration_s=SECONDS).encode()
    passing = sample_trace(failing=False, duration_s=SECONDS).encode()
    dbc = load_dbc(DBC)
    start = time.perf_counter()
    prepared = prepare(failing, "asc", dbc=dbc, reference=passing, bitrate=500_000)
    reading = time.perf_counter() - start
    start = time.perf_counter()
    session = AskSession.open(failing, "asc", dbc=dbc, reference=passing, bitrate=500_000,
                              report={})  # fmt: skip
    opened = time.perf_counter() - start
    assert prepared.fail.collected.frames > 190_000
    assert opened <= 1.5 * SLACK * reading, f"{opened:.2f} s vs {reading:.2f} s"
    assert not session.call("signal_stats", {"message": "EngineStatus",
                                             "signal": "EngineState"}).is_error  # fmt: skip


@pytest.mark.slow
def test_the_first_signal_stats_on_a_million_frames_takes_at_most_2_s() -> None:
    session = AskSession.open(_heartbeat(1_000_000), "asc", dbc=HEARTBEAT_DBC, report={})
    start = time.perf_counter()
    cold = session.call("signal_stats", {"message": "Heartbeat", "signal": "Mode"})
    first = time.perf_counter() - start
    start = time.perf_counter()
    session.call("signal_stats", {"message": "Heartbeat", "signal": "Mode"})
    warm = time.perf_counter() - start
    out = cold.for_model
    assert out["n"] == 1_000_000 and out["max"]["value"] == 2.0
    assert [x["label"] for x in out["labelled"]] == ["Off", "Idle", "Run"]
    assert first <= 2.0 * SLACK, f"{first:.2f} s"
    assert warm < first

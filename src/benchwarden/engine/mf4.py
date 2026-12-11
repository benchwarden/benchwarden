"""MF4 (ASAM MDF 4) traces through python-can's `MF4Reader` (ADR-0033 D2).

The only engine module that imports python-can, and only inside `mf4_frames`, so importing the
engine never loads it. It needs the optional extra `mf4` (asammdf). python-can's reader returns
times as the file's start time plus the offset; the engine subtracts the start again and keeps
microseconds (the float sum carries no more precision than that).
"""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path
from typing import Any

from benchwarden.analysis.errors import AnalysisError, TraceFormatError
from benchwarden.analysis.load import check_frame
from benchwarden.analysis.model import Frame as AnalysisFrame
from benchwarden.engine.model import Frame, from_analysis

MF4_HINT = 'Install the MF4 support with: pip install "benchwarden[mf4]"'


def mf4_frames(path: Path) -> Generator[Frame, None, None]:
    """Frames of an MF4 bus-logging file, in time order. Raises TraceFormatError."""
    try:
        import asammdf  # noqa: F401  (python-can's reader needs it)
        from can.io.mf4 import MF4Reader
    except ImportError:
        raise TraceFormatError(
            "Reading MF4 needs the optional asammdf package.", hint=MF4_HINT
        ) from None
    try:
        reader = MF4Reader(str(path))
    except Exception as exc:  # asammdf raises many types for a bad file
        raise TraceFormatError(
            f"The MF4 file {path.name} can't be read ({type(exc).__name__}).",
            hint="Check that it is an ASAM MDF 4 bus-logging file with CAN frames.",
        ) from None
    try:
        start = float(reader._start_timestamp)  # the header's start time (python-can internal)
        for msg in reader:
            yield _frame(msg, start)
    except AnalysisError:
        raise
    except Exception as exc:  # asammdf and numpy raise many types for a bad file
        raise TraceFormatError(
            f"The MF4 file {path.name} can't be read ({type(exc).__name__}).",
            hint="Check that it is an ASAM MDF 4 bus-logging file with CAN frames.",
        ) from None
    finally:
        reader.stop()


def _frame(msg: Any, start: float) -> Frame:
    """An engine frame of a python-can message, checked like every reader's frames."""
    seconds = round((float(msg.timestamp) - start) * 1_000_000) / 1_000_000
    channel = None if msg.channel is None else str(msg.channel)[:64]
    if msg.is_error_frame:
        frame = AnalysisFrame(seconds, 0, b"", False, False, True, 0, channel, False, None)
    else:
        remote = bool(msg.is_remote_frame)
        data = b"" if remote else bytes(msg.data)
        frame = AnalysisFrame(
            seconds,
            int(msg.arbitration_id),
            data,
            bool(msg.is_extended_id),
            bool(msg.is_fd),
            False,
            int(msg.dlc) if remote else len(data),
            channel,
            remote,
            "rx" if msg.is_rx else "tx",
        )
    checked = from_analysis(check_frame(frame, "An MF4 frame"))
    # µs, as the float sum carries no more precision than that
    return checked._replace(timestamp_ns=round((float(msg.timestamp) - start) * 1_000_000) * 1000)

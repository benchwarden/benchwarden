"""RT-ENG-2/3: the engine's streaming readers (T-ENG-asc, -blf, -csv, -mf4, -cross, -stream-*,
-hostile). The fixtures are written by python-can's writers, an independent implementation."""

from __future__ import annotations

import importlib.util
import io
import sys
from pathlib import Path
from typing import Any

import pytest

from benchwarden.analysis.errors import AnalysisError, TraceFormatError
from benchwarden.engine import Frame, detect_format, file_digest, open_frames, read_frames
from benchwarden.engine.model import from_analysis
from benchwarden.engine.readers import limits_for

from .conftest import us

HOSTILE_PATH = Path(__file__).parents[2] / "fixtures" / "analysis" / "hostile.py"


def _read(path: Path) -> list[Frame]:
    with open_frames(path) as frames:
        return list(frames)


@pytest.mark.parametrize("fmt", ["asc", "csv", "mf4"])
def test_exact_formats(fmt: str, bus_files: dict[str, Path], bus_frames: list[Frame]) -> None:
    """T-ENG-asc, T-ENG-csv, T-ENG-mf4: every field, the direction included."""
    assert _read(bus_files[fmt]) == bus_frames


def test_blf(bus_files: dict[str, Path], bus_frames: list[Frame]) -> None:
    """T-ENG-blf: python-can's BLF writer truncates times to the ns below; µs agree."""
    assert us(_read(bus_files["blf"])) == bus_frames


def test_cross_format(bus_files: dict[str, Path]) -> None:
    """T-ENG-cross: the same frames from every format."""
    reads = {fmt: us(_read(p)) for fmt, p in bus_files.items()}
    assert reads["asc"] == reads["blf"] == reads["csv"] == reads["mf4"]
    tx = [f for f in reads["asc"] if f.direction == "tx"]
    assert [f.arbitration_id for f in tx] == [0x7E0] * 3
    assert any(f.is_remote for f in reads["blf"]) and any(f.is_fd for f in reads["mf4"])
    assert sum(f.is_error_frame for f in reads["asc"]) == 0


def test_detect_format() -> None:
    assert detect_format(Path("a.BLF")) == "blf"
    assert detect_format(Path("a.mdf")) == "mf4"
    with pytest.raises(TraceFormatError, match="unknown"):
        detect_format(Path("trace.trc"))
    with pytest.raises(TraceFormatError, match="no suffix"):
        detect_format(Path("trace"))


def test_missing_file(tmp_path: Path) -> None:
    with pytest.raises(TraceFormatError, match="can't be opened"), open_frames(tmp_path / "x.asc"):
        pass
    with pytest.raises(TraceFormatError, match="can't be opened"):
        file_digest(tmp_path / "x.asc")


def test_digest(bus_files: dict[str, Path]) -> None:
    import hashlib

    data = bus_files["blf"].read_bytes()
    assert file_digest(bus_files["blf"]) == (hashlib.sha256(data).hexdigest(), len(data))


def test_mf4_needs_its_extra(monkeypatch: pytest.MonkeyPatch, bus_files: dict[str, Path]) -> None:
    monkeypatch.setitem(sys.modules, "asammdf", None)
    with (
        pytest.raises(TraceFormatError, match="asammdf") as exc,
        open_frames(bus_files["mf4"]) as it,
    ):
        list(it)
    assert exc.value.hint is not None and "benchwarden[mf4]" in exc.value.hint


def test_mf4_bad_file(tmp_path: Path) -> None:
    bad = tmp_path / "bad.mf4"
    bad.write_bytes(b"not an mdf file" * 10)
    with pytest.raises(TraceFormatError, match="can't be read"), open_frames(bad) as it:
        list(it)


def test_mf4_is_read_from_a_path() -> None:
    with pytest.raises(TraceFormatError, match="file path"):
        list(read_frames(io.BytesIO(b""), "mf4"))


def test_mf4_error_and_remote_frames(tmp_path: Path) -> None:
    from .conftest import gen

    frames = [
        Frame(0, "1", 0x10, dlc=1, data=b"\x01", direction="rx"),
        Frame(1_000_000, "1", 0, is_error_frame=True),
        Frame(2_000_000, "1", 0x10, dlc=4, is_remote=True, direction="tx"),
        Frame(3_000_000, None, 0x11, dlc=1, data=b"\x02", direction="rx"),
    ]
    path = gen.write_trace(frames[:3], tmp_path / "e.mf4")
    got = _read(path)
    assert got == frames[:3]


class Spy(io.RawIOBase):
    """A binary stream that records how much each call asks for."""

    def __init__(self, data: bytes) -> None:
        self._inner = io.BytesIO(data)
        self.largest = 0

    def readable(self) -> bool:
        return True

    def readinto(self, b: Any) -> int:
        self.largest = max(self.largest, len(b))
        return self._inner.readinto(b)

    def read(self, n: int = -1) -> bytes:
        assert n is not None and n >= 0, "a streaming reader never reads the whole file"
        self.largest = max(self.largest, n)
        return self._inner.read(n)

    def readline(self, limit: int | None = -1) -> bytes:
        assert limit is not None and limit > 0, "lines are read with a limit"
        self.largest = max(self.largest, limit)
        return self._inner.readline(limit)


@pytest.mark.parametrize("fmt", ["asc", "blf", "csv"])
def test_streaming(fmt: str, bus_files: dict[str, Path], bus_frames: list[Frame]) -> None:
    """T-ENG-stream-asc, T-ENG-stream-blf: the file is read piece by piece."""
    data = bus_files[fmt].read_bytes()
    spy = Spy(data)
    got = list(read_frames(spy, fmt))  # type: ignore[arg-type]
    assert len(got) == len(bus_frames)
    assert spy.largest < 2 * 1024 * 1024


def test_limits_scale_with_the_file() -> None:
    small = limits_for(1000)
    big = limits_for(10 * 1024**3)
    assert small.max_blf_inflated_bytes == 64 * 1000 + 512 * 1024 * 1024
    assert big.max_blf_inflated_bytes == 64 * 10 * 1024**3 + 512 * 1024 * 1024
    assert small.max_blf_container_bytes == big.max_blf_container_bytes  # each stays bounded


def _hostile() -> Any:
    spec = importlib.util.spec_from_file_location("bw_hostile_cases_engine", HOSTILE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


HOSTILE = _hostile()
TRACE_CASES = [c for c in HOSTILE.cases() if c.fmt is not None]


@pytest.mark.parametrize("case", TRACE_CASES, ids=[c.name for c in TRACE_CASES])
def test_hostile_through_the_stream(case: Any) -> None:
    """T-ENG-hostile: every hostile trace either fails with the same error class as the bytes
    reader or yields the same frames."""
    import benchwarden.analysis as analysis

    try:
        expected = [from_analysis(f) for f in analysis.read_trace(case.trace, case.fmt)]
        expected_error = None
    except AnalysisError as exc:
        expected, expected_error = [], type(exc)
    try:
        got = list(read_frames(io.BytesIO(case.trace), case.fmt))
        got_error = None
    except AnalysisError as exc:
        got, got_error = [], type(exc)
    assert got_error is expected_error
    assert got == expected

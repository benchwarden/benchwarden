"""RT-ENG-2 (T-ENG-stream-mem): a trace much larger than the readers' buffers is read with a
small, bounded peak of Python memory (the file is never held whole)."""

from __future__ import annotations

import tracemalloc
from pathlib import Path

import pytest

from benchwarden.engine import Frame, csv_lines, open_frames, to_asc_bytes, write_blf, write_lines

MIB = 1024 * 1024


def _frames(n: int) -> list[Frame]:
    return [
        Frame(i * 100_000, "1", 0x100 + i % 64, dlc=8, data=bytes([i & 0xFF] * 8)) for i in range(n)
    ]


@pytest.mark.slow
@pytest.mark.parametrize("fmt", ["asc", "blf", "csv"])
def test_peak_memory_is_bounded(fmt: str, tmp_path: Path) -> None:
    frames = _frames(400_000)
    path = tmp_path / f"big.{fmt}"
    with path.open("wb") as fh:
        if fmt == "asc":
            fh.write(to_asc_bytes(frames))
        elif fmt == "blf":
            write_blf(frames, fh)
        else:
            write_lines(csv_lines(frames), fh)
    del frames
    size = path.stat().st_size
    tracemalloc.start()
    try:
        count = 0
        with open_frames(path) as it:
            for _ in it:
                count += 1
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert count == 400_000
    assert peak < 8 * MIB, f"{fmt}: peak {peak / MIB:.1f} MiB for a {size / MIB:.1f} MiB file"
    if fmt != "blf":
        assert size > 3 * peak  # the text formats are far larger than what is held

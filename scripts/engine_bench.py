"""Throughput and peak memory of the engine's readers (ENGINE_SPEC §10), for STATUS.md.

Writes a synthetic trace of about `--mb` MB per format into a temporary directory, then reads
each in a fresh interpreter (so the peak RSS is that read's alone): frames, seconds, MB/s and
the peak RSS. MF4 is written with python-can's MF4Writer (slow per message), so it is smaller.

Usage: uv run python scripts/engine_bench.py [--mb 100]
"""

from __future__ import annotations

import argparse
import json
import resource
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def _one(path: str) -> None:
    from benchwarden.engine import DbcSet, open_frames, timeline_of_file

    p = Path(path)
    t0 = time.perf_counter()
    n = 0
    with open_frames(p) as frames:
        for _ in frames:
            n += 1
    read_s = time.perf_counter() - t0
    t1 = time.perf_counter()
    timeline_of_file(p, DbcSet([]))
    tl_s = time.perf_counter() - t1
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    rss_mb = rss / (1024 * 1024) if sys.platform == "darwin" else rss / 1024
    size = p.stat().st_size / 1e6
    print(
        json.dumps(
            {
                "format": p.suffix[1:],
                "mb": round(size, 1),
                "frames": n,
                "read_s": round(read_s, 2),
                "read_mb_s": round(size / read_s, 1),
                "timeline_s": round(tl_s, 2),
                "peak_rss_mb": round(rss_mb, 1),
            }
        )
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mb", type=float, default=100.0)
    parser.add_argument("--one")
    args = parser.parse_args()
    if args.one:
        _one(args.one)
        return
    from benchwarden.engine import Frame, csv_lines, to_asc_bytes, write_blf, write_lines

    def frames(n: int) -> list[Frame]:
        return [
            Frame(
                i * 100_000,
                "1",
                0x100 + i % 64,
                dlc=8,
                data=bytes([(i * 7) & 0xFF] * 4 + [i & 0xFF] * 4),
            )
            for i in range(n)
        ]

    with tempfile.TemporaryDirectory() as d:
        paths = []
        asc = Path(d) / "big.asc"
        asc.write_bytes(to_asc_bytes(frames(int(args.mb * 1e6 / 52))))
        paths.append(asc)
        blf = Path(d) / "big.blf"
        with blf.open("wb") as fh:
            write_blf(frames(int(args.mb * 1e6 / 9)), fh)
        paths.append(blf)
        csvp = Path(d) / "big.csv"
        with csvp.open("wb") as fh:
            write_lines(csv_lines(frames(int(args.mb * 1e6 / 50))), fh)
        paths.append(csvp)
        try:
            import can
            from can.io.mf4 import MF4Writer

            mf4 = Path(d) / "big.mf4"
            w = MF4Writer(str(mf4))
            start = w._start_time
            for f in frames(int(min(args.mb, 10) * 1e6 / 30)):
                w.on_message_received(
                    can.Message(
                        timestamp=start + f.timestamp_ns / 1e9,
                        arbitration_id=f.arbitration_id,
                        data=f.data,
                        channel=1,
                    )
                )
            w.stop()
            paths.append(mf4)
        except ImportError:
            pass
        for p in paths:
            subprocess.run([sys.executable, __file__, "--one", str(p)], check=True)


if __name__ == "__main__":
    main()

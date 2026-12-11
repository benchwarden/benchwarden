"""RT-DIFF-6: the evidence bundle (RELEASE_DIFF_SPEC §6). For each top difference with a time,
the frames of both runs within ±10 s of it (aligned) as ASC files that keep each trace's own
timestamps, and a manifest with every slice's window, frame count and sha256."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from pathlib import Path

from benchwarden import __version__
from benchwarden.engine.canonical import dumps
from benchwarden.engine.diff.align import Alignment
from benchwarden.engine.diff.model import DiffResult, EvidenceSlice
from benchwarden.engine.model import Finding, Frame, Json
from benchwarden.engine.readers import open_frames
from benchwarden.engine.writers import ASC_FOOTER, asc_header, asc_line, seconds_text

WINDOW_NS = 10_000_000_000
MAX_SLICE_FRAMES = 500_000  # per slice file; the rest is cut with a comment line


def plan_slices(top: Sequence[Finding]) -> list[EvidenceSlice]:
    out = []
    n = 0
    for f in top:
        if f.t_start_ns is None:
            continue
        n += 1
        kind = f.rule.split(".", 1)[1]
        t = f.t_start_ns
        out.append(EvidenceSlice(f.id, f"evidence/{n:02d}-{kind}", (t - WINDOW_NS, t + WINDOW_NS)))
    return out


class _Slice:
    """One ASC evidence file written while its trace streams past (never held in memory)."""

    def __init__(self, path: Path, comment: str) -> None:
        self.fh = path.open("wb")
        self.digest = hashlib.sha256()
        self.frames = 0
        self.full = False
        for line in asc_header(comment):
            self._write(line)

    def _write(self, line: str) -> None:
        data = line.encode("ascii", errors="replace") + b"\n"
        self.fh.write(data)
        self.digest.update(data)

    def add(self, frame: Frame) -> None:
        if self.frames >= MAX_SLICE_FRAMES:
            self.full = True
            return
        self._write(asc_line(frame))
        self.frames += 1

    def close(self) -> str:
        if self.full:
            self._write(f"// cut at {MAX_SLICE_FRAMES} frames")
        self._write(ASC_FOOTER)
        self.fh.close()
        return self.digest.hexdigest()


def _collect(path: Path, windows: Sequence[tuple[int, int]], t0: int) -> list[list[Frame]]:
    """The frames of `path` in each aligned window, one streaming pass (for tests and small
    windows; `write_evidence` streams to files instead)."""
    out: list[list[Frame]] = [[] for _ in windows]
    with open_frames(path) as frames:
        for frame in frames:
            t = frame.timestamp_ns - t0
            for i, (lo, hi) in enumerate(windows):
                if lo <= t <= hi and len(out[i]) < MAX_SLICE_FRAMES:
                    out[i].append(frame)
    return out


def _stream(
    path: Path, windows: Sequence[tuple[int, int]], t0: int, sinks: Sequence[_Slice]
) -> None:
    with open_frames(path) as frames:
        for frame in frames:
            t = frame.timestamp_ns - t0
            for (lo, hi), sink in zip(windows, sinks, strict=True):
                if lo <= t <= hi:
                    sink.add(frame)


def write_evidence(
    result: DiffResult, out_dir: Path, pass_path: Path, fail_path: Path, alignment: Alignment
) -> None:
    """Fill `result.evidence` and write the slices and `evidence/manifest.json`, one streaming
    pass per run with every slice file open (at most 10 per run)."""
    slices = plan_slices(result.top)
    windows = [s.window_ns for s in slices]
    root = out_dir / "evidence"
    root.mkdir(parents=True, exist_ok=True)
    for run, path, meta, t0 in (
        ("pass", pass_path, result.pass_meta, alignment.pass_t0_ns),
        ("fail", fail_path, result.fail_meta, alignment.fail_t0_ns),
    ):
        sinks = []
        try:
            for s in slices:
                d = out_dir / s.dir
                d.mkdir(parents=True, exist_ok=True)
                lo, hi = s.window_ns
                comment = (
                    f"BenchWarden evidence slice: {run} run {meta.file} (sha256 {meta.sha256})\n"
                    f"difference {s.difference}\n"
                    f"aligned window {seconds_text(lo)} s to {seconds_text(hi)} s; "
                    f"timestamps are the trace's own (origin {seconds_text(t0)} s)"
                )
                sinks.append(_Slice(d / f"{run}.asc", comment))
            if slices:
                _stream(path, windows, t0, sinks)
        finally:
            digests = [sink.close() for sink in sinks]
        for s, sink, digest in zip(slices, sinks, digests, strict=True):
            if run == "pass":
                s.pass_frames, s.pass_sha256 = sink.frames, digest
            else:
                s.fail_frames, s.fail_sha256 = sink.frames, digest
    result.evidence = slices
    manifest: dict[str, Json] = {
        "tool": {"name": "benchwarden", "version": __version__},
        "inputs": {
            "pass": {"file": result.pass_meta.file, "sha256": result.pass_meta.sha256},
            "fail": {"file": result.fail_meta.file, "sha256": result.fail_meta.sha256},
            "dbcs": [{"file": d["file"], "sha256": d["sha256"]} for d in result.dbcs],
        },
        "alignment": alignment.to_dict(),
        "slices": [
            {**s.to_dict(), "pass_sha256": s.pass_sha256, "fail_sha256": s.fail_sha256}
            for s in slices
        ],
    }
    (root / "manifest.json").write_text(dumps(manifest), encoding="utf-8")

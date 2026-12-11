"""The packaged SN-B example (ADR-0027): its bench files are byte-identical copies of
examples/sensor-node-bench, and the board directory holds documents only (no ground truth):
the shared datasheets and two revisions, each with its docs and its simulator variant."""

from __future__ import annotations

from pathlib import Path

from benchwarden.board.run import (
    EXAMPLE_BENCH,
    EXAMPLE_BOARD,
    EXAMPLE_FIRMWARE_BENCH,
    EXAMPLE_POLICY,
)

ROOT = Path(__file__).resolve().parents[3]


def test_example_bench_matches_the_repo_example() -> None:
    src = ROOT / "examples" / "sensor-node-bench"
    assert EXAMPLE_BENCH.read_bytes() == (src / "bench.yaml").read_bytes()
    assert EXAMPLE_POLICY.read_bytes() == (src / "policy.yaml").read_bytes()
    assert EXAMPLE_FIRMWARE_BENCH.read_bytes() == (src / "bench-firmware.yaml").read_bytes()
    image = "firmware/sn-b-esp32.bin.gz"
    assert (EXAMPLE_FIRMWARE_BENCH.parent / image).read_bytes() == (src / image).read_bytes()


def test_example_board_has_documents_only() -> None:
    folders = sorted(p.name for p in EXAMPLE_BOARD.iterdir() if p.is_dir())
    assert folders == ["bench", "datasheets", "revisions"]
    for rev in ("rev-b", "rev-c"):  # documents and the simulator variant, no stored basis
        files = sorted(p.name for p in (EXAMPLE_BOARD / "revisions" / rev).iterdir())
        assert files == ["docs", "simulator.json"]
    assert not list(EXAMPLE_BOARD.rglob("*truth*"))

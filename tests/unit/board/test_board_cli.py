"""`benchwarden board run --revision`: the revision to validate, its simulator variant passed to
the pipeline's server in memory, and the banner. No server starts in these tests."""

from __future__ import annotations

import io
import shutil
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from benchwarden.board import server
from benchwarden.board.console import Console
from benchwarden.board.pipeline import EXIT_BENCH, EXIT_INPUT, Options, Pipeline
from benchwarden.board.run import EXAMPLE_BOARD, run_board
from benchwarden.cli.main import app


@pytest.fixture
def board(tmp_path: Path) -> Path:
    """A copy of the packaged example, bench folder included."""
    target = tmp_path / "sn-b"
    shutil.copytree(EXAMPLE_BOARD, target)
    return target


@pytest.fixture
def ran(monkeypatch: pytest.MonkeyPatch) -> list[Options]:
    """Pipeline.run records its options instead of running."""
    seen: list[Options] = []

    def record(self: Pipeline) -> int:
        seen.append(self.o)
        return 0

    monkeypatch.setattr(Pipeline, "run", record)
    return seen


def _run(board: Path, *extra: str) -> Any:
    bench = board / "bench"
    args = ["board", "run", str(board), "--bench", str(bench / "bench.yaml")]
    args += ["--policy", str(bench / "policy.yaml"), "--fake", *extra]
    return CliRunner().invoke(app, args)


def _tree(path: Path) -> dict[str, bytes]:
    return {p.relative_to(path).as_posix(): p.read_bytes() for p in path.rglob("*") if p.is_file()}


def test_default_is_the_latest_revision(board: Path, ran: list[Options]) -> None:
    result = _run(board, "--out", str(board.parent / "out"))
    assert result.exit_code == 0, result.output
    [opts] = ran
    assert opts.revision is not None and opts.revision.label == "rev-c"
    assert opts.sim_variant == "rev-c"


def test_revision_option_picks_the_revision(board: Path, ran: list[Options]) -> None:
    result = _run(board, "--revision", "rev-b", "--out", str(board.parent / "out"))
    assert result.exit_code == 0, result.output
    [opts] = ran
    assert opts.revision is not None and opts.revision.label == "rev-b"
    assert opts.sim_variant == "rev-b"


def test_unknown_revision_is_bad_input_and_lists_the_labels(
    board: Path, ran: list[Options]
) -> None:
    result = _run(board, "--revision", "rev-z", "--out", str(board.parent / "out"))
    assert result.exit_code == EXIT_INPUT
    assert "rev-z" in result.output and "rev-b, rev-c" in result.output
    assert ran == []


def test_out_set_to_the_board_folder_writes_nothing_of_the_bench(
    board: Path, ran: list[Options]
) -> None:
    """Ruling 13: the variant is applied in the server's memory. No folder is copied or removed,
    even when --out is the board folder itself (which holds the bench folder)."""
    before = _tree(board)
    result = _run(board, "--revision", "rev-c", "--out", str(board))
    assert result.exit_code == 0, result.output
    assert _tree(board) == before
    [opts] = ran
    assert opts.bench == (board / "bench" / "bench.yaml").resolve()  # the bench file itself
    assert opts.sim_variant == "rev-c"


def test_banner_names_revision_and_variant_then_the_variant_line(
    board: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, Any]] = []

    def no_server(bench: Path, policy: Path, data_dir: Path, **kw: Any) -> server.Server:
        calls.append(kw)
        raise server.ServerError("no server in this test")

    monkeypatch.setattr(server, "start", no_server)
    out = io.StringIO()
    code = run_board(
        board,
        board / "bench" / "bench.yaml",
        board / "bench" / "policy.yaml",
        out=board.parent / "out",
        fake=True,
        console=Console(out, color=False),
        revision="rev-c",
    )
    assert code == EXIT_BENCH  # a server that does not start is a bench problem (cli.md: 4)
    assert calls == [{"sim_variant": "rev-c"}]
    lines = out.getvalue().splitlines()
    banner = next(i for i, x in enumerate(lines) if "· revision rev-c ·" in x)
    assert "· simulator rev-c ·" in lines[banner]
    variant = next(i for i, x in enumerate(lines) if "simulated board: variant rev-c" in x)
    assert variant > banner
    assert "from revisions/rev-c/simulator.json" in lines[variant]


def test_no_variant_on_a_bench_without_a_simulated_board(
    board: Path, ran: list[Options], tmp_path: Path
) -> None:
    sim_bench = Path(__file__).resolve().parents[3] / "examples" / "sim-bench"
    args = ["board", "run", str(board), "--bench", str(sim_bench / "bench.yaml")]
    args += ["--policy", str(sim_bench / "policy.yaml"), "--fake", "--out", str(tmp_path / "o")]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    [opts] = ran
    assert opts.revision is not None and opts.revision.label == "rev-c"
    assert opts.sim_variant is None

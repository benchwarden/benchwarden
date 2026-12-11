"""Entry points of the board validator (`benchwarden board run` and `benchwarden board demo`),
shared by the CLI and the tests.

`run_board` builds the model (Claude, or the canned FAKE MODEL), then hands over to the
pipeline. It validates one revision of the board (the latest unless one is named). When that
revision declares a simulator variant (`simulator.json`, board/revisions.py) and the bench has a
simulated SN-B board, the pipeline's server starts that board as the variant
(`serve --sim-variant`, in memory). The bench file is never written or copied.

`demo_board` copies the packaged SN-B example (documents and simulated bench) into a work
directory and validates its revision rev-b with the fake model, so the whole flow runs in about
20 seconds with no hardware and no API key.

Side effects: writes the output directory (reports, the bench data directory); starts and stops
one BenchWarden server subprocess through the pipeline.
"""

from __future__ import annotations

import shutil
import sys
from datetime import datetime
from pathlib import Path

from benchwarden.board.console import Console
from benchwarden.board.documents import DocumentError
from benchwarden.board.llm import ClaudeModel, Model, ModelError, NoApiKey
from benchwarden.board.pipeline import EXIT_INPUT, Options, Pipeline
from benchwarden.board.revisions import Revision, find_revision, read_simulator

EXAMPLES = Path(__file__).resolve().parent / "examples"
EXAMPLE_BOARD = EXAMPLES / "sn-b"  # the SN-B sensor node: revisions rev-b and rev-c, datasheets
DEMO_REVISION = "rev-b"  # the demo's story: the two assembly faults of revision B
EXAMPLE_BENCH = EXAMPLE_BOARD / "bench" / "bench.yaml"  # = examples/sensor-node-bench/bench.yaml
EXAMPLE_POLICY = EXAMPLE_BOARD / "bench" / "policy.yaml"
EXAMPLE_FIRMWARE_BENCH = EXAMPLE_BOARD / "bench" / "bench-firmware.yaml"  # real firmware (ADR-0029)
DEMO_DIR = Path("benchwarden-board-demo")


def default_out(board_dir: Path) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return Path("benchwarden-board-out") / f"{board_dir.name}-{stamp}"


def sim_variant_for(bench: Path, declared: str | None) -> str | None:
    """The variant to start the bench's simulated SN-B board as: `declared` (a revision's
    simulator.json) when the bench has such a board, else None. An unreadable bench gives None:
    the server reports its problem."""
    if declared is None:
        return None
    from benchwarden.config.bench import Bench, SimSensorNodeDevice
    from benchwarden.config.issues import ConfigError
    from benchwarden.config.loader import load_file

    try:
        devices = load_file(bench, Bench).model.devices.values()
    except ConfigError:  # the server reports the bench file's problem with its context
        return None
    return declared if any(isinstance(d, SimSensorNodeDevice) for d in devices) else None


def run_board(
    board_dir: Path,
    bench: Path,
    policy: Path,
    *,
    out: Path | None = None,
    data_dir: Path | None = None,
    fake: bool = False,
    auto_approve: bool = False,
    console: Console | None = None,
    revision: str | None = None,
) -> int:
    """Run the six steps on one revision of a board (None: the latest). Returns the process
    exit code (pipeline.EXIT_*)."""
    console = console or Console()
    out_dir = (out or default_out(board_dir)).resolve()
    rev: Revision | None = None
    variant: str | None = None
    if board_dir.is_dir() or revision is not None:
        try:
            rev = find_revision(board_dir.resolve(), revision)
            variant = read_simulator(rev)
        except DocumentError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return EXIT_INPUT
    model: Model
    if fake:
        from benchwarden.board.fake import FakeModel

        model = FakeModel()
    else:
        try:
            model = ClaudeModel(docs=[])
        except (NoApiKey, ModelError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return EXIT_INPUT
    opts = Options(
        board_dir=board_dir.resolve(),
        bench=bench.resolve(),
        policy=policy.resolve(),
        out_dir=out_dir,
        data_dir=(data_dir or out_dir / "benchwarden-data").resolve(),
        auto_approve=auto_approve,
        revision=rev,
        sim_variant=sim_variant_for(bench.resolve(), variant),
    )
    return Pipeline(opts, model, console).run()


def missing_emulator(bench: Path) -> str | None:
    """The emulator a bench's firmware needs but this host lacks (None if all are there)."""
    import shutil as _shutil

    from benchwarden.config.bench import Bench, SimSensorNodeDevice, default_emulator_executable
    from benchwarden.config.loader import load_file

    for device in load_file(bench, Bench).model.devices.values():
        if isinstance(device, SimSensorNodeDevice) and device.sim.firmware is not None:
            fw = device.sim.firmware
            name = fw.executable or default_emulator_executable(fw)
            if _shutil.which(name) is None and not (bench.parent / name).is_file():
                return name
    return None


def demo_board(
    out: Path | None = None, *, firmware: bool = False, console: Console | None = None
) -> int:
    """Copy the SN-B example into `out` (default ./benchwarden-board-demo) and validate its
    revision rev-b on the simulated bench with the FAKE MODEL (rev-c sorts last, but the demo
    tells the rev-b story). With `firmware`, the real SN-B firmware runs in an ESP32 emulator on
    the bench (ADR-0029). The copy is left in place so the documents can be edited and the run
    repeated with `benchwarden board run`."""
    work = (out or DEMO_DIR).resolve()
    board = work / "sn-b"
    if board.exists():
        shutil.rmtree(board)
    shutil.copytree(EXAMPLE_BOARD, board)
    bench = board / "bench" / ("bench-firmware.yaml" if firmware else "bench.yaml")
    if firmware:
        needed = missing_emulator(bench)
        if needed is not None:
            print(
                f"error: the firmware demo needs the emulator {needed!r} on PATH and it is not "
                "there. Install Espressif's QEMU (docs/EMULATION.md), or run the demo without "
                "--firmware for the modelled firmware.",
                file=sys.stderr,
            )
            return EXIT_INPUT
    return run_board(
        board,
        bench,
        board / "bench" / "policy.yaml",
        out=work / "out",
        fake=True,
        auto_approve=True,
        console=console,
        revision=DEMO_REVISION,
    )

"""RT-DIFF-9 (T-DIFF-cli): `benchwarden diff` and `benchwarden convert` end to end."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from benchwarden.cli.main import app
from benchwarden.engine import open_frames, to_asc_bytes, write_blf

from ..engine.conftest import gen

runner = CliRunner()


@pytest.fixture(scope="module")
def traces(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    d = tmp_path_factory.mktemp("cli")
    out = {}
    with (d / "pass.blf").open("wb") as fh:
        write_blf(gen.scenario(), fh)
    out["pass"] = d / "pass.blf"
    out["same"] = d / "same.asc"
    out["same"].write_bytes(to_asc_bytes(gen.scenario(seed=2)))
    out["fail"] = d / "fail.asc"
    out["fail"].write_bytes(
        to_asc_bytes(gen.scenario(gen.Faults(dropout=(0x100, 1.0, 1.3)), seed=2))
    )
    return out


def _diff(traces: dict[str, Path], fail: str, out: Path, *extra: str):  # type: ignore[no-untyped-def]
    return runner.invoke(
        app,
        [
            "diff",
            str(traces["pass"]),
            str(traces[fail]),
            "--dbc",
            str(gen.BUS_DBC),
            "--out",
            str(out),
            *extra,
        ],
    )


def test_exit_1_with_differences(traces: dict[str, Path], tmp_path: Path) -> None:
    r = _diff(traces, "fail", tmp_path / "o")
    assert r.exit_code == 1, r.output
    assert r.output.startswith("DIFFERENCES FOUND") and "cause (likely): Likely cause:" in r.output
    assert {p.name for p in (tmp_path / "o").iterdir()} == {"report.html", "diff.json", "evidence"}


def test_exit_0_without(traces: dict[str, Path], tmp_path: Path) -> None:
    r = _diff(traces, "same", tmp_path / "o", "--lang", "de")
    assert r.exit_code == 0, r.output
    assert r.output.startswith("NO RELEVANT DIFFERENCE")
    assert '<html lang="de">' in (tmp_path / "o" / "report.html").read_text()


def test_json(traces: dict[str, Path], tmp_path: Path) -> None:
    r = _diff(traces, "fail", tmp_path / "o", "--json")
    assert r.exit_code == 1
    payload = json.loads(r.output)
    assert payload["verdict"] == "differences_found" and payload["first_divergence"]["t_ns"] > 0
    assert payload["likely_cause"]["status"] == "likely"


def test_out_must_be_empty_unless_forced(traces: dict[str, Path], tmp_path: Path) -> None:
    out = tmp_path / "o"
    out.mkdir()
    (out / "keep.txt").write_text("mine")
    (out / "diff.json").write_text("old")
    (out / "evidence").mkdir()
    (out / "evidence" / "stale.asc").write_text("old")
    r = _diff(traces, "fail", out)
    assert r.exit_code == 2 and "not empty" in r.output
    r = _diff(traces, "fail", out, "--force")
    assert r.exit_code == 1
    assert (out / "keep.txt").read_text() == "mine" and not (
        out / "evidence" / "stale.asc"
    ).exists()
    assert json.loads((out / "diff.json").read_text())["schema_version"] == 1
    file_out = tmp_path / "f"
    file_out.write_text("x")
    assert _diff(traces, "fail", file_out).exit_code == 2


@pytest.mark.parametrize(
    ("args", "match"),
    [
        (["--lang", "fr"], "not supported"),
        (["--anchor", "nonsense"], "can't be read"),
        (["--anchor", "id:0x7AA"], "not found"),
    ],
)
def test_input_errors_exit_2(
    args: list[str], match: str, traces: dict[str, Path], tmp_path: Path
) -> None:
    r = _diff(traces, "fail", tmp_path / "o", *args)
    assert r.exit_code == 2 and match in r.output


def test_missing_inputs_exit_2(traces: dict[str, Path], tmp_path: Path) -> None:
    r = runner.invoke(
        app, ["diff", str(traces["pass"]), str(traces["fail"]), "--out", str(tmp_path / "o")]
    )
    assert r.exit_code == 2 and "At least one DBC" in r.output
    r = runner.invoke(
        app,
        [
            "diff",
            str(tmp_path / "nope.blf"),
            str(traces["fail"]),
            "--dbc",
            str(gen.BUS_DBC),
            "--out",
            str(tmp_path / "o"),
        ],
    )
    assert r.exit_code == 2 and "can't be opened" in r.output
    r = runner.invoke(
        app,
        [
            "diff",
            str(traces["pass"]),
            str(traces["fail"]),
            "--dbc",
            str(tmp_path / "x.dbc"),
            "--out",
            str(tmp_path / "o"),
        ],
    )
    assert r.exit_code == 2 and "can't be read" in r.output


def test_an_internal_error_is_exit_2(
    traces: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import benchwarden.engine.diff as diff_mod

    def boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(diff_mod, "diff_files", boom)
    r = _diff(traces, "fail", tmp_path / "o")
    assert r.exit_code == 2 and "Internal error (RuntimeError: boom)" in r.output


def test_an_unwritable_output_is_exit_2(
    traces: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import benchwarden.engine.diff as diff_mod

    def nope(*args: object, **kwargs: object) -> None:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(diff_mod, "write_diff", nope)
    r = _diff(traces, "fail", tmp_path / "o")
    assert r.exit_code == 2 and "can't be written" in r.output


@pytest.mark.posix_only
def test_convert_with_an_unreadable_source_closes_its_temporary_file(tmp_path: Path) -> None:
    """The temporary target is closed before it is removed: on Windows an open file can't be
    deleted, so a leaked descriptor turned exit 2 into a crash."""
    fds = Path("/dev/fd")
    before = len(list(fds.iterdir()))
    r = runner.invoke(app, ["convert", str(tmp_path / "missing.asc"), str(tmp_path / "z.asc")])
    assert r.exit_code == 2, r.output
    assert len(list(fds.iterdir())) == before
    assert not list(tmp_path.glob("*.part"))


def test_convert(traces: dict[str, Path], tmp_path: Path) -> None:
    for name in ("x.blf", "x.asc", "x.csv"):
        target = tmp_path / name
        r = runner.invoke(app, ["convert", str(traces["fail"]), str(target)])
        assert r.exit_code == 0, r.output
        with open_frames(target) as a, open_frames(traces["fail"]) as b:
            assert list(a) == list(b)
    r = runner.invoke(app, ["convert", str(traces["fail"]), str(tmp_path / "x.csv")])
    assert r.exit_code == 2 and "exists" in r.output
    r = runner.invoke(
        app, ["convert", str(traces["fail"]), str(tmp_path / "d.csv"), "--dbc", str(gen.BUS_DBC)]
    )
    assert r.exit_code == 0 and "EngineState" in (tmp_path / "d.csv").read_text()
    assert (
        runner.invoke(app, ["convert", str(traces["fail"]), str(tmp_path / "y.mf4")]).exit_code == 2
    )
    assert (
        runner.invoke(
            app,
            ["convert", str(traces["fail"]), str(tmp_path / "y.asc"), "--dbc", str(gen.BUS_DBC)],
        ).exit_code
        == 2
    )
    assert (
        runner.invoke(
            app, ["convert", str(traces["fail"]), str(traces["fail"]), "--force"]
        ).exit_code
        == 2
    )
    assert (
        runner.invoke(
            app, ["convert", str(tmp_path / "missing.asc"), str(tmp_path / "z.asc")]
        ).exit_code
        == 2
    )
    assert not list(tmp_path.glob("*.part"))
    assert (
        runner.invoke(app, ["convert", str(traces["fail"]), str(tmp_path / "x.trc")]).exit_code == 2
    )


def test_convert_json_and_no_partial_file(traces: dict[str, Path], tmp_path: Path) -> None:
    r = runner.invoke(app, ["convert", str(traces["fail"]), str(tmp_path / "j.blf"), "--json"])
    assert r.exit_code == 0 and json.loads(r.output)["frames"] > 200
    broken = tmp_path / "broken.asc"
    broken.write_bytes(to_asc_bytes([]).replace(b"End TriggerBlock", b"0.5 1 800 Rx d 1 01"))
    r = runner.invoke(app, ["convert", str(broken), str(tmp_path / "k.blf")])
    assert r.exit_code == 2 and "out of range" in r.output
    assert not list(tmp_path.glob("*.part")) and not (tmp_path / "k.blf").exists()

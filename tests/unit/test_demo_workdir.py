"""`benchwarden demo --out DIR` with a relative DIR (0.1.0rc2 from PyPI: the server, started with
the project as its working directory, got the project-relative paths a second time)."""

from __future__ import annotations

from pathlib import Path

import pytest

from benchwarden.demo import scenario


class _Stop(Exception):
    pass


def test_a_relative_out_dir_gives_the_server_absolute_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[Path, Path]] = []

    def start_server(project: Path, data: Path) -> None:
        seen.append((project, data))
        raise _Stop

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(scenario, "_start_server", start_server)
    with pytest.raises(_Stop):
        scenario.run_demo(lambda line: None, out=Path("demo-out"))
    project, data = seen[0]
    assert project.is_absolute() and data.is_absolute()
    assert (project / "bench.yaml").is_file()
    assert project.is_relative_to(tmp_path.resolve())

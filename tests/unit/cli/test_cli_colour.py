"""CLI verdict colour (DESIGN.md §5, ADR-0023): only the verdict word, only on a terminal, never
under NO_COLOR, TERM=dumb, a pipe or --json; the plain text stays greppable."""

from __future__ import annotations

import io
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from benchwarden.cli import output
from benchwarden.cli.main import app

ESC = "\x1b["
SIM = Path(__file__).resolve().parents[3] / "examples" / "sim-bench"


class _Tty(io.StringIO):
    def isatty(self) -> bool:
        return True


def _as_tty(monkeypatch: pytest.MonkeyPatch) -> None:
    """Inside the test body: pytest's capture swaps sys.stdout after fixtures have run."""
    monkeypatch.setattr(sys, "stdout", _Tty())
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")


def test_terminal_gets_the_state_colour(monkeypatch: pytest.MonkeyPatch) -> None:
    _as_tty(monkeypatch)
    assert output.verdict("DENIED", "deny") == "\x1b[1;38;2;255;106;77mDENIED\x1b[0m"
    assert output.verdict("OK", "allow") == "\x1b[38;2;76;195;138mOK\x1b[0m"
    assert output.verdict("skip", None) == "skip"  # not a verdict: stays plain


@pytest.mark.parametrize(("var", "value"), [("NO_COLOR", "1"), ("TERM", "dumb")])
def test_no_color_and_dumb_terminals_stay_plain(
    monkeypatch: pytest.MonkeyPatch, var: str, value: str
) -> None:
    _as_tty(monkeypatch)
    monkeypatch.setenv(var, value)
    assert output.verdict("DENIED", "deny") == "DENIED"
    assert output.verdicts_in("✘ psu_set → DENIED") == "✘ psu_set → DENIED"


def test_a_pipe_stays_plain(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    monkeypatch.delenv("NO_COLOR", raising=False)
    assert output.verdict("DENIED", "deny") == "DENIED"


def test_status_padding_counts_visible_characters(monkeypatch: pytest.MonkeyPatch) -> None:
    _as_tty(monkeypatch)
    padded = output.status_verdict("completed", 17)
    assert padded.startswith(ESC) and padded.endswith("m" + "completed" + "\x1b[0m" + " " * 8)
    assert output.status_verdict("queued", 8) == "queued  "  # no state colour


def test_only_verdict_words_in_a_line_are_coloured(monkeypatch: pytest.MonkeyPatch) -> None:
    _as_tty(monkeypatch)
    line = output.verdicts_in("✔ psu_set 24.0 V → DENIED LIMIT_EXCEEDED (max 14.5 V)")
    plain = line.replace("\x1b[38;2;76;195;138m", "").replace("\x1b[1;38;2;255;106;77m", "")
    assert plain.replace("\x1b[0m", "") == "✔ psu_set 24.0 V → DENIED LIMIT_EXCEEDED (max 14.5 V)"
    assert line.count(ESC) == 4  # ✔ and DENIED, each opened and reset


def test_cli_output_under_the_test_runner_is_plain() -> None:
    args = ["validate", "--bench", str(SIM / "bench.yaml"), "--policy", str(SIM / "policy.yaml")]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0 and "Validation OK" in result.output and ESC not in result.output

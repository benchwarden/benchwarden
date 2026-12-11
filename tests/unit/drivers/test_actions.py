"""Declared action runner: no shell, whole-element placeholders, confinement (DRV-10, INV-11).

T-INV11-injection: shell metacharacters reach the child as one unchanged argv element.
T-INV11-traversal: `../`, absolute paths and symlinks leading out of allowed_dirs are refused.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from benchwarden.config.bench import Action
from benchwarden.drivers.actions import DeclaredActions
from benchwarden.drivers.base import ActionRunner
from benchwarden.errors import ExecCode, ExecutionError
from benchwarden.ids import IdFactory
from tests.sim_project import SIM, sim_bench

ECHO = "import json,sys;print(json.dumps(sys.argv[1:]))"
ENV = "import json,os;print(json.dumps(sorted(os.environ)))"
CWD = "import os;print(os.getcwd())"
TO = 5.0


class Sink:
    def __init__(self) -> None:
        self.data = bytearray()
        self.closed = False

    def write(self, data: bytes) -> int:
        self.data.extend(data)
        return len(data)

    def close(self) -> None:
        self.closed = True


def action(argv: list[str], params: dict[str, Any] | None = None, **kw: Any) -> Action:
    return Action.model_validate(
        {"argv": argv, "params": params or {}, "allowed_executables": ["{python}"], **kw}
    )


@pytest.fixture
def bench_dir(tmp_path: Path) -> Path:
    d = tmp_path / "bench"
    (d / "firmware").mkdir(parents=True)
    (d / "firmware" / "fw-4.2.1.hex").write_text(":00000001FF\n")
    (tmp_path / "secret.hex").write_text("outside\n")
    return d


def runner(bench_dir: Path, actions: dict[str, Action], **kw: Any) -> DeclaredActions:
    kw.setdefault("environ", {"PATH": os.environ.get("PATH", ""), "SECRET_TOKEN": "bwt_x"})
    counter = iter(range(1, 1000))
    ids = IdFactory(lambda n: next(counter).to_bytes(n, "big"))
    return DeclaredActions(
        actions, bench_dir=bench_dir, data_dir=bench_dir / ".benchwarden", ids=ids, **kw
    )


def echo_runner(bench_dir: Path) -> DeclaredActions:
    return runner(
        bench_dir,
        {
            "echo": action(["{python}", "-c", ECHO, "{text}"], {"text": {"type": "string"}}),
            "echo_dash": action(
                ["{python}", "-c", ECHO, "{text}"],
                {"text": {"type": "string", "allow_leading_dash": True}},
            ),
            "flash": action(
                ["{python}", "-c", ECHO, "--image", "{image}"],
                {
                    "image": {
                        "type": "file",
                        "allowed_dirs": ["firmware"],
                        "extensions": [".hex"],
                        "must_exist": True,
                    }
                },
            ),
        },
    )


def run_json(r: DeclaredActions, name: str, params: dict[str, Any]) -> Any:
    sink = Sink()
    status = r.run(name, params, output=sink, wait_s=TO, timeout=TO)
    assert status.state == "completed", status
    assert sink.closed
    return json.loads(sink.data)


def test_conforms(bench_dir: Path) -> None:
    r = echo_runner(bench_dir)
    assert isinstance(r, ActionRunner)
    assert r.device_id == "actions"
    assert r.capabilities.actions == ("echo", "echo_dash", "flash")
    with pytest.raises(ExecutionError, match="identity is not supported"):
        r.identity(timeout=TO)


# ---------------------------------------------------------------- T-INV11-injection
@pytest.mark.parametrize(
    "value",
    [
        "; rm -rf /",
        "$(touch pwned)",
        "`touch pwned`",
        "a && touch pwned",
        "a | touch pwned",
        "--x=y",
        "-rf",
        "*",
        "line1\nline2",
        "' \" \\ $HOME %PATH%",
        "",
    ],
)
def test_injection_strings_stay_one_argv_element(bench_dir: Path, value: str) -> None:
    r = echo_runner(bench_dir)
    if value.startswith("-"):
        # Option-like values are refused unless the param opts in (allow_leading_dash) ...
        with pytest.raises(ExecutionError, match="starts with '-'"):
            r.prepare("echo", {"text": value})
    else:
        assert run_json(r, "echo", {"text": value}) == [value]
    # ... and where they are allowed, every value still reaches the child as one element.
    assert run_json(r, "echo_dash", {"text": value}) == [value]
    assert not list(bench_dir.rglob("pwned"))


def test_file_param_becomes_its_resolved_absolute_path(bench_dir: Path) -> None:
    got = run_json(echo_runner(bench_dir), "flash", {"image": "firmware/fw-4.2.1.hex"})
    assert got == ["--image", str((bench_dir / "firmware" / "fw-4.2.1.hex").resolve())]


# ---------------------------------------------------------------- T-INV11-traversal
@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("../secret.hex", "without '..'"),
        ("firmware/../../secret.hex", "without '..'"),
        ("/etc/passwd.hex", "without '..'"),
        ("other/fw.hex", "not inside an allowed directory"),
        ("firmware/missing.hex", "does not exist"),
        ("firmware/fw-4.2.1.bin", "extensions"),
    ],
)
def test_bad_file_params_are_refused(bench_dir: Path, value: str, message: str) -> None:
    r = echo_runner(bench_dir)
    with pytest.raises(ExecutionError, match=message) as err:
        r.run("flash", {"image": value}, output=None, wait_s=TO, timeout=TO)
    assert err.value.code is ExecCode.ACTION_FAILED
    assert "flash was refused" in err.value.message
    assert r.running() == 0


def symlink(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"cannot create symlinks here: {exc}")


def test_symlink_leading_out_of_the_allowed_dir_is_refused(bench_dir: Path) -> None:
    symlink(bench_dir / "firmware" / "evil.hex", bench_dir.parent / "secret.hex")
    with pytest.raises(ExecutionError, match="leads outside firmware/"):
        echo_runner(bench_dir).run(
            "flash", {"image": "firmware/evil.hex"}, output=None, wait_s=TO, timeout=TO
        )


def test_symlink_to_a_file_with_another_extension_is_refused(bench_dir: Path) -> None:
    (bench_dir / "firmware" / "tool.sh").write_text("#!/bin/sh\n")
    symlink(bench_dir / "firmware" / "tool.hex", bench_dir / "firmware" / "tool.sh")
    with pytest.raises(ExecutionError, match="without an allowed extension"):
        echo_runner(bench_dir).run(
            "flash", {"image": "firmware/tool.hex"}, output=None, wait_s=TO, timeout=TO
        )


def test_symlink_inside_the_allowed_dir_is_allowed(bench_dir: Path) -> None:
    symlink(bench_dir / "firmware" / "latest.hex", bench_dir / "firmware" / "fw-4.2.1.hex")
    got = run_json(echo_runner(bench_dir), "flash", {"image": "firmware/latest.hex"})
    assert got[1].endswith("fw-4.2.1.hex")


def test_directory_is_not_a_file(bench_dir: Path) -> None:
    (bench_dir / "firmware" / "dir.hex").mkdir()
    with pytest.raises(ExecutionError, match="not a regular file"):
        echo_runner(bench_dir).run(
            "flash", {"image": "firmware/dir.hex"}, output=None, wait_s=TO, timeout=TO
        )


# ---------------------------------------------------------------- argv and params
def test_unknown_action(bench_dir: Path) -> None:
    with pytest.raises(ExecutionError, match="not a declared action"):
        echo_runner(bench_dir).prepare("rm", {})


@pytest.mark.parametrize(
    ("params", "message"),
    [
        ({}, "param text is required"),
        ({"text": "x", "extra": 1}, "unknown params extra"),
        ({"text": 5}, "must be a string"),
        ({"text": "x" * 300}, "longer than 256"),
    ],
)
def test_param_checks(bench_dir: Path, params: dict[str, Any], message: str) -> None:
    with pytest.raises(ExecutionError, match=message):
        echo_runner(bench_dir).prepare("echo", params)


def test_embedded_placeholder_is_refused(bench_dir: Path) -> None:
    r = runner(
        bench_dir, {"a": action(["{python}", "--image={image}"], {"image": {"type": "string"}})}
    )
    with pytest.raises(ExecutionError, match="embeds a placeholder"):
        r.prepare("a", {"image": "x"})


def test_undeclared_placeholder_is_refused(bench_dir: Path) -> None:
    r = runner(bench_dir, {"a": action(["{python}", "{nope}"])})
    with pytest.raises(ExecutionError, match="undeclared placeholder"):
        r.prepare("a", {})


def test_optional_param_not_given_drops_its_element(bench_dir: Path) -> None:
    params = {"n": {"type": "int", "required": False}, "mode": {"type": "enum", "values": ["a"]}}
    r = runner(bench_dir, {"a": action(["{python}", "-c", ECHO, "{n}", "{mode}"], params)})
    assert run_json(r, "a", {"mode": "a"}) == ["a"]
    assert run_json(r, "a", {"mode": "a", "n": 3}) == ["3", "a"]


def test_builtins(bench_dir: Path) -> None:
    r = runner(bench_dir, {"a": action(["{python}", "-c", ECHO, "{data_dir}", "{bench_dir}"])})
    assert run_json(r, "a", {}) == [
        str((bench_dir / ".benchwarden").resolve()),
        str(bench_dir.resolve()),
    ]
    prepared = r.prepare("a", {})
    assert prepared.argv[0] == sys.executable


# ---------------------------------------------------------------- the executable
def test_executable_must_be_listed_literally(bench_dir: Path) -> None:
    sh = shutil.which("sh") or "/bin/sh"
    r = runner(bench_dir, {"a": action([sh, "-c", "echo hi"])})  # allowed: {python} only
    with pytest.raises(ExecutionError, match="not in allowed_executables"):
        r.prepare("a", {})


def test_executable_that_does_not_exist(bench_dir: Path) -> None:
    missing = str(bench_dir / "bin" / "flash")
    r = runner(bench_dir, {"a": action([missing], allowed_executables=[missing])})
    with pytest.raises(ExecutionError, match="was not found or is not allowed"):
        r.prepare("a", {})


def test_bare_name_resolves_only_through_the_allowed_path(bench_dir: Path) -> None:
    tool_dir = bench_dir / "bin"
    tool_dir.mkdir()
    tool = tool_dir / ("mytool.exe" if sys.platform == "win32" else "mytool")  # PATHEXT
    shutil.copy(sys.executable, tool)
    tool.chmod(0o755)
    act = action(["mytool", "--version"], allowed_executables=["mytool"])
    ok = runner(bench_dir, {"a": act}, environ={"PATH": str(tool_dir)})
    assert ok.prepare("a", {}).argv[0] == "mytool"
    no_path = runner(bench_dir, {"a": act}, environ={})
    with pytest.raises(ExecutionError, match="not found"):
        no_path.prepare("a", {})


def test_relative_executable_is_relative_to_the_bench_dir(bench_dir: Path) -> None:
    tool = bench_dir / "tools" / "py"
    tool.parent.mkdir()
    shutil.copy(sys.executable, tool)
    tool.chmod(0o755)
    r = runner(bench_dir, {"a": action(["tools/py", "-V"], allowed_executables=["tools/py"])})
    assert r.prepare("a", {}).argv[0] == "tools/py"


@pytest.mark.posix_only
def test_a_file_that_cannot_be_executed(bench_dir: Path) -> None:
    exe = bench_dir / "flash"
    exe.write_text("not a program")
    exe.chmod(0o644)
    r = runner(bench_dir, {"a": action([str(exe)], allowed_executables=[str(exe)])})
    with pytest.raises(ExecutionError, match="could not be started") as err:
        r.run("a", {}, output=None, wait_s=TO, timeout=TO)
    assert err.value.code is ExecCode.ACTION_FAILED


# ---------------------------------------------------------------- process environment
def test_only_allowlisted_environment_reaches_the_child(bench_dir: Path) -> None:
    r = runner(
        bench_dir,
        {"env": action(["{python}", "-c", ENV])},
        environ={"PATH": os.environ.get("PATH", ""), "SECRET_TOKEN": "bwt_x", "HOME": "/h"},
    )
    names = run_json(r, "env", {})
    assert "SECRET_TOKEN" not in names and "HOME" not in names
    assert "PATH" in names


def test_empty_env_allowlist(bench_dir: Path) -> None:
    r = runner(bench_dir, {"env": action(["{python}", "-c", ENV], env_allowlist=[])})
    names = run_json(r, "env", {})
    assert "PATH" not in names and "SECRET_TOKEN" not in names


def test_cwd_is_the_bench_dir(bench_dir: Path) -> None:
    sink = Sink()
    r = runner(bench_dir, {"cwd": action(["{python}", "-c", CWD])})
    r.run("cwd", {}, output=sink, wait_s=TO, timeout=TO)
    assert Path(sink.data.decode().strip()).resolve() == bench_dir.resolve()


# ---------------------------------------------------------------- lifecycle and bounds
def test_failing_action(bench_dir: Path) -> None:
    r = runner(
        bench_dir, {"bad": action(["{python}", "-c", "import sys;print('boom');sys.exit(3)"])}
    )
    status = r.run("bad", {}, output=None, wait_s=TO, timeout=TO)
    assert (status.state, status.exit_code) == ("failed", 3)
    assert status.output_tail.strip() == "boom"
    assert status.duration_ms is not None and status.duration_ms >= 0
    assert r.status(status.action_id) == status


def test_output_is_bounded_and_the_tail_kept(bench_dir: Path) -> None:
    code = "import sys;sys.stdout.write('x'*5000+'END')"
    r = runner(bench_dir, {"big": action(["{python}", "-c", code])}, output_cap=1000)
    sink = Sink()
    status = r.run("big", {}, output=sink, wait_s=TO, timeout=TO)
    assert len(sink.data) == 1000
    assert status.output_bytes == 5003
    assert status.output_truncated
    assert status.output_tail.endswith("END")
    assert len(status.output_tail) == 2048


@pytest.mark.slow
def test_wait_returns_running_then_status_finishes(bench_dir: Path) -> None:
    r = runner(bench_dir, {"slow": action(["{python}", "-c", "import time;time.sleep(0.3)"])})
    status = r.run("slow", {}, output=None, wait_s=0.0, timeout=TO)
    assert status.state == "running" and status.action_id == "act_00000001"
    assert r.running() == 1
    assert r.wait(status.action_id, TO).state == "completed"
    assert r.running() == 0


@pytest.mark.slow
@pytest.mark.posix_only
def test_timeout_kills_the_whole_process_group(bench_dir: Path) -> None:
    pidfile = bench_dir / "child.pid"
    code = (
        "import subprocess,sys,time;"
        "c=subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)']);"
        f"open({str(pidfile)!r},'w').write(str(c.pid));time.sleep(30)"
    )
    # 2 s: the parent must start and spawn its child before the timeout, even on a loaded CI box
    r = runner(
        bench_dir, {"hang": action(["{python}", "-c", code], timeout="2s")}, kill_grace_s=0.2
    )
    start = time.monotonic()
    status = r.run("hang", {}, output=None, wait_s=8.0, timeout=TO)
    assert status.state == "timeout"
    assert time.monotonic() - start < 5.0
    child = int(pidfile.read_text())
    deadline = time.monotonic() + 2.0
    while _alive(child) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not _alive(child)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # pragma: no cover
        return True
    # A zombie still answers; check that it is not just waiting to be reaped.
    try:
        waited, _ = os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        return _not_zombie(pid)
    return waited == 0


def _not_zombie(pid: int) -> bool:
    status = Path(f"/proc/{pid}/status")
    if status.exists():
        return "State:\tZ" not in status.read_text()
    import subprocess

    argv = ["ps", "-o", "stat=", "-p", str(pid)]
    out = subprocess.run(argv, capture_output=True, text=True, check=False).stdout.strip()  # noqa: S603
    return bool(out) and not out.startswith("Z")


@pytest.mark.slow
@pytest.mark.posix_only
def test_term_ignored_then_killed(bench_dir: Path) -> None:
    code = "import signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);time.sleep(30)"
    r = runner(
        bench_dir, {"stubborn": action(["{python}", "-c", code], timeout="200ms")}, kill_grace_s=0.2
    )
    status = r.run("stubborn", {}, output=None, wait_s=5.0, timeout=TO)
    assert status.state == "timeout"


@pytest.mark.slow
def test_cancel_all(bench_dir: Path) -> None:
    r = runner(
        bench_dir,
        {"slow": action(["{python}", "-c", "import time;time.sleep(30)"])},
        kill_grace_s=0.2,
    )
    a = r.run("slow", {}, output=None, wait_s=0.0, timeout=TO)
    b = r.run("slow", {}, output=None, wait_s=0.0, timeout=TO)
    assert r.running() == 2
    assert r.cancel_all(timeout=3.0) == 2
    assert r.status(a.action_id).state == "cancelled"
    assert r.status(b.action_id).state == "cancelled"
    assert r.running() == 0
    assert r.cancel_all(timeout=1.0) == 0
    r.close()


def test_unknown_action_id(bench_dir: Path) -> None:
    with pytest.raises(ExecutionError, match="no action 'act_ffffffff'"):
        echo_runner(bench_dir).status("act_ffffffff")


def test_sink_close_errors_are_logged(bench_dir: Path) -> None:
    class BadSink(Sink):
        def close(self) -> None:
            raise RuntimeError("disk gone")

    r = echo_runner(bench_dir)
    status = r.run("echo", {"text": "x"}, output=BadSink(), wait_s=TO, timeout=TO)
    assert status.state == "completed"


# ---------------------------------------------------------------- the sim bench action
@pytest.mark.slow
def test_sim_bench_flash_action_runs_the_flasher(tmp_path: Path) -> None:
    bench_dir = tmp_path / "sim-bench"
    shutil.copytree(SIM, bench_dir)
    declared = sim_bench().actions["flash_ecu"]
    fast = declared.model_copy(update={"argv": [*declared.argv, "--delay", "0.05"]})
    r = DeclaredActions({"flash_ecu": fast}, bench_dir=bench_dir, data_dir=bench_dir / ".bw")
    status = r.run(
        "flash_ecu", {"image": "firmware/fw-4.2.1.hex"}, output=None, wait_s=20, timeout=20
    )
    assert status.state == "completed", status.output_tail
    assert (bench_dir / ".bw" / "sim" / "ecu_firmware.txt").read_text() == "4.2.1\n"
    assert "fw 4.2.1 written" in status.output_tail


@pytest.mark.posix_only
def test_a_resolved_batch_file_is_refused(bench_dir: Path) -> None:
    """INV-11 (ADR-0022): even when argv[0] resolves to a .bat/.cmd (PATHEXT on Windows)."""
    tool = bench_dir / "flash.cmd"
    tool.write_text("#!/bin/sh\nexit 0\n")
    tool.chmod(0o755)
    act = Action.model_validate({"argv": [str(tool)], "allowed_executables": [str(tool)]})
    r = runner(bench_dir, {"flash": act})
    with pytest.raises(ExecutionError, match="is a batch file") as err:
        r.run("flash", {}, output=None, wait_s=1.0, timeout=TO)
    assert err.value.code is ExecCode.ACTION_FAILED

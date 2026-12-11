"""Declared action runner: argv lists only, never a shell (DRV-10, INV-11, ADR-0007).

`DeclaredActions` runs the actions declared in `bench.yaml` and nothing else:
1. **Params** are checked again here (defence in depth; the policy engine already checked them):
   no unknown or missing params, each value fits its declaration (`param_problem`). File params
   must stay inside one of their `allowed_dirs` after resolving symlinks (`confine`), must exist
   if `must_exist`, must be regular files, and keep an allowed extension after resolving.
2. **argv** is built element by element. An element that is exactly `{name}` is replaced by the
   param value (file params by their resolved absolute path) or a built-in (`{python}`,
   `{data_dir}`, `{bench_dir}`); an optional param that was not given drops its element. An
   element with a placeholder *inside* it is refused. Values are never parsed, split or quoted:
   `; rm -rf /` stays one argv element.
3. **The executable** (argv[0]) must be listed literally in `allowed_executables`, and its
   resolved path must equal that entry's resolved path. `{python}` is `sys.executable`.
4. **The process** runs with `shell=False`, stdin closed, cwd = the bench directory, an
   environment of only the `env_allowlist` variables (plus `SYSTEMROOT` on Windows, which Python
   needs to start), in its own process group (POSIX) so a kill reaches its children.
5. **Bounds.** stdout+stderr go to the caller's output sink up to 1 MiB (the rest is counted and
   dropped); the last 2 KiB are kept as `output_tail` (device text). After the declared timeout
   the process group gets SIGTERM, then SIGKILL after 2 s (ACTION_TIMEOUT). `cancel_all` does the
   same for every running action (CANCELLED).

A refused action raises ACTION_FAILED with the reason; nothing is started.
"""

from __future__ import annotations

import collections
import io
import logging
import os
import shutil
import signal
import subprocess
import sys
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, cast

from benchwarden.clock import Clock, SystemClock
from benchwarden.config.bench import PLACEHOLDER_RE, Action, FileParam, param_problem
from benchwarden.core.artifacts import confine
from benchwarden.drivers.base import (
    ActionCapabilities,
    ActionState,
    ActionStatus,
    OutputSink,
    driver_error,
    unsupported,
)
from benchwarden.errors import ArtifactError, ExecCode, ExecutionError
from benchwarden.ids import IdFactory

log = logging.getLogger(__name__)

OUTPUT_CAP_BYTES = 1024 * 1024
TAIL_BYTES = 2048
KILL_GRACE_S = 2.0
_BUILTINS = ("python", "data_dir", "bench_dir")
_WINDOWS_ENV = ("SYSTEMROOT",)
_FILE_HINT = "Use a path inside one of the action's allowed_dirs, relative to the bench directory."


@dataclass(frozen=True, slots=True)
class PreparedAction:
    """Everything needed to start an action, after all checks passed."""

    name: str
    argv: tuple[str, ...]
    cwd: Path
    env: Mapping[str, str]
    timeout_s: float


class _Run:
    """One running (or finished) action process."""

    def __init__(
        self,
        action_id: str,
        prepared: PreparedAction,
        proc: subprocess.Popen[bytes],
        output: OutputSink | None,
        started: float,
        cap: int,
    ) -> None:
        self.action_id = action_id
        self.prepared = prepared
        self.proc = proc
        self.output = output
        self.started = started
        self.cap = cap
        self.ended: float | None = None
        self.state: ActionState = "running"
        self.exit_code: int | None = None
        self.bytes = 0
        self.truncated = False
        self.tail: collections.deque[bytes] = collections.deque()
        self.tail_len = 0
        self.done = threading.Event()
        self.lock = threading.Lock()
        self.reason: str | None = None  # "timeout" or "cancelled" once we decided to kill


class DeclaredActions:
    """The ActionRunner for the bench's declared actions (the `actions` pseudo-device)."""

    def __init__(
        self,
        actions: Mapping[str, Action],
        *,
        bench_dir: Path,
        data_dir: Path,
        ids: IdFactory | None = None,
        clock: Clock | None = None,
        environ: Mapping[str, str] | None = None,
        output_cap: int = OUTPUT_CAP_BYTES,
        kill_grace_s: float = KILL_GRACE_S,
    ) -> None:
        self._actions = dict(actions)
        self._bench_dir = bench_dir.resolve()
        self._data_dir = data_dir.resolve()
        self._ids = ids or IdFactory()
        self._clock: Clock = clock or SystemClock()
        self._environ = dict(os.environ if environ is None else environ)
        self._cap = output_cap
        self._grace = kill_grace_s
        self._runs: dict[str, _Run] = {}
        self._lock = threading.Lock()
        self._caps = ActionCapabilities(actions=tuple(sorted(self._actions)))

    @property
    def device_id(self) -> str:
        return "actions"

    @property
    def capabilities(self) -> ActionCapabilities:
        return self._caps

    def identity(self, *, timeout: float) -> str:
        raise unsupported("actions", "identity")

    # ------------------------------------------------------------------ preparation
    def _refuse(self, name: str, reason: str) -> ExecutionError:
        return driver_error(ExecCode.ACTION_FAILED, "actions", f"{name} was refused: {reason}")

    def _file_value(self, name: str, pname: str, spec: FileParam, value: str) -> str:
        pure = PurePosixPath(value)
        base = next(
            (
                d
                for d in spec.allowed_dirs
                if pure.parts[: len(PurePosixPath(d).parts)] == PurePosixPath(d).parts
            ),
            None,
        )
        if base is None:  # pragma: no cover - param_problem() checked the allowed dirs already
            raise self._refuse(name, f"param {pname}: {value!r} is not in an allowed directory.")
        rest = PurePosixPath(*pure.parts[len(PurePosixPath(base).parts) :]).as_posix()
        try:
            real = confine(self._bench_dir / base, rest, hint=_FILE_HINT)
        except ArtifactError as exc:
            raise self._refuse(name, f"param {pname}: {exc.message}") from None
        if real.exists() and not real.is_file():
            raise self._refuse(name, f"param {pname}: {value!r} is not a regular file.")
        if spec.must_exist and not real.is_file():
            raise self._refuse(name, f"param {pname}: {value!r} does not exist.")
        if spec.extensions and real.suffix not in spec.extensions:
            raise self._refuse(
                name, f"param {pname}: {value!r} resolves to a file without an allowed extension."
            )
        return str(real)

    def _values(self, name: str, action: Action, params: Mapping[str, Any]) -> dict[str, str]:
        unknown = sorted(set(params) - set(action.params))
        if unknown:
            raise self._refuse(name, f"unknown params {', '.join(unknown)}.")
        values: dict[str, str] = {}
        for pname, spec in action.params.items():
            if pname not in params:
                if spec.required:
                    raise self._refuse(name, f"param {pname} is required.")
                continue
            value = params[pname]
            problem = param_problem(spec, value)
            if problem is not None:
                raise self._refuse(name, f"param {pname}: {problem}")
            if isinstance(spec, FileParam):
                values[pname] = self._file_value(name, pname, spec, value)
            else:
                values[pname] = str(value)
        return values

    def _builtin(self, key: str) -> str:
        if key == "python":
            return sys.executable
        if key == "data_dir":
            return str(self._data_dir)
        return str(self._bench_dir)

    def _resolve_exe(self, text: str, env_path: str | None) -> Path | None:
        if text == "{python}":
            text = sys.executable
        candidate: str | None
        if os.sep in text or (os.altsep and os.altsep in text) or Path(text).is_absolute():
            path = Path(text)
            candidate = str(path if path.is_absolute() else self._bench_dir / path)
        else:
            candidate = shutil.which(text, path=env_path or "")  # only the child's own PATH
        if candidate is None or not Path(candidate).is_file():
            return None
        return Path(candidate).resolve()

    def prepare(self, name: str, params: Mapping[str, Any]) -> PreparedAction:
        """Check everything and build argv, cwd and env. No side effects; raises ACTION_FAILED."""
        action = self._actions.get(name)
        if action is None:
            raise self._refuse(name, "it is not a declared action.")
        values = self._values(name, action, params)
        argv: list[str] = []
        for element in action.argv:
            whole = PLACEHOLDER_RE.fullmatch(element)
            if whole is not None:
                key = whole.group(1)
                if key in values:
                    argv.append(values[key])
                elif key in _BUILTINS:
                    argv.append(self._builtin(key))
                elif key in action.params:
                    continue  # an optional param that was not given
                else:
                    raise self._refuse(name, f"argv uses an undeclared placeholder {{{key}}}.")
            elif PLACEHOLDER_RE.search(element):
                raise self._refuse(name, f"argv element {element!r} embeds a placeholder.")
            else:
                argv.append(element)
        literal = action.argv[0]
        if literal not in action.allowed_executables:
            raise self._refuse(name, f"{literal!r} is not in allowed_executables.")
        env = self._env(action)
        exe = self._resolve_exe(argv[0], env.get("PATH"))
        allowed = self._resolve_exe(literal, env.get("PATH"))
        if exe is None or allowed is None or exe != allowed:
            raise self._refuse(name, f"the executable {argv[0]!r} was not found or is not allowed.")
        if Path(exe).suffix.lower() in (".bat", ".cmd"):  # PATHEXT may resolve to one
            raise self._refuse(
                name, f"{exe!r} is a batch file; cmd.exe would parse the parameters (INV-11)."
            )
        return PreparedAction(name, tuple(argv), self._bench_dir, env, action.timeout.seconds)

    def check_executable(self, name: str) -> str | None:
        """Why a declared action's executable can't be used here, or None. Read-only (doctor)."""
        action = self._actions[name]
        literal = action.argv[0]
        if literal not in action.allowed_executables:
            return f"{literal!r} is not in allowed_executables"
        if self._resolve_exe(literal, self._env(action).get("PATH")) is None:
            return f"the executable {literal!r} was not found"
        return None

    def _env(self, action: Action) -> dict[str, str]:
        names = list(action.env_allowlist)
        if sys.platform == "win32":  # pragma: no cover - exercised by the Windows CI job
            names += [n for n in _WINDOWS_ENV if n not in names]
        return {n: self._environ[n] for n in names if n in self._environ}

    # ------------------------------------------------------------------ running
    def run(
        self,
        name: str,
        params: Mapping[str, Any],
        *,
        output: OutputSink | None,
        wait_s: float,
        timeout: float,
    ) -> ActionStatus:
        """Start a declared action and wait up to `wait_s` for it. Side effect: a subprocess."""
        prepared = self.prepare(name, params)
        action_id = self._ids.action()
        kwargs: dict[str, Any] = {}
        if sys.platform == "win32":  # pragma: no cover - exercised by the Windows CI job
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        try:
            # A declared argv list with shell=False (INV-11); S603 is waived for this module.
            proc = subprocess.Popen(
                list(prepared.argv),
                shell=False,
                cwd=prepared.cwd,
                env=dict(prepared.env),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                **kwargs,
            )
        except OSError as exc:
            raise driver_error(
                ExecCode.ACTION_FAILED, "actions", f"{name} could not be started ({exc})."
            ) from exc
        entry = _Run(action_id, prepared, proc, output, self._clock.monotonic(), self._cap)
        with self._lock:
            self._runs[action_id] = entry
        threading.Thread(target=self._pump, args=(entry,), daemon=True).start()
        threading.Thread(target=self._watch, args=(entry,), daemon=True).start()
        log.info("action %s (%s) started: pid %s", name, action_id, proc.pid)
        return self.wait(action_id, wait_s)

    def _pump(self, entry: _Run) -> None:
        stream = entry.proc.stdout
        if stream is None:  # pragma: no cover - stdout is always a pipe
            return
        reader = cast(io.BufferedReader, stream)
        for chunk in iter(lambda: reader.read1(8192), b""):
            with entry.lock:
                room = entry.cap - entry.bytes
                if room > 0 and entry.output is not None:
                    entry.output.write(chunk[:room])
                entry.truncated = entry.truncated or len(chunk) > room
                entry.bytes += len(chunk)
                entry.tail.append(chunk)
                entry.tail_len += len(chunk)
                while entry.tail_len - len(entry.tail[0]) >= TAIL_BYTES:
                    entry.tail_len -= len(entry.tail.popleft())
        stream.close()

    def _watch(self, entry: _Run) -> None:
        try:
            entry.proc.wait(timeout=entry.prepared.timeout_s)
        except subprocess.TimeoutExpired:
            with entry.lock:
                entry.reason = entry.reason or "timeout"
            self._kill(entry)
        code = entry.proc.wait()
        with entry.lock:
            entry.ended = self._clock.monotonic()
            entry.exit_code = code
            if entry.reason == "timeout":
                entry.state = "timeout"
            elif entry.reason == "cancelled":
                entry.state = "cancelled"
            else:
                entry.state = "completed" if code == 0 else "failed"
        if entry.output is not None:
            try:
                entry.output.close()
            except Exception:
                log.exception("action %s: closing the output sink failed", entry.action_id)
        entry.done.set()
        log.info("action %s %s (exit %s)", entry.action_id, entry.state, code)

    def _kill(self, entry: _Run) -> None:
        """SIGTERM the process group, then SIGKILL after the grace period."""
        proc = entry.proc
        if proc.poll() is not None:
            return
        try:
            if sys.platform == "win32":  # pragma: no cover - exercised by the Windows CI job
                # CTRL_BREAK reaches the whole new process group (CREATE_NEW_PROCESS_GROUP);
                # kill() then ends the action itself if it ignored the break.
                try:
                    proc.send_signal(signal.CTRL_BREAK_EVENT)
                    proc.wait(timeout=self._grace)
                except (OSError, subprocess.TimeoutExpired):
                    proc.kill()
            else:
                os.killpg(proc.pid, signal.SIGTERM)
                try:
                    proc.wait(timeout=self._grace)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def _status(self, entry: _Run) -> ActionStatus:
        with entry.lock:
            end = entry.ended if entry.ended is not None else self._clock.monotonic()
            tail = b"".join(entry.tail)[-TAIL_BYTES:]
            return ActionStatus(
                action_id=entry.action_id,
                name=entry.prepared.name,
                state=entry.state,
                exit_code=entry.exit_code,
                duration_ms=int((end - entry.started) * 1000),
                output_tail=tail.decode("utf-8", errors="replace"),
                output_bytes=entry.bytes,
                output_truncated=entry.truncated,
            )

    def _entry(self, action_id: str) -> _Run:
        with self._lock:
            entry = self._runs.get(action_id)
        if entry is None:
            raise driver_error(ExecCode.ACTION_FAILED, "actions", f"no action {action_id!r}.")
        return entry

    def status(self, action_id: str) -> ActionStatus:
        return self._status(self._entry(action_id))

    def wait(self, action_id: str, timeout_s: float) -> ActionStatus:
        """Wait up to timeout_s for the action to end; returns its status either way."""
        entry = self._entry(action_id)
        entry.done.wait(max(0.0, timeout_s))
        return self._status(entry)

    def running(self) -> int:
        with self._lock:
            return sum(1 for e in self._runs.values() if not e.done.is_set())

    def energizing(self) -> int:
        """Running actions declared with `energizes: true` (state key actions.energizing)."""
        with self._lock:
            return sum(
                1
                for e in self._runs.values()
                if not e.done.is_set() and self._actions[e.prepared.name].energizes
            )

    def cancel(self, action_id: str, *, timeout: float) -> ActionStatus:
        """Kill one running action (a run abort or shutdown) and wait up to `timeout` for it
        to end. Returns its status; an action that already ended is left as it is."""
        entry = self._entry(action_id)
        if not entry.done.is_set():
            with entry.lock:
                entry.reason = entry.reason or "cancelled"
            self._kill(entry)
            entry.done.wait(timeout)
        return self._status(entry)

    def cancel_all(self, *, timeout: float) -> int:
        """Kill every running action and wait (up to `timeout`) for them to end."""
        with self._lock:
            live = [e for e in self._runs.values() if not e.done.is_set()]
        for entry in live:
            with entry.lock:
                entry.reason = entry.reason or "cancelled"
            self._kill(entry)
        for entry in live:
            entry.done.wait(timeout)
        return len(live)

    def close(self) -> None:
        self.cancel_all(timeout=self._grace + 1.0)

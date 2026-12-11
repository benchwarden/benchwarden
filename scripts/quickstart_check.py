"""Run the README quickstart verbatim (DOC-1, NFR-USE-1 support) in a fresh virtual environment.

    uv build && uv run python scripts/quickstart_check.py dist/benchwarden-*.whl

The commands between `<!-- quickstart:begin -->` and `<!-- quickstart:end -->` in README.md are
executed in order as argv lists (no shell), in an empty work directory, with these substitutions:

- `pip install benchwarden` installs the given wheel into a new venv (the package is not on
  PyPI before the release);
- `benchwarden serve ...` runs in the background, as the README says;
- `claude mcp add ...` is checked (URL and header) but not run, and `claude` is replaced by an
  MCP client that asks for 24 V with the token from `token create` and expects the denial.

Prints each step with its duration and the total. Exit code 0 when everything matched.
"""

from __future__ import annotations

import json
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import venv
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BEGIN, END = "<!-- quickstart:begin -->", "<!-- quickstart:end -->"
TOKEN = re.compile(r"bwt_[0-9a-f]{8}_[A-Za-z0-9_-]+")
MCP_URL = "http://127.0.0.1:7341/mcp"
EXE = "benchwarden.exe" if sys.platform == "win32" else "benchwarden"

CLIENT = """
import sys, anyio, httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

async def main():
    headers = {"Authorization": "Bearer " + sys.argv[2]}
    async with httpx2.AsyncClient(headers=headers, timeout=60) as http:
        async with Client(streamable_http_client(sys.argv[1], http_client=http)) as c:
            r = await c.call_tool("psu_set", {"device": "psu1", "channel": "ch1",
                                              "voltage": 24.0, "current_limit": 1.0})
            print(r.content[0].text)
            assert r.is_error and "LIMIT_EXCEEDED" in r.content[0].text

anyio.run(main)
"""


def commands() -> list[str]:
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    block = text[text.index(BEGIN) + len(BEGIN) : text.index(END)]
    lines = []
    for raw in block.splitlines():
        line = raw.split("#", 1)[0].strip() if not raw.lstrip().startswith("```") else ""
        if line:
            lines.append(line)
    return lines


def main() -> int:
    if len(sys.argv) != 2:
        print("Usage: quickstart_check.py <wheel>", file=sys.stderr)
        return 2
    wheel = Path(sys.argv[1]).resolve()
    work = Path(tempfile.mkdtemp(prefix="bw-quickstart-"))
    env_dir = work / ".venv"
    bindir = env_dir / ("Scripts" if sys.platform == "win32" else "bin")
    python = bindir / ("python.exe" if sys.platform == "win32" else "python")
    cwd = work
    server: subprocess.Popen[bytes] | None = None
    token = ""
    t0 = time.monotonic()
    try:
        for line in commands():
            argv = shlex.split(line)
            started = time.monotonic()
            if argv[:3] == ["pip", "install", "benchwarden"]:
                install(env_dir, python, wheel, cwd)
            elif argv[0] == "cd":
                cwd = cwd / argv[1]
            elif argv[0] == "benchwarden" and argv[1] == "serve":
                log = (work / "serve.log").open("wb")
                server = subprocess.Popen(
                    [str(bindir / EXE), *argv[1:]], cwd=cwd, stdout=log, stderr=log
                )
                wait_for(cwd / ".benchwarden" / "run" / "server.json", server)
            elif argv[0] == "benchwarden":
                out = run([str(bindir / EXE), *argv[1:]], cwd)
                if argv[1:3] == ["token", "create"]:
                    found = TOKEN.search(out)
                    if found is None:
                        raise SystemExit(f"no token in the output of {line!r}")
                    token = found.group(0)
            elif argv[:3] == ["claude", "mcp", "add"]:
                if MCP_URL not in argv or "Authorization: Bearer <token>" not in argv:
                    raise SystemExit(f"unexpected claude mcp add line: {line!r}")
                print("  (checked, not run: needs Claude Code)")
            elif argv == ["claude"]:
                out = run([str(python), "-c", CLIENT, MCP_URL, token], cwd)
                print(f"  agent asks for 24 V → {out.strip()}")
            else:
                raise SystemExit(f"the quickstart has a step this check does not know: {line!r}")
            print(f"✔ {line}  ({time.monotonic() - started:.1f} s)")
    finally:
        if server is not None:
            server.terminate()
            server.wait(30)
    print(json.dumps({"quickstart_seconds": round(time.monotonic() - t0, 1)}))
    return 0


def install(env_dir: Path, python: Path, wheel: Path, cwd: Path) -> None:
    """A fresh venv with the wheel: with uv when it is there (fast), else venv + pip."""
    uv = shutil.which("uv")
    if uv is not None:
        run([uv, "venv", "--quiet", str(env_dir)], cwd)
        run([uv, "pip", "install", "--quiet", "--python", str(python), str(wheel)], cwd)
    else:
        venv.create(env_dir, with_pip=True)
        run([str(python), "-m", "pip", "install", "--quiet", str(wheel)], cwd)


def run(argv: list[str], cwd: Path) -> str:
    proc = subprocess.run(
        argv, cwd=cwd, capture_output=True, text=True, encoding="utf-8", check=False, timeout=600
    )
    if proc.returncode != 0:
        raise SystemExit(f"{argv[0]} failed ({proc.returncode}):\n{proc.stdout}\n{proc.stderr}")
    return proc.stdout


def wait_for(path: Path, server: subprocess.Popen[bytes]) -> None:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if server.poll() is not None:
            raise SystemExit("benchwarden serve exited at start (see serve.log)")
        if path.exists():
            return
        time.sleep(0.2)
    raise SystemExit("benchwarden serve did not start within 60 s")


if __name__ == "__main__":
    sys.exit(main())

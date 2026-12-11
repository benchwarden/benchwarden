"""Admin API client used by the CLI (ARCHITECTURE §13).

The endpoint comes from `<data_dir>/run/server.json` (written by `serve`), the token from
`--token` or `<data_dir>/secrets/admin.token`. Standard library only (urllib). Connections are
made to the loopback address the server wrote; for a loopback HTTPS endpoint the certificate is
not checked (the local OS user is trusted, ARCHITECTURE §16, and a LAN certificate never names
127.0.0.1). The token is sent only in the Authorization header and never printed.
"""

from __future__ import annotations

import json
import ssl
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

TIMEOUT_S = 60.0  # safe-state calls wait for the pass


class Unreachable(Exception):
    """No server, or it can't be reached (exit code 4)."""


@dataclass
class AdminError(Exception):
    """The server refused the request: HTTP status, reason code, sentence and hint."""

    status: int
    code: str
    message: str
    hint: str | None = None

    def __str__(self) -> str:
        return self.message


def server_info(data_dir: Path) -> dict[str, Any]:
    """The running server's `server.json`. Raises Unreachable if there is none."""
    path = data_dir / "run" / "server.json"
    try:
        info = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise Unreachable(f"No server is running on the data directory {data_dir}.") from None
    except (OSError, ValueError) as exc:
        raise Unreachable(f"{path} can't be read ({exc}).") from None
    if not isinstance(info, dict) or "admin_url" not in info:
        raise Unreachable(f"{path} does not name an admin endpoint.")
    return info


class AdminClient:
    """Thin JSON-over-HTTP calls to /admin."""

    def __init__(self, base_url: str, token: str, *, timeout: float = TIMEOUT_S) -> None:
        self._base = base_url.rstrip("/")
        self._token = token
        self._timeout = timeout
        parsed = urlparse(self._base)
        self._ssl: ssl.SSLContext | None = None
        if parsed.scheme == "https":
            ctx = ssl.create_default_context()
            if parsed.hostname in ("127.0.0.1", "localhost", "::1"):
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
            self._ssl = ctx

    @classmethod
    def for_data_dir(cls, data_dir: Path, token: str) -> AdminClient:
        return cls(str(server_info(data_dir)["admin_url"]), token)

    def request(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(  # noqa: S310 - the URL comes from server.json
            self._base + path,
            data=data,
            method=method,
            headers={"Authorization": f"Bearer {self._token}", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=self._timeout, context=self._ssl) as resp:  # noqa: S310
                return json.loads(resp.read() or b"null")
        except urllib.error.HTTPError as exc:
            try:
                payload = json.loads(exc.read() or b"{}")
            except ValueError:
                payload = {}
            raise AdminError(
                exc.code,
                str(payload.get("code") or exc.code),
                str(payload.get("error") or exc.reason),
                payload.get("hint"),
            ) from None
        except (urllib.error.URLError, OSError) as exc:
            raise Unreachable(f"The admin API at {self._base} can't be reached ({exc}).") from None

    # ------------------------------------------------------------------ operations
    def status(self) -> Any:
        return self.request("GET", "/status")

    def approvals(self, status: str | None = None) -> Any:
        return self.request("GET", "/approvals" + (f"?status={status}" if status else ""))

    def approval(self, approval_id: str) -> Any:
        return self.request("GET", f"/approvals/{approval_id}")

    def approve(self, approval_id: str, note: str | None = None) -> Any:
        return self.request("POST", f"/approvals/{approval_id}/approve", {"note": note})

    def deny(self, approval_id: str, note: str | None = None) -> Any:
        return self.request("POST", f"/approvals/{approval_id}/deny", {"note": note})

    def reset(self, force: bool = False) -> Any:
        return self.request("POST", "/reset", {"force": force})

    def safe_state(self, reason: str) -> Any:
        return self.request("POST", "/safe-state", {"reason": reason})

    def mode_set(self, mode: str) -> Any:
        return self.request("POST", "/mode", {"mode": mode})

    def policy_reload(self) -> Any:
        return self.request("POST", "/policy/reload", {})

    def lock_release(self) -> Any:
        return self.request("POST", "/lock/release", {})

    def tokens(self, include_revoked: bool = False) -> Any:
        return self.request("GET", "/tokens" + ("?all=1" if include_revoked else ""))

    def token_create(self, principal: str, label: str | None = None) -> Any:
        return self.request("POST", "/tokens", {"principal": principal, "label": label})

    def token_revoke(self, token_id: str) -> Any:
        return self.request("POST", f"/tokens/{token_id}/revoke", {})

    def runs(self, status: str | None = None) -> Any:
        return self.request("GET", "/runs" + (f"?status={status}" if status else ""))

    def run(self, run_id: str) -> Any:
        return self.request("GET", f"/runs/{run_id}")

    def abort_run(self, run_id: str, reason: str) -> Any:
        return self.request("POST", f"/runs/{run_id}/abort", {"reason": reason})

    def report(self, run_id: str) -> Any:
        return self.request("POST", f"/runs/{run_id}/report", {})

"""ArtifactStore: confined paths, sha256 and bounded reads of run artifacts (SEC-3, ADR-0015).

Artifact paths are relative to the data directory, `/`-separated, and must start with one of the
readable roots: `runs/` (run outputs) or `captures/` (interactive captures, e.g. `can_read` with
`save_artifact`). Everything else in the data directory (`secrets/`, `state.db`, `audit/`, ...) is
unreachable, so an agent can never read the admin token through `artifact_read`.

`confine()` is the one path check:
1. Lexically: non-empty, no NUL, no backslash, no `:` (drive letters, Windows streams), not
   absolute, no empty, `.` or `..` segments.
2. Physically: the path is resolved (following symlinks) and must stay inside the resolved root.
   A symlink that points outside the root is rejected; one that points inside is allowed.

Each path is confined to its own root (`<data_dir>/runs`), not the whole data directory, so a
symlink in `runs/` can't reach `secrets/` either.

Writes are atomic (temp file in the target directory, fsync, rename), never overwrite an
existing artifact, compute sha256 and size on the fly, and register the artifact in the store.
Reads are bounded (≤ 32 KiB per call) and paginated by offset; only regular files are read.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import mimetypes
import os
import secrets
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import BinaryIO

from benchwarden.clock import Clock
from benchwarden.core.store import ArtifactRow, Store
from benchwarden.errors import ArtifactError, ArtifactNotFound
from benchwarden.private_fs import make_private_dir

READABLE_ROOTS = ("runs", "captures")
MAX_READ_BYTES = 32 * 1024
DEFAULT_READ_BYTES = 16 * 1024
MAX_PAGE = 200
_HINT = "Use a relative path such as runs/<run_id>/artifacts/trace.asc."


def confine(root: Path, rel: str, *, hint: str = _HINT) -> Path:
    """Resolve `rel` inside `root`, rejecting anything that could leave it.

    `root` itself may be a symlink (the user's choice); the result is confined to its resolved
    target. Also used for declared-action file params (drivers/actions.py). Side effects: none
    (the filesystem is only inspected). Raises ArtifactError with `hint`.
    """
    parts = _check_spelling(rel, hint)
    real_root = root.resolve()
    resolved = real_root.joinpath(*parts).resolve()
    if not resolved.is_relative_to(real_root):
        raise ArtifactError(
            f"path {rel!r} leads outside {root.name}/ (through a symlink).", hint=hint
        )
    return resolved


def _check_spelling(rel: str, hint: str = _HINT) -> tuple[str, ...]:
    if not rel:
        raise ArtifactError("the path is empty.", hint=hint)
    if "\x00" in rel or "\\" in rel or ":" in rel:
        raise ArtifactError(
            f"path {rel!r} contains a character that is not allowed (NUL, backslash or colon).",
            hint=hint,
        )
    if rel.startswith("/"):
        raise ArtifactError(f"path {rel!r} is absolute; paths here are relative.", hint=hint)
    parts = tuple(rel.split("/"))
    if any(p in ("", ".", "..") for p in parts):
        raise ArtifactError(f"path {rel!r} has an empty, '.' or '..' segment.", hint=hint)
    return parts


@dataclass(frozen=True, slots=True)
class Chunk:
    """One bounded read: `data` from `offset`; `next_offset` is None at end of file."""

    data: bytes
    offset: int
    size: int
    eof: bool

    @property
    def next_offset(self) -> int | None:
        return None if self.eof else self.offset + len(self.data)


@dataclass(frozen=True, slots=True)
class Page:
    items: tuple[ArtifactRow, ...]
    next_cursor: str | None


class ArtifactWriter:
    """Streaming writer handed out by `ArtifactStore.open_write`; hashes as it writes."""

    def __init__(self, fh: BinaryIO) -> None:
        self._fh = fh
        self._sha = hashlib.sha256()
        self.size = 0

    def write(self, data: bytes) -> int:
        self._fh.write(data)
        self._sha.update(data)
        self.size += len(data)
        return len(data)

    @property
    def sha256(self) -> str:
        return self._sha.hexdigest()


def _split(rel: str) -> tuple[str, str]:
    """(root name, rest) of an artifact path, checking the root is a readable one."""
    _check_spelling(rel)
    head, _, rest = rel.partition("/")
    if head not in READABLE_ROOTS or not rest:
        roots = ", ".join(f"{r}/" for r in READABLE_ROOTS)
        raise ArtifactError(
            f"path {rel!r} is not under an artifact directory ({roots}).", hint=_HINT
        )
    return head, rest


def _encode_cursor(row: ArtifactRow) -> str:
    raw = json.dumps([row.created_at.isoformat(), row.path]).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _decode_cursor(cursor: str) -> tuple[datetime, str]:
    try:
        created, path = json.loads(base64.urlsafe_b64decode(cursor.encode("ascii")))
        return datetime.fromisoformat(created), str(path)
    except (ValueError, TypeError, UnicodeError, binascii.Error):
        raise ArtifactError("the cursor is not valid; pass a next_cursor from a listing.") from None


class ArtifactStore:
    """Artifacts under `<data_dir>/runs` and `<data_dir>/captures`, indexed in the store."""

    def __init__(self, data_dir: Path, store: Store, clock: Clock) -> None:
        self._data_dir = data_dir
        self._store = store
        self._clock = clock

    def resolve(self, rel: str) -> Path:
        """The real path of an artifact path. Raises ArtifactError if it is not allowed."""
        head, rest = _split(rel)
        return confine(self._data_dir / head, rest)

    # ------------------------------------------------------------------ writing
    @contextmanager
    def open_write(
        self, rel: str, *, media_type: str | None = None, run_id: str | None = None
    ) -> Iterator[ArtifactWriter]:
        """Write a new artifact as a stream; it appears (and is registered) only on success.

        Side effects: creates directories, writes a temp file, renames it into place and adds a
        row to the store. Raises ArtifactError if the path is not allowed or already exists.
        """
        head, _ = _split(rel)
        make_private_dir(self._data_dir / head)
        target = self.resolve(rel)
        if target.exists():
            raise ArtifactError(f"artifact {rel!r} already exists; artifacts are never replaced.")
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.{secrets.token_hex(4)}.tmp")
        with tmp.open("xb") as fh:
            writer = ArtifactWriter(fh)
            try:
                yield writer
                fh.flush()
                os.fsync(fh.fileno())
            except BaseException:
                fh.close()
                tmp.unlink(missing_ok=True)
                raise
        tmp.replace(target)
        row = ArtifactRow(
            path=rel,
            size=writer.size,
            sha256=writer.sha256,
            media_type=media_type or _guess(rel),
            created_at=self._clock.now_utc(),
            run_id=run_id,
        )
        self._store.add_artifact(row)

    def write(
        self, rel: str, data: bytes, *, media_type: str | None = None, run_id: str | None = None
    ) -> ArtifactRow:
        """Write a whole artifact at once; returns its stored row (size, sha256, ...)."""
        with self.open_write(rel, media_type=media_type, run_id=run_id) as out:
            out.write(data)
        row = self._store.get_artifact(rel)
        if row is None:  # pragma: no cover - open_write registered it just now
            raise ArtifactNotFound(f"artifact {rel!r} was not registered.")
        return row

    def write_replacing(
        self, rel: str, data: bytes, *, media_type: str | None = None, run_id: str | None = None
    ) -> ArtifactRow:
        """Write (or atomically replace) a generated artifact such as a run report."""
        _split(rel)
        target = self.resolve(rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.{secrets.token_hex(4)}.tmp")
        with tmp.open("xb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        tmp.replace(target)
        row = ArtifactRow(
            path=rel,
            size=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
            media_type=media_type or _guess(rel),
            created_at=self._clock.now_utc(),
            run_id=run_id,
        )
        self._store.put_artifact(row)
        return row

    def ensure_dir(self, rel: str) -> None:
        """Create an artifact directory (confined like any artifact path)."""
        head, _ = _split(rel)
        make_private_dir(self._data_dir / head)
        self.resolve(rel).mkdir(parents=True, exist_ok=True)

    def adopt(
        self, rel: str, *, media_type: str | None = None, run_id: str | None = None
    ) -> ArtifactRow:
        """Register a file that was written in place (e.g. a CAN trace a driver wrote): its
        sha256 and size are computed now. Raises ArtifactError/ArtifactNotFound."""
        path = self.resolve(rel)
        if not path.is_file():
            raise ArtifactNotFound(f"artifact {rel!r} does not exist.")
        row = ArtifactRow(
            path=rel,
            size=path.stat().st_size,
            sha256=self.sha256(rel),
            media_type=media_type or _guess(rel),
            created_at=self._clock.now_utc(),
            run_id=run_id,
        )
        self._store.add_artifact(row)
        return row

    # ------------------------------------------------------------------ reading
    def read(self, rel: str, *, offset: int = 0, length: int = DEFAULT_READ_BYTES) -> Chunk:
        """Read up to `length` (≤ 32 KiB) bytes at `offset` of a regular file. No side effects."""
        if not 1 <= length <= MAX_READ_BYTES:
            raise ArtifactError(f"length must be between 1 and {MAX_READ_BYTES} bytes.")
        if offset < 0:
            raise ArtifactError("offset must not be negative.")
        path = self.resolve(rel)
        try:
            # stat before open: opening a FIFO would block, and Windows can't open directories.
            info = path.stat()
            if not stat.S_ISREG(info.st_mode):
                raise ArtifactError(f"path {rel!r} is not a regular file.")
            with path.open("rb") as fh:
                fh.seek(offset)
                data = fh.read(length)
        except FileNotFoundError:
            raise ArtifactNotFound(f"artifact {rel!r} does not exist.") from None
        return Chunk(data, offset, info.st_size, offset + len(data) >= info.st_size)

    def sha256(self, rel: str) -> str:
        """sha256 hex of an artifact file's current content (for verifying the stored hash)."""
        digest = hashlib.sha256()
        offset = 0
        while True:
            chunk = self.read(rel, offset=offset, length=MAX_READ_BYTES)
            digest.update(chunk.data)
            if chunk.next_offset is None:
                return digest.hexdigest()
            offset = chunk.next_offset

    def info(self, rel: str) -> ArtifactRow | None:
        _split(rel)
        return self._store.get_artifact(rel)

    def list(
        self, *, run_id: str | None = None, cursor: str | None = None, limit: int = 50
    ) -> Page:
        """Registered artifacts in creation order, `limit` (≤ 200) per page."""
        if not 1 <= limit <= MAX_PAGE:
            raise ArtifactError(f"limit must be between 1 and {MAX_PAGE}.")
        after = _decode_cursor(cursor) if cursor is not None else None
        rows = self._store.list_artifacts(run_id=run_id, after=after, limit=limit + 1)
        items = tuple(rows[:limit])
        more = len(rows) > limit
        return Page(items, _encode_cursor(items[-1]) if more else None)


def _guess(rel: str) -> str:
    name = PurePosixPath(rel).name
    if name.endswith((".asc", ".log", ".txt")):
        return "text/plain"
    guessed, _ = mimetypes.guess_type(name, strict=False)
    return guessed or "application/octet-stream"

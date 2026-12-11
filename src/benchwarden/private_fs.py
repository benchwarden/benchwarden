"""Owner-only files and directories for the data directory (SEC-2, POSIX).

The data directory holds the audit log, the state database, secrets and run data. On POSIX it
and its subdirectories are created (or tightened to) 0700 and its files 0600, so other local
users can read none of it. Windows has no POSIX modes; there the calls create the paths
normally and the user profile's ACLs apply. Tightening is best effort: a mode that can't be
changed (a directory owned by someone else, a filesystem without modes) is logged, not fatal.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import BinaryIO

log = logging.getLogger(__name__)

DIR_MODE = 0o700
FILE_MODE = 0o600
_POSIX = os.name == "posix"


def make_private_dir(path: Path) -> None:
    """Create `path` (and missing parents) and, on POSIX, set it to 0700. Side effects: mkdir,
    chmod. Raises OSError only if the directory can't be created."""
    path.mkdir(parents=True, exist_ok=True, mode=DIR_MODE)
    if _POSIX:
        try:
            if path.stat().st_mode & 0o777 != DIR_MODE:
                path.chmod(DIR_MODE)
        except OSError as exc:
            log.warning("could not make %s private (mode 0700): %s", path, exc)


def open_private_append(path: Path) -> BinaryIO:
    """Open `path` for binary append, creating it with mode 0600 (an existing file written by
    an older version is tightened to 0600 on POSIX). Side effects: may create or chmod it."""
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags, FILE_MODE)
    try:
        if _POSIX and os.fstat(fd).st_mode & 0o777 != FILE_MODE:
            try:
                os.fchmod(fd, FILE_MODE)
            except OSError as exc:
                log.warning("could not make %s private (mode 0600): %s", path, exc)
        return os.fdopen(fd, "ab")
    except BaseException:
        os.close(fd)
        raise


def write_private_text(path: Path, text: str) -> None:
    """Replace `path` atomically with `text`, as a 0600 file. Side effects: writes a sibling
    `.tmp` file and renames it over `path`."""
    tmp = path.with_suffix(path.suffix + ".tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0)
    fd = os.open(tmp, flags, FILE_MODE)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    if _POSIX:
        tmp.chmod(FILE_MODE)  # an existing .tmp keeps its old mode under O_CREAT
    tmp.replace(path)

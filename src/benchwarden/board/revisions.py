"""Board revisions: one set of documents, and one test basis, per revision of a board.

A board folder holds its revisions in `revisions/<label>/`, each with its own `docs/` and
optionally its own `datasheets/` (else the board's `datasheets/` is used). Labels sort naturally
(`rev-2` before `rev-10`); the last one is the latest. A board without `revisions/` (the layout
before revisions) has one implicit revision, labelled with the board folder's name, made of the
root `docs/` and `datasheets/`.

Each revision keeps the test basis the model extracted from its documents in
`<revision dir>/test-basis.json`, with the SHA-256 of those documents and the source of the
basis: "fake" for the canned model, else the model id. A new validation of the same documents
by the same source reuses it instead of asking the model again; a canned basis never feeds a
real run and the other way round. The revision directory of an implicit revision is the board
folder itself.

A revision directory may also hold `simulator.json`, `{"sensor_node_variant": "rev-c"}`: the
variant of the simulated SN-B board the revision is validated on (drivers/sim/sensor_node.py).
The console and `benchwarden board run` switch a simulated bench to it before the run; real
hardware ignores it. Without the file the bench is left as it is.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from benchwarden.board.documents import Document, DocumentError, load_folders
from benchwarden.board.models import TestBasis
from benchwarden.config.bench import SENSOR_NODE_VARIANTS

log = logging.getLogger(__name__)

REVISIONS = "revisions"
BASIS_FILE = "test-basis.json"
SIMULATOR_FILE = "simulator.json"
SIMULATOR_KEY = "sensor_node_variant"


class RevisionError(DocumentError):
    """The revision label is not valid or the board has no such revision."""


@dataclass(frozen=True)
class Revision:
    label: str
    docs_dir: Path
    datasheets_dir: Path
    implicit: bool


def check_label(label: str) -> str:
    """Return `label` if it can name a revision folder. Raises RevisionError."""
    if not label or "/" in label or "\\" in label or ".." in label or "\0" in label:
        raise RevisionError(f"{label!r} is not a revision label.")
    return label


def _natural(label: str) -> tuple[list[Any], str]:
    # the odd parts are the digit runs (`\d` only matches decimal digits, which int() reads)
    parts = re.split(r"(\d+)", label)
    return [int(p) if i % 2 else p.lower() for i, p in enumerate(parts)], label


def _is_label(name: str) -> bool:
    if name.startswith("."):
        return False
    try:
        check_label(name)
    except RevisionError:
        return False
    return True


def list_revisions(board_dir: Path) -> list[Revision]:
    """The board's revisions, oldest first. Without `revisions/*`: one implicit revision."""
    root = board_dir / REVISIONS
    labels = (
        sorted(
            (p.name for p in root.iterdir() if p.is_dir() and _is_label(p.name)),
            key=_natural,
        )
        if root.is_dir()
        else []
    )
    if not labels:
        return [
            Revision(board_dir.name, board_dir / "docs", board_dir / "datasheets", implicit=True)
        ]
    out = []
    for label in labels:
        rev_dir = root / label
        own = rev_dir / "datasheets"
        out.append(
            Revision(
                label,
                rev_dir / "docs",
                own if own.is_dir() else board_dir / "datasheets",
                implicit=False,
            )
        )
    return out


def find_revision(board_dir: Path, label: str | None) -> Revision:
    """The revision called `label`, or the latest for None. Raises RevisionError."""
    revisions = list_revisions(board_dir)
    if label is None:
        return revisions[-1]
    for rev in revisions:  # a listed label is a folder name; the implicit one may hold ".."
        if rev.label == label and label not in (".", ".."):
            return rev
    check_label(label)
    known = ", ".join(r.label for r in revisions)
    raise RevisionError(f"The board has no revision {label!r} (revisions: {known}).")


def revision_dir(rev: Revision) -> Path:
    """Where the revision's own files live: `<board>/revisions/<label>/`, or the board folder
    for an implicit revision."""
    return rev.docs_dir.parent


def load_documents(rev: Revision) -> list[Document]:
    """The revision's documents for the model. Raises DocumentError."""
    return load_folders({"docs": rev.docs_dir, "datasheets": rev.datasheets_dir})


def docs_digest(rev: Revision) -> str:
    """SHA-256 over the relative path and bytes of every file in the revision's documents."""
    h = hashlib.sha256()
    for kind, base in (("docs", rev.docs_dir), ("datasheets", rev.datasheets_dir)):
        if not base.is_dir():
            continue
        for path in sorted(p for p in base.rglob("*") if p.is_file()):
            data = path.read_bytes()
            name = f"{kind}/{path.relative_to(base).as_posix()}".encode()
            h.update(len(name).to_bytes(8, "big") + name)
            h.update(len(data).to_bytes(8, "big") + data)
    return h.hexdigest()


def load_basis(
    rev: Revision, *, source: str | None = None, digest: str | None = None
) -> TestBasis | None:
    """The stored test basis, if it was extracted from the revision's current documents
    (`digest`, else hashed now) by `source` ("fake" or the model id). A basis is only reused
    with its source; `source=None` returns it whatever its source, for display only."""
    path = revision_dir(rev) / BASIS_FILE
    try:
        stored = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(stored, dict):
            return None
        if source is not None and stored.get("source") != source:
            return None
        if stored.get("docs_sha256") != (digest if digest is not None else docs_digest(rev)):
            return None
        basis = TestBasis.model_validate(stored.get("basis"))
    except (OSError, ValueError, ValidationError):
        return None
    if basis.repeated_criterion_ids():  # refused: a new extraction replaces it
        log.warning("%s repeats criterion ids; it is not reused", path)
        return None
    return basis


def store_basis(rev: Revision, basis: TestBasis, *, source: str, digest: str | None = None) -> None:
    """Keep the test basis next to the revision's documents, with the digest of the documents
    it was extracted from (hashed before they were read, so a later edit only makes the next
    run extract again) and its source. Raises OSError."""
    path = revision_dir(rev) / BASIS_FILE
    data = {
        "docs_sha256": digest if digest is not None else docs_digest(rev),
        "source": source,
        "basis": basis.model_dump(mode="json"),
    }
    tmp = path.with_name(f".{BASIS_FILE}.tmp")
    try:
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        tmp.replace(path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def simulator_name(rev: Revision) -> str:
    """The revision's simulator.json as the board folder names it (for messages)."""
    return SIMULATOR_FILE if rev.implicit else f"{REVISIONS}/{rev.label}/{SIMULATOR_FILE}"


def read_simulator(rev: Revision) -> str | None:
    """The simulated sensor node variant the revision declares in simulator.json, or None
    without the file. Raises RevisionError for anything but `{"sensor_node_variant": <known
    variant>}`."""
    path = revision_dir(rev) / SIMULATOR_FILE
    if not path.is_file():
        return None
    where = simulator_name(rev)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RevisionError(f"{where} can't be read as JSON ({exc}).") from None
    variant = data.get(SIMULATOR_KEY) if isinstance(data, dict) else None
    if (
        not isinstance(data, dict)
        or set(data) != {SIMULATOR_KEY}
        or variant not in SENSOR_NODE_VARIANTS
    ):
        raise RevisionError(
            f'{where} must be {{"{SIMULATOR_KEY}": ...}} with one of '
            f"{', '.join(SENSOR_NODE_VARIANTS)}, and nothing else."
        )
    return str(variant)


def job_revision(job: Mapping[str, Any], board_dir: Path) -> str:
    """The revision a job record validated: its `revision`, else (a record written before
    revisions) the implicit revision's label."""
    label = job.get("revision")
    return label if isinstance(label, str) and label else board_dir.name


__all__ = [
    "BASIS_FILE",
    "REVISIONS",
    "SIMULATOR_FILE",
    "Revision",
    "RevisionError",
    "check_label",
    "docs_digest",
    "find_revision",
    "job_revision",
    "list_revisions",
    "load_basis",
    "load_documents",
    "read_simulator",
    "revision_dir",
    "simulator_name",
    "store_basis",
]

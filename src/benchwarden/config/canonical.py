"""Canonical JSON and document hashes.

The canonical form is the one the audit chain uses (ARCHITECTURE §9):
`json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)`. Floats are written
via `repr`, so they round-trip. Document hashes (CFG-7) are the sha256 of the canonical JSON of a
model dumped after defaults are applied, so formatting, comments and key order don't matter.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from pydantic import BaseModel


def canonical_json(obj: Any) -> str:
    """Serialize JSON-compatible data canonically. Raise ValueError for NaN/infinity."""
    try:
        return json.dumps(
            obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        )
    except ValueError as exc:
        raise ValueError(f"canonical JSON allows only finite numbers: {exc}") from None


def sha256_hex(text: str) -> str:
    """Return "sha256:<hex digest>" of the UTF-8 encoding of `text`."""
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def model_canonical_data(model: BaseModel) -> Any:
    """The JSON form of a model (after defaults, with aliases) that hashes are computed over."""
    return model.model_dump(mode="json", by_alias=True)


def document_hash(model: BaseModel) -> str:
    """Canonical hash of a configuration document: "sha256:<hex>"."""
    return sha256_hex(canonical_json(model_canonical_data(model)))

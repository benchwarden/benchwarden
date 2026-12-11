"""Canonical JSON: the byte-identical output rule (ENGINE_SPEC §6, RT-ENG-7).

Sorted keys, compact separators, UTF-8 text, one final newline. NaN and Infinity are refused,
because JavaScript's `JSON.parse` rejects them and they are never a valid measurement.
"""

from __future__ import annotations

import json
import math
from typing import Any


def dumps(value: Any) -> str:
    """`value` as canonical JSON text. Raises ValueError for NaN or Infinity."""
    return (
        json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        )
        + "\n"
    )


def num(value: float) -> float | int:
    """A measurement for JSON: an int stays an int, a float is rounded to 6 decimals.
    Raises ValueError for NaN or Infinity."""
    if isinstance(value, int):
        return value
    if not math.isfinite(value):
        raise ValueError("A measurement must be a finite number.")
    out = round(value, 6)
    return 0.0 if out == 0 else out  # no "-0.0"

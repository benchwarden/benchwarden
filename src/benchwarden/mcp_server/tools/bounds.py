"""Size caps on every tool argument (SEC-4): agent strings never grow the audit or the output.

Every id, path, duration, cursor and free-text argument of a tool has a `max_length`, and the
free-form `params` objects of `policy_check` and `action_run` are bounded in keys, nesting,
string length, list length and total size, and may carry only finite numbers. An argument over
a cap is rejected by the SDK as invalid arguments before the tool runs, so nothing of it reaches
the services or the audit. The caps are far above any legitimate value: bench ids are at most
32 characters (`config.types.Identifier`), runtime ids about a dozen.
"""

from __future__ import annotations

import json
import math
from typing import Annotated, Any

from pydantic import AfterValidator, Field

MAX_ID_LENGTH = 128
MAX_PATH_LENGTH = 1024
MAX_DURATION_LENGTH = 64
MAX_CURSOR_LENGTH = 2048
MAX_PARAM_KEYS = 32
MAX_PARAM_DEPTH = 4
MAX_PARAM_STRING = 4096
MAX_PARAM_LIST = 512
MAX_PARAMS_BYTES = 16384
MAX_ID_LIST = 256

IdStr = Annotated[str, Field(max_length=MAX_ID_LENGTH)]
PathStr = Annotated[str, Field(max_length=MAX_PATH_LENGTH)]
DurationStr = Annotated[str, Field(max_length=MAX_DURATION_LENGTH)]
CursorStr = Annotated[str, Field(max_length=MAX_CURSOR_LENGTH)]
Finite = Annotated[float, Field(allow_inf_nan=False)]


def _check_value(value: Any, depth: int) -> None:
    if depth > MAX_PARAM_DEPTH:
        raise ValueError(f"params may be nested at most {MAX_PARAM_DEPTH} levels deep")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("params may contain only finite numbers (no NaN or infinity)")
    if isinstance(value, str) and len(value) > MAX_PARAM_STRING:
        raise ValueError(f"a params string may have at most {MAX_PARAM_STRING} characters")
    if isinstance(value, list):
        if len(value) > MAX_PARAM_LIST:
            raise ValueError(f"a params list may have at most {MAX_PARAM_LIST} items")
        for item in value:
            _check_value(item, depth + 1)
    if isinstance(value, dict):
        if len(value) > MAX_PARAM_KEYS:
            raise ValueError(f"a params object may have at most {MAX_PARAM_KEYS} keys")
        for key, item in value.items():
            if len(str(key)) > MAX_ID_LENGTH:
                raise ValueError(f"a params key may have at most {MAX_ID_LENGTH} characters")
            _check_value(item, depth + 1)


def _bounded_params(value: dict[str, Any]) -> dict[str, Any]:
    """Reject params that are too big, too deep or not finite. Pure: no side effects."""
    _check_value(value, 1)
    if len(json.dumps(value, ensure_ascii=False).encode("utf-8")) > MAX_PARAMS_BYTES:
        raise ValueError(f"params may be at most {MAX_PARAMS_BYTES} bytes as JSON")
    return value


Params = Annotated[
    dict[IdStr, Any],
    Field(max_length=MAX_PARAM_KEYS),
    AfterValidator(_bounded_params),
]

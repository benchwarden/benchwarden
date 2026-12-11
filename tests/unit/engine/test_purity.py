"""RT-ENG-1 and RT-ENG-7 (T-ENG-imports, T-ENG-canonical): the engine imports only the
standard library and `benchwarden.analysis`; canonical JSON is exact."""

from __future__ import annotations

import json
import math
import subprocess
import sys

import pytest

from benchwarden.engine.canonical import dumps, num


def _top_level_modules(imports: str) -> set[str]:
    code = f"import sys, json; {imports}print(json.dumps([m.split('.')[0] for m in sys.modules]))"
    out = subprocess.run(  # noqa: S603  (a fixed argv: this interpreter)
        [sys.executable, "-I", "-c", code], check=True, capture_output=True, text=True
    )
    return set(json.loads(out.stdout))


def test_importing_the_engine_loads_no_third_party_module() -> None:
    top = _top_level_modules("import benchwarden.engine; ")
    # What the interpreter loads before any import (site .pth hooks such as pywin32's on
    # Windows, or _virtualenv) is not the engine's doing.
    startup = _top_level_modules("")
    third_party = top - startup - set(sys.stdlib_module_names) - {"benchwarden"}
    assert not third_party, f"the engine pulled in {sorted(third_party)}"
    assert "can" not in top and "numpy" not in top and "cantools" not in top


def test_dumps_is_canonical() -> None:
    assert dumps({"b": 1, "a": [2, {"d": 1, "c": "ü"}]}) == '{"a":[2,{"c":"ü","d":1}],"b":1}\n'
    with pytest.raises(ValueError):
        dumps({"x": math.nan})


def test_num() -> None:
    assert num(3) == 3 and isinstance(num(3), int)
    assert num(0.1 + 0.2) == 0.3
    assert str(num(-0.0000001)) == "0.0"
    with pytest.raises(ValueError):
        num(math.inf)

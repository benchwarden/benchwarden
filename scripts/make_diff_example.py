"""Write the example release-diff report from the synthetic fixtures into docs/examples/.

    uv run python scripts/make_diff_example.py

The passing run is the clean synthetic bus; the failing run is the same bus where the
EngineECU goes silent at 1.0 s (EngineData and FdData stop for 400 ms). Synthetic data only.
"""

from __future__ import annotations

import importlib.util
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "docs" / "examples" / "release-diff"


def main() -> int:
    spec = importlib.util.spec_from_file_location(
        "gen", ROOT / "tests" / "fixtures" / "engine" / "generate.py"
    )
    if spec is None or spec.loader is None:
        return 1
    gen = importlib.util.module_from_spec(spec)
    sys.modules["gen"] = gen
    spec.loader.exec_module(gen)
    from benchwarden.engine import to_asc_bytes, write_blf
    from benchwarden.engine.diff import diff_files, write_diff
    from benchwarden.engine.report import render_html

    with tempfile.TemporaryDirectory() as d:
        a, b = Path(d) / "pass.blf", Path(d) / "fail.asc"
        with a.open("wb") as fh:
            write_blf(gen.scenario(), fh)
        b.write_bytes(
            to_asc_bytes(
                gen.scenario(gen.Faults(dropouts=((0x100, 1.0, 1.4), (0x300, 1.0, 1.4))), seed=2)
            )
        )
        result = diff_files(a, b, [gen.BUS_DBC, gen.J1939_DBC])
        if OUT.exists():
            shutil.rmtree(OUT)
        OUT.mkdir(parents=True)
        write_diff(result, OUT, a, b)
        (OUT / "report.html").write_text(render_html(result, "en"), encoding="utf-8")
        (OUT / "report.de.html").write_text(render_html(result, "de"), encoding="utf-8")
    print(f"wrote {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

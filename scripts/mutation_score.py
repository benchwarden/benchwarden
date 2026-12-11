"""Print the mutation score of a mutmut run (POL-16, informational).

    uv run python scripts/mutation_score.py mutants/mutmut-cicd-stats.json

The score is killed / (killed + survived + timeout + suspicious); mutants without tests are
reported separately. The target is 85 %. The exit code is 0 either way (the job is
informational); a missing or unreadable stats file is exit code 1.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

TARGET = 85.0


def main() -> int:
    path = Path(sys.argv[1] if len(sys.argv) > 1 else "mutants/mutmut-cicd-stats.json")
    try:
        stats = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"No mutmut stats at {path} ({exc}).", file=sys.stderr)
        return 1
    killed = int(stats.get("killed", 0))
    judged = killed + sum(int(stats.get(k, 0)) for k in ("survived", "timeout", "suspicious"))
    score = 100.0 * killed / judged if judged else 0.0
    verdict = "meets" if score >= TARGET else "is below"
    print(f"mutation score {score:.1f} % ({killed}/{judged} killed) {verdict} the {TARGET:g} %")
    print(f"not covered by tests: {stats.get('no_tests', 0)}; skipped: {stats.get('skipped', 0)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

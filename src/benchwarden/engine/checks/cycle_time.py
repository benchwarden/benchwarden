"""RT-CHK-1: cycle time against the DBC's `GenMsgCycleTime` (ENGINE_SPEC §8).

For a message with period P and a gap g between consecutive frames: early g < P·(1 - tol),
late P·(1 + tol) < g < k·P, timeout g ≥ k·P (also from the last frame to the trace end);
missing: a cyclic DBC message that never appears. One finding per message and rule.
"""

from __future__ import annotations

import itertools

from benchwarden.engine.checks.config import CheckConfig
from benchwarden.engine.model import Finding, Json, Subject, id_text
from benchwarden.engine.timeline import Timeline


def _ms(ns: int) -> str:
    return f"{ns / 1e6:.1f} ms"


def check_cycle_time(tl: Timeline, config: CheckConfig) -> list[Finding]:
    out: list[Finding] = []
    seen: set[int] = set()
    end = tl.meta.last_ts_ns
    for key in tl.ordered_keys():
        info = tl.infos.get(key)
        if info is None or not tl.keys[key].ns:
            continue  # unknown, or only remote frames (requests): not a transmission
        seen.add(id(info))
        if not info.cycle_time_ms:
            continue
        period = round(info.cycle_time_ms * 1_000_000)
        early_limit = period * (1 - config.cycle_tolerance)
        late_limit = period * (1 + config.cycle_tolerance)
        timeout_limit = period * config.timeout_cycles
        ns = tl.keys[key].ns
        subject = Subject(key[0], key[1], key[2], info.name)
        name = subject.name()
        early: list[tuple[int, int]] = []
        late: list[tuple[int, int]] = []
        timeouts: list[tuple[int, int]] = []
        for a, b in itertools.pairwise(ns):
            g = b - a
            if g >= timeout_limit:
                timeouts.append((a, b))
            elif g > late_limit:
                late.append((a, b))
            elif g < early_limit:
                early.append((a, b))
        to_end = end is not None and end - ns[-1] >= timeout_limit
        if to_end and end is not None:
            timeouts.append((ns[-1], end))
        base: dict[str, Json] = {"expected_ns": period, "period_source": "dbc"}
        if timeouts:
            a, b = timeouts[0]
            worst = max(y - x for x, y in timeouts)
            n = len(timeouts)
            out.append(
                Finding(
                    "cycle_time.timeout",
                    "error",
                    f"{name} timed out {n} time{'s' if n != 1 else ''}: no frame for "
                    f"{_ms(b - a)} from {a / 1e9:.3f} s, expected every {_ms(period)}.",
                    subject,
                    a,
                    b,
                    {
                        **base,
                        "count": n,
                        "first_gap_ns": b - a,
                        "worst_gap_ns": worst,
                        "silent_to_end": to_end and len(timeouts) == 1,
                        "timeout_cycles": config.timeout_cycles,
                    },
                )
            )
        for rule, items, word, pick in (
            ("cycle_time.late", late, "late", max),
            ("cycle_time.early", early, "early", min),
        ):
            if not items:
                continue
            a, b = items[0]
            worst = pick(y - x for x, y in items)
            n = len(items)
            out.append(
                Finding(
                    rule,
                    "warning",
                    f"{name} came {word} {n} time{'s' if n != 1 else ''} "
                    f"(worst gap {_ms(worst)}, expected {_ms(period)} ± "
                    f"{config.cycle_tolerance:.0%}).",
                    subject,
                    a,
                    b,
                    {
                        **base,
                        "count": n,
                        "worst_gap_ns": worst,
                        "tolerance": config.cycle_tolerance,
                    },
                )
            )
    for info in tl.dbcs.messages():
        if info.cycle_time_ms and id(info) not in seen:
            subject = Subject(None, info.frame_id, info.extended, info.name)
            out.append(
                Finding(
                    "cycle_time.missing",
                    "error",
                    f"{info.name} ({id_text(info.frame_id, info.extended)}) never appears, "
                    f"though the DBC gives it a {info.cycle_time_ms:g} ms cycle.",
                    subject,
                    None,
                    None,
                    {"expected_ns": round(info.cycle_time_ms * 1_000_000)},
                )
            )
    return out

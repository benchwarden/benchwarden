"""RT-CHK-2: error frames per channel (ENGINE_SPEC §8): the count with the first and last
occurrence, and bursts (at least `burst_min_frames` error frames, each within `burst_gap_ms` of
the previous; an error from `burst_error_frames`)."""

from __future__ import annotations

from benchwarden.engine.checks.config import CheckConfig
from benchwarden.engine.model import Finding, Subject
from benchwarden.engine.timeline import Timeline


def check_error_frames(tl: Timeline, config: CheckConfig) -> list[Finding]:
    out: list[Finding] = []
    gap = round(config.burst_gap_ms * 1_000_000)
    for channel, stamps in sorted(tl.error_frames.items(), key=lambda kv: kv[0] or ""):
        subject = Subject(channel)
        n = len(stamps)
        out.append(
            Finding(
                "error_frames.count",
                "warning",
                f"{_cap(subject.name())} has {n} error frame{'s' if n != 1 else ''}, the first at "
                f"{stamps[0] / 1e9:.3f} s.",
                subject,
                stamps[0],
                stamps[-1],
                {"count": n},
            )
        )
        start = 0
        for i in range(1, n + 1):
            if i < n and stamps[i] - stamps[i - 1] <= gap:
                continue
            size = i - start
            if size >= config.burst_min_frames:
                a, b = stamps[start], stamps[i - 1]
                out.append(
                    Finding(
                        "error_frames.burst",
                        "error" if size >= config.burst_error_frames else "warning",
                        f"{_cap(subject.name())} had a burst of {size} error frames in "
                        f"{(b - a) / 1e6:.1f} ms from {a / 1e9:.3f} s.",
                        subject,
                        a,
                        b,
                        {"count": size, "gap_ms": config.burst_gap_ms},
                    )
                )
            start = i
    return out


def _cap(text: str) -> str:
    return text[:1].upper() + text[1:]

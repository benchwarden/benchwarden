"""RT-CHK-3: signal range and stuck signals (ENGINE_SPEC §8).

- `signal.out_of_range`: decoded values outside the DBC [min, max] when min < max, one finding
  per run of consecutive frames (the worst value in its evidence);
- `signal.stuck`: a counter-named signal holding one raw value for `stuck_frames` frames or
  more (an error: the sender's alive counter stopped), and a signal listed in `stuck_signals`
  holding one value for `stuck_for_s` or longer while its message is still sent (a warning).
"""

from __future__ import annotations

from collections.abc import Sequence

from benchwarden.analysis.dbc import SignalInfo
from benchwarden.engine.canonical import num
from benchwarden.engine.checks.config import CheckConfig, is_counter
from benchwarden.engine.model import Finding, Key, Subject
from benchwarden.engine.timeline import SignalSeries, Timeline


def _runs(flags: Sequence[bool]) -> list[tuple[int, int]]:
    """(first, last) index of each run of True."""
    out: list[tuple[int, int]] = []
    start = -1
    for i, flag in enumerate(flags):
        if flag and start < 0:
            start = i
        elif not flag and start >= 0:
            out.append((start, i - 1))
            start = -1
    if start >= 0:
        out.append((start, len(flags) - 1))
    return out


def _same_runs(raw: Sequence[int | float]) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    start = 0
    for i in range(1, len(raw) + 1):
        if i < len(raw) and raw[i] == raw[start]:
            continue
        out.append((start, i - 1))
        start = i
    return out


def _out_of_range(series: SignalSeries, subject: Subject, limit: int) -> list[Finding]:
    s = series.signal
    lo, hi = s.minimum, s.maximum
    if lo is None or hi is None or not lo < hi:
        return []
    eps = abs(s.scale) * 1e-6 + 1e-9
    values = series.values
    flags = [v < lo - eps or v > hi + eps for v in values]
    runs = _runs(flags)
    out: list[Finding] = []
    for a, b in runs[:limit]:
        chunk = values[a : b + 1]
        worst = max(chunk, key=lambda v: max(lo - v, v - hi))
        n = b - a + 1
        unit = f" {s.unit}" if s.unit else ""
        evidence = {
            "frames": n,
            "worst": num(worst),
            "minimum": num(lo),
            "maximum": num(hi),
            "unit": s.unit,
        }
        if a == runs[0][0]:
            evidence["runs_total"] = len(runs)
        out.append(
            Finding(
                "signal.out_of_range",
                "error",
                f"{subject.name()} left its DBC range [{lo:g}, {hi:g}]{unit} for {n} frame"
                f"{'s' if n != 1 else ''} (worst {worst:g}{unit}).",
                subject,
                series.ts_ns[a],
                series.ts_ns[b],
                evidence,
            )
        )
    return out


def _stuck(
    series: SignalSeries, subject: Subject, config: CheckConfig, counter: bool
) -> list[Finding]:
    out: list[Finding] = []
    span_limit = round(config.stuck_for_s * 1e9)
    runs = []
    for a, b in _same_runs(series.raw):
        n = b - a + 1
        span = series.ts_ns[b] - series.ts_ns[a]
        if (counter and n >= config.stuck_frames) or (
            not counter and n >= 2 and span >= span_limit
        ):
            runs.append((a, b))
    for a, b in runs[: config.max_runs_per_signal]:
        n = b - a + 1
        span = series.ts_ns[b] - series.ts_ns[a]
        value = series.values[a]
        what = "counter" if counter else "signal"
        evidence = {"frames": n, "value": num(value), "span_ns": span, "counter": counter}
        if (a, b) == runs[0]:
            evidence["runs_total"] = len(runs)
        out.append(
            Finding(
                "signal.stuck",
                "error" if counter else "warning",
                f"The {what} {subject.name()} held {value:g} for {n} frames "
                f"({span / 1e6:.1f} ms) while its message was still sent.",
                subject,
                series.ts_ns[a],
                series.ts_ns[b],
                evidence,
            )
        )
    return out


def check_signal_range(tl: Timeline, config: CheckConfig) -> list[Finding]:
    out: list[Finding] = []
    listed = set(config.stuck_signals)
    for key in tl.ordered_keys():
        info = tl.infos.get(key)
        if info is None:
            continue
        for signal in info.signals:
            series = tl.signal(key, signal)
            if series is None:
                continue
            subject = _subject(key, info.name, signal)
            out.extend(_out_of_range(series, subject, config.max_runs_per_signal))
            if is_counter(signal.name) and not signal.is_float:
                out.extend(_stuck(series, subject, config, counter=True))
            elif f"{info.name}.{signal.name}" in listed:
                out.extend(_stuck(series, subject, config, counter=False))
    return out


def _subject(key: Key, message: str, signal: SignalInfo) -> Subject:
    return Subject(key[0], key[1], key[2], message, signal.name)

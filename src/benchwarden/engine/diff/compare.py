"""RT-DIFF-2: the differences between run A (passed) and run B (failed) (RELEASE_DIFF_SPEC §2).

Every time in a difference is aligned time (ns from the run's origin, `align.py`). Each
difference is a `Finding` with rule `diff.<kind>`.
"""

from __future__ import annotations

import bisect
import itertools
import statistics
from collections.abc import Sequence
from dataclasses import dataclass

from benchwarden.analysis.dbc import MessageInfo, SignalInfo
from benchwarden.engine.canonical import num
from benchwarden.engine.checks.config import is_checksum, is_counter
from benchwarden.engine.diff.align import Alignment
from benchwarden.engine.model import Finding, Json, Key, Subject, id_text
from benchwarden.engine.timeline import SignalSeries, Timeline

RULE_ORDER = (
    "diff.id_only_in_pass",
    "diff.id_only_in_fail",
    "diff.message_dropout",
    "diff.cycle_time_changed",
    "diff.dlc_changed",
    "diff.error_frames_new",
    "diff.signal_out_of_range_new",
    "diff.signal_deviation",
    "diff.signal_states_changed",
    "diff.finding_new",
    "diff.finding_changed",
)
MIN_FRAMES = 3
DROPOUT_CYCLES = 3
CYCLE_CHANGE = 0.20
CYCLE_CHANGE_MIN_NS = 1_000_000
DEVIATION_FRAMES = 3
MAX_STATES = 20  # states listed in a signal_states_changed
# Check findings that a dedicated difference kind already covers.
COVERED = frozenset(("signal.out_of_range", "error_frames.count", "error_frames.burst"))


@dataclass(frozen=True, slots=True)
class DiffOptions:
    min_frames: int = MIN_FRAMES
    dropout_cycles: float = DROPOUT_CYCLES
    cycle_change: float = CYCLE_CHANGE
    deviation_frames: int = DEVIATION_FRAMES

    def to_dict(self) -> dict[str, Json]:
        return {
            "min_frames": self.min_frames,
            "dropout_cycles": self.dropout_cycles,
            "cycle_change": self.cycle_change,
            "deviation_frames": self.deviation_frames,
        }


def _s(ns: int) -> str:
    return f"{ns / 1e9:.3f} s"


def _ms(ns: float) -> str:
    return f"{ns / 1e6:.1f} ms"


def _subject(tl: Timeline, key: Key, signal: str | None = None) -> Subject:
    info = tl.infos.get(key)
    return Subject(key[0], key[1], key[2], info.name if info else None, signal)


def _median_period(ns: Sequence[int]) -> int | None:
    if len(ns) < MIN_FRAMES:
        return None
    m = int(statistics.median(b - a for a, b in itertools.pairwise(ns)))
    return m if m > 0 else None


class Comparison:
    """The comparison of two timelines, built once and read by `differences()`."""

    def __init__(
        self,
        a: Timeline,
        b: Timeline,
        alignment: Alignment,
        findings_a: Sequence[Finding],
        findings_b: Sequence[Finding],
        options: DiffOptions | None = None,
    ) -> None:
        self.a, self.b, self.al = a, b, alignment
        self.fa, self.fb = findings_a, findings_b
        self.opt = options or DiffOptions()
        self.out: list[Finding] = []
        self.dropped: set[Key] = set()  # keys with a message_dropout
        self.retimed: set[Key] = set()  # keys with a cycle_time_changed
        # Keys with data frames; a key with only remote frames (requests) is not sent.
        self.keys_a = {k for k, rows in a.keys.items() if rows.ns}
        self.keys_b = {k for k, rows in b.keys.items() if rows.ns}

    # aligned time
    def ta(self, ns: int) -> int:
        return ns - self.al.pass_t0_ns

    def tb(self, ns: int) -> int:
        return ns - self.al.fail_t0_ns

    def add(
        self,
        rule: str,
        severity: str,
        message: str,
        subject: Subject,
        t: int | None,
        t_end: int | None,
        evidence: dict[str, Json],
    ) -> None:
        self.out.append(Finding(f"diff.{rule}", severity, message, subject, t, t_end, evidence))  # type: ignore[arg-type]

    def differences(self) -> list[Finding]:
        self._ids()
        shared = sorted(self.keys_a & self.keys_b, key=lambda k: (k[0] or "", k[1], k[2]))
        for key in shared:
            self._dropout(key)
            self._cycle(key)
            self._dlc(key)
            self._signals(key)
        self._errors()
        self._findings()
        rank = {r: i for i, r in enumerate(RULE_ORDER)}
        return sorted(self.out, key=lambda f: (*f.order()[:1], rank[f.rule], f.subject.text()))

    # ---------------------------------------------------------------- ids
    def _ids(self) -> None:
        n = self.opt.min_frames
        for key in sorted(self.keys_a - self.keys_b, key=lambda k: (k[0] or "", k[1], k[2])):
            rows = self.a.keys[key]
            if len(rows.ns) < n:
                continue
            subject = _subject(self.a, key)
            self.add(
                "id_only_in_pass",
                "error",
                f"{subject.name()} on CAN {key[0]} is in the passing run ({len(rows.ns)} frames) "
                "and never in the failing run.",
                subject,
                None,
                None,
                {"frames_pass": len(rows.ns), "first_pass_ns": self.ta(rows.ns[0])},
            )
        for key in sorted(self.keys_b - self.keys_a, key=lambda k: (k[0] or "", k[1], k[2])):
            rows = self.b.keys[key]
            if len(rows.ns) < n:
                continue
            subject = _subject(self.b, key)
            t = self.tb(rows.ns[0])
            self.add(
                "id_only_in_fail",
                "warning",
                f"{subject.name()} on CAN {key[0]} appears only in the failing run "
                f"({len(rows.ns)} frames from {_s(t)}).",
                subject,
                t,
                self.tb(rows.ns[-1]),
                {"frames_fail": len(rows.ns)},
            )

    # ---------------------------------------------------------------- timing
    def _dropout(self, key: Key) -> None:
        a_ns, b_ns = self.a.keys[key].ns, self.b.keys[key].ns
        period = _median_period(a_ns)
        if period is None:
            return
        limit = self.opt.dropout_cycles * period
        a_al = [self.ta(t) for t in a_ns]
        gaps: list[tuple[int, int]] = []
        b_al = [self.tb(t) for t in b_ns]
        end_b = self.tb(self.b.meta.last_ts_ns or b_ns[-1])
        pairs = [*itertools.pairwise(b_al), (b_al[-1], end_b)]
        for s, e in pairs:
            if e - s < limit:
                continue
            lo = bisect.bisect_right(a_al, s)
            hi = bisect.bisect_left(a_al, e)
            if hi - lo >= 2:  # the passing run kept sending inside the gap
                gaps.append((s, e))
        if not gaps:
            return
        self.dropped.add(key)
        s, e = gaps[0]
        due = s + period  # the first frame that did not come
        subject = _subject(self.b, key)
        to_end = e == end_b
        until = "the end of the trace" if to_end else f"{_s(e)}"
        self.add(
            "message_dropout",
            "error",
            f"{subject.name()} stopped in the failing run: the frame due at {_s(due)} did not "
            f"come, and none until {until}; the passing run kept sending it every "
            f"{_ms(period)}.",
            subject,
            due,
            e,
            {
                "period_pass_ns": period,
                "last_frame_ns": s,
                "gap_ns": e - s,
                "dropouts": len(gaps),
                "to_end": to_end,
            },
        )

    def _cycle(self, key: Key) -> None:
        a_ns, b_ns = self.a.keys[key].ns, self.b.keys[key].ns
        pa, pb = _median_period(a_ns), _median_period(b_ns)
        if pa is None or pb is None:
            return
        if abs(pb - pa) <= max(self.opt.cycle_change * pa, CYCLE_CHANGE_MIN_NS):
            return
        self.retimed.add(key)
        band = self.opt.cycle_change * pa
        gaps = [b - a for a, b in itertools.pairwise(b_ns)]
        start = 0
        for i in range(len(gaps) - 2):
            if all(abs(g - pa) > band for g in gaps[i : i + 3]):
                start = i
                break
        subject = _subject(self.b, key)
        self.add(
            "cycle_time_changed",
            "warning",
            f"{subject.name()} is sent every {_ms(pb)} in the failing run instead of "
            f"{_ms(pa)} (from {_s(self.tb(b_ns[start]))}).",
            subject,
            self.tb(b_ns[start]),
            None,
            {"period_pass_ns": pa, "period_fail_ns": pb},
        )

    def _dlc(self, key: Key) -> None:
        da, db = set(self.a.keys[key].dlcs), set(self.b.keys[key].dlcs)
        if da == db:
            return
        rows = self.b.keys[key]
        t = next((self.tb(t) for t, d in zip(rows.ns, rows.dlcs, strict=True) if d not in da), None)
        subject = _subject(self.b, key)
        self.add(
            "dlc_changed",
            "warning",
            f"{subject.name()} has data lengths {sorted(db)} in the failing run, "
            f"{sorted(da)} in the passing run.",
            subject,
            t,
            None,
            {"dlc_pass": sorted(da), "dlc_fail": sorted(db)},
        )

    def _errors(self) -> None:
        channels = sorted(
            set(self.a.error_frames) | set(self.b.error_frames), key=lambda c: c or ""
        )
        for channel in channels:
            na = len(self.a.error_frames.get(channel, ()))
            stamps = self.b.error_frames.get(channel)
            if stamps is None or not (na == 0 or len(stamps) > 2 * na):
                continue
            nb = len(stamps)
            t = self.tb(stamps[0])
            subject = Subject(channel)
            self.add(
                "error_frames_new",
                "error",
                f"{subject.name()} has {nb} error frames in the failing run from {_s(t)}, "
                f"{na} in the passing run.",
                subject,
                t,
                self.tb(stamps[-1]),
                {"error_frames_pass": na, "error_frames_fail": nb},
            )

    # ---------------------------------------------------------------- signals
    def _signals(self, key: Key) -> None:
        info_a, info_b = self.a.infos.get(key), self.b.infos.get(key)
        if info_a is None or info_b is None or info_a.name != info_b.name:
            return
        for signal in info_b.signals:
            sa = self.a.signal(key, signal)
            sb = self.b.signal(key, signal)
            if sa is None or sb is None:
                continue
            if signal.choice_labels:
                self._states(key, info_b, signal, sa, sb)
            if is_counter(signal.name) or is_checksum(signal.name):
                continue
            self._deviation(key, info_b, signal, sa, sb)

    def _tolerance(self, signal: SignalInfo, sa: SignalSeries) -> float:
        step = 2 * abs(float(signal.scale))
        if signal.choice_labels:
            return 0.0
        lo, hi = signal.minimum, signal.maximum
        if lo is not None and hi is not None and lo < hi:
            return max(step, 0.02 * float(hi - lo))
        span = float(max(sa.values) - min(sa.values))
        return max(step, 0.02 * span)

    def _deviation(
        self, key: Key, info: MessageInfo, signal: SignalInfo, sa: SignalSeries, sb: SignalSeries
    ) -> None:
        tol = self._tolerance(signal, sa)
        use_raw = bool(signal.choice_labels)
        a_t = [self.ta(t) for t in sa.ts_ns]
        a_v = sa.raw if use_raw else sa.values
        b_v = sb.raw if use_raw else sb.values
        run = 0
        first: int | None = None
        worst = 0.0
        count = 0
        found: tuple[int, float, float] | None = None
        for t_raw, vb in zip(sb.ts_ns, b_v, strict=True):
            t = self.tb(t_raw)
            i = bisect.bisect_right(a_t, t) - 1
            if i < 0:
                run = 0
                continue
            diff = abs(float(vb) - float(a_v[i]))
            if diff > tol:
                count += 1
                worst = max(worst, diff)
                run += 1
                if run == 1:
                    first = t
                    pair = (float(a_v[i]), float(vb))
                if run >= self.opt.deviation_frames and found is None and first is not None:
                    found = (first, *pair)
            else:
                run = 0
        if found is None:
            return
        t0, va, vb = found
        subject = Subject(key[0], key[1], key[2], info.name, signal.name)
        unit = f" {signal.unit}" if signal.unit else ""
        label_a = sa.label(va) if use_raw else None
        label_b = sb.label(vb) if use_raw else None
        shown_a = label_a or f"{va:g}{unit}"
        shown_b = label_b or f"{vb:g}{unit}"
        self.add(
            "signal_deviation",
            "warning",
            f"{subject.name()} differs from the passing run from {_s(t0)}: {shown_b} instead of "
            f"{shown_a}.",
            subject,
            t0,
            None,
            {
                "value_pass": num(va),
                "value_fail": num(vb),
                "label_pass": label_a,
                "label_fail": label_b,
                "tolerance": num(tol),
                "worst_abs_diff": num(worst),
                "frames": count,
                "unit": signal.unit,
            },
        )

    def _states(
        self, key: Key, info: MessageInfo, signal: SignalInfo, sa: SignalSeries, sb: SignalSeries
    ) -> None:
        ra, rb = set(sa.raw), set(sb.raw)
        if ra == rb:
            return
        names = dict(signal.choice_labels)

        def label(v: int | float) -> str:
            return names.get(int(v), f"{v:g}") if float(v).is_integer() else f"{v:g}"

        missing = sorted(ra - rb)
        new = sorted(rb - ra)
        new_set = set(new)
        first_new = None
        if new:
            first_new = next(
                self.tb(t) for t, v in zip(sb.ts_ns, sb.raw, strict=True) if v in new_set
            )
        subject = Subject(key[0], key[1], key[2], info.name, signal.name)

        def listed(values: list[int | float]) -> str:
            shown = ", ".join(label(v) for v in values[:MAX_STATES])
            more = len(values) - MAX_STATES
            return shown + (f" and {more} more" if more > 0 else "")

        parts = []
        if missing:
            parts.append(f"never reached {listed(missing)}")
        if new:
            parts.append(f"reached {listed(new)} (not in the passing run)")
        self.add(
            "signal_states_changed",
            "warning",
            f"{subject.name()} in the failing run {' and '.join(parts)}.",
            subject,
            None,
            None,
            {
                "states_only_pass": [label(v) for v in missing[:MAX_STATES]],
                "states_only_fail": [label(v) for v in new[:MAX_STATES]],
                "states_omitted": max(0, len(missing) - MAX_STATES) + max(0, len(new) - MAX_STATES),
                "first_new_state_ns": first_new,
            },
        )

    # ---------------------------------------------------------------- check findings
    def _findings(self) -> None:
        def index(found: Sequence[Finding]) -> dict[tuple[str, str], list[Finding]]:
            out: dict[tuple[str, str], list[Finding]] = {}
            for f in found:
                out.setdefault((f.rule, f.subject.text()), []).append(f)
            return out

        ia, ib = index(self.fa), index(self.fb)
        for (rule, subject_text), items in sorted(ib.items()):
            if rule in COVERED:
                if rule == "signal.out_of_range" and (rule, subject_text) not in ia:
                    self._range_new(items)
                continue
            first = items[0]
            key = (first.subject.channel, first.subject.id or 0, first.subject.extended)
            if rule == "cycle_time.timeout" and key in self.dropped:
                continue  # the dropout says it, with the passing run beside it
            if rule in ("cycle_time.late", "cycle_time.early") and key in self.retimed:
                continue  # the cycle-time change says it
            t = None if first.t_start_ns is None else self.tb(first.t_start_ns)
            count_b = sum(int(f.evidence.get("count", 1)) for f in items)
            if (rule, subject_text) not in ia:
                self.add(
                    "finding_new",
                    first.severity,
                    f"New in the failing run: {first.message}",
                    first.subject,
                    t,
                    None,
                    {"rule": rule, "count_fail": count_b},
                )
                continue
            count_a = sum(int(f.evidence.get("count", 1)) for f in ia[(rule, subject_text)])
            if count_b >= 2 * count_a:
                self.add(
                    "finding_changed",
                    "warning",
                    f"{first.subject.name()}: {rule} {count_b} times in the failing run, "
                    f"{count_a} in the passing run.",
                    first.subject,
                    t,
                    None,
                    {"rule": rule, "count_pass": count_a, "count_fail": count_b},
                )

    def _range_new(self, items: Sequence[Finding]) -> None:
        first = items[0]
        worst = max((f.evidence.get("worst", 0) for f in items), key=lambda v: abs(float(v)))
        frames = sum(int(f.evidence.get("frames", 0)) for f in items)
        t = None if first.t_start_ns is None else self.tb(first.t_start_ns)
        self.add(
            "signal_out_of_range_new",
            "error",
            f"{first.subject.name()} left its DBC range in the failing run from {_s(t or 0)} "
            f"({frames} frames, worst {float(worst):g}); the passing run stayed inside.",
            first.subject,
            t,
            None if first.t_end_ns is None else self.tb(first.t_end_ns),
            {
                "frames": frames,
                "worst": worst,
                "minimum": first.evidence.get("minimum"),
                "maximum": first.evidence.get("maximum"),
                "unit": first.evidence.get("unit"),
            },
        )


def compare(
    a: Timeline,
    b: Timeline,
    alignment: Alignment,
    findings_a: Sequence[Finding],
    findings_b: Sequence[Finding],
    options: DiffOptions | None = None,
) -> list[Finding]:
    """Every difference, sorted by aligned time, rule order and subject (untimed last)."""
    return Comparison(a, b, alignment, findings_a, findings_b, options).differences()


__all__ = ["RULE_ORDER", "DiffOptions", "compare", "id_text"]

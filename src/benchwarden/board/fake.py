"""FAKE MODEL: deterministic canned answers for the SN-B sensor node (revisions B and C).

Used by `--fake` (tests, rehearsals, before an API key is available). It answers the same three
questions as the real model, with the answers a careful engineer would write from the SN-B
documents alone. It knows nothing about the simulator. Device ids come from the bench
description, so the canned plan runs on any bench with a psu, a dmm and a serial port.

The revision comes from the heading of docs/requirements.md ("SN-B Sensor Node, revision C").
Revision C keeps every requirement of revision B; only the firmware release under test changes
(2.1.1 instead of 2.1.0). Anything else is answered as revision B.

Every console line and the report say "FAKE MODEL" when it is in use.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from benchwarden.board.bench import BenchInfo
from benchwarden.board.documents import Document
from benchwarden.board.llm import ModelError, Usage
from benchwarden.board.models import (
    Hypothesis,
    HypothesisSet,
    PlanCase,
    PlanSpec,
    PlanStep,
    TestBasis,
)

LABEL = "FAKE MODEL"
REQ_DOC = "docs/requirements.md"
NET_DOC = "docs/schematic-netlist.md"
DS_DOC = "datasheets/datasheets-extract.md"
BOOT_TEXT = "SN-B boot ok"
BOOT_WAIT_MS = 3000  # how long a case waits for the boot line before testing (not a criterion)
RELEASES = {"B": "2.1.0", "C": "2.1.1"}  # the firmware release under test, per board revision
REQ_VERSIONS = {"B": "v3", "C": "v4"}  # the SN-B-REQ document version, per board revision


def _crit(
    cid: str,
    description: str,
    quantity: str,
    point: str,
    *,
    vin: float | None = 12.0,
    mode: str | None = None,
    note: str | None = None,
    lo: float | None = None,
    hi: float | None = None,
    unit: str | None = None,
    text: str | None = None,
    within: int | None = None,
) -> dict[str, Any]:
    return {
        "id": cid,
        "description": description,
        "quantity": quantity,
        "point": point,
        "condition": {"input_voltage_v": vin, "mode": mode, "note": note},
        "min": lo,
        "max": hi,
        "unit": unit,
        "expected_text": text,
        "within_ms": within,
    }


def _req(
    rid: str, title: str, quote: str, criteria: list[dict[str, Any]], **kw: Any
) -> dict[str, Any]:
    return {
        "id": rid,
        "title": title,
        "source_doc": REQ_DOC,
        "source_quote": quote,
        "testable": kw.get("testable", True),
        "untestable_reason": kw.get("reason"),
        "criteria": criteria,
    }


def snb_revision(docs: list[Document]) -> str:
    """The board revision the requirements state in their heading: "B" or "C" (else "B")."""
    for d in docs:
        if d.name == REQ_DOC:
            m = re.search(r"SN-B Sensor Node, revision ([A-Z])\b", d.text)
            if m and m.group(1) in RELEASES:
                return m.group(1)
    return "B"


def snb_test_basis(revision: str = "B") -> TestBasis:
    """The SN-B test basis as extracted from docs/ and datasheets/ of `revision` ("B" or "C")."""
    uart = "J2 UART"
    release = RELEASES[revision]
    reqs = [
        _req(
            "REQ-PWR-01",
            "Input voltage range",
            "The board operates from an input of 9.0 V to 16.0 V.",
            [
                _crit(
                    "REQ-PWR-01a",
                    "Boots and prints the boot line at 9.0 V input",
                    "uart_text",
                    uart,
                    vin=9.0,
                    text=BOOT_TEXT,
                    within=1000,
                ),
                _crit(
                    "REQ-PWR-01b",
                    "Boots and prints the boot line at 16.0 V input",
                    "uart_text",
                    uart,
                    vin=16.0,
                    text=BOOT_TEXT,
                    within=1000,
                ),
            ],
        ),
        _req(
            "REQ-PWR-02",
            "5 V rail at nominal",
            "At nominal input, the 5 V rail (TP_5V0) is 5.00 V ± 3 % (4.85 V to 5.15 V).",
            [
                _crit(
                    "REQ-PWR-02a",
                    "TP_5V0 between 4.85 V and 5.15 V at 12.0 V input",
                    "dc_voltage",
                    "TP_5V0",
                    lo=4.85,
                    hi=5.15,
                    unit="V",
                )
            ],
        ),
        _req(
            "REQ-PWR-03",
            "3.3 V rail at nominal",
            "At nominal input, the 3.3 V rail (TP_3V3) is 3.30 V ± 3 % (3.20 V to 3.40 V).",
            [
                _crit(
                    "REQ-PWR-03a",
                    "TP_3V3 between 3.20 V and 3.40 V at 12.0 V input",
                    "dc_voltage",
                    "TP_3V3",
                    lo=3.20,
                    hi=3.40,
                    unit="V",
                )
            ],
        ),
        _req(
            "REQ-PWR-04",
            "Idle input current",
            "At nominal input, in idle mode, the input current is at most 40 mA.",
            [
                _crit(
                    "REQ-PWR-04a",
                    "Input current at most 0.040 A in idle mode at 12.0 V",
                    "dc_current",
                    "input",
                    mode="idle",
                    hi=0.040,
                    unit="A",
                )
            ],
        ),
        _req(
            "REQ-PWR-05",
            "Active input current",
            "At nominal input, in active mode, the input current is at most 90 mA.",
            [
                _crit(
                    "REQ-PWR-05a",
                    "Input current at most 0.090 A in active mode at 12.0 V",
                    "dc_current",
                    "input",
                    mode="active",
                    hi=0.090,
                    unit="A",
                )
            ],
        ),
        _req(
            "REQ-PWR-06",
            "Rails at minimum input",
            "At the minimum input of 9.0 V, both rails stay within their tolerance and the "
            "board does not reset.",
            [
                _crit(
                    "REQ-PWR-06a",
                    "TP_5V0 between 4.85 V and 5.15 V at 9.0 V input",
                    "dc_voltage",
                    "TP_5V0",
                    vin=9.0,
                    lo=4.85,
                    hi=5.15,
                    unit="V",
                ),
                _crit(
                    "REQ-PWR-06b",
                    "TP_3V3 between 3.20 V and 3.40 V at 9.0 V input",
                    "dc_voltage",
                    "TP_3V3",
                    vin=9.0,
                    lo=3.20,
                    hi=3.40,
                    unit="V",
                ),
                _crit(
                    "REQ-PWR-06c",
                    "No reset: still answers selftest in active mode at 9.0 V",
                    "uart_text",
                    uart,
                    vin=9.0,
                    mode="active",
                    text="SELFTEST PASS",
                    within=1000,
                    note="checked after 2 s in active mode",
                ),
            ],
        ),
        _req(
            "REQ-PWR-07",
            "Rails at maximum input",
            "At the maximum input of 16.0 V, both rails stay within their tolerance.",
            [
                _crit(
                    "REQ-PWR-07a",
                    "TP_5V0 between 4.85 V and 5.15 V at 16.0 V input",
                    "dc_voltage",
                    "TP_5V0",
                    vin=16.0,
                    lo=4.85,
                    hi=5.15,
                    unit="V",
                ),
                _crit(
                    "REQ-PWR-07b",
                    "TP_3V3 between 3.20 V and 3.40 V at 16.0 V input",
                    "dc_voltage",
                    "TP_3V3",
                    vin=16.0,
                    lo=3.20,
                    hi=3.40,
                    unit="V",
                ),
            ],
        ),
        _req(
            "REQ-BOOT-01",
            "Boot message",
            "Within 500 ms of power-up, the board prints the line `SN-B boot ok` on the debug "
            "UART (J2, 115200 baud).",
            [
                _crit(
                    "REQ-BOOT-01a",
                    "Prints 'SN-B boot ok' within 500 ms of power-up",
                    "uart_text",
                    uart,
                    text=BOOT_TEXT,
                    within=500,
                )
            ],
        ),
        _req(
            "REQ-SNS-01",
            "Selftest command",
            "When it receives the command `selftest` on the debug UART, the board answers "
            "`SELFTEST PASS` within 1 s.",
            [
                _crit(
                    "REQ-SNS-01a",
                    "Answers 'SELFTEST PASS' within 1000 ms of 'selftest'",
                    "uart_text",
                    uart,
                    text="SELFTEST PASS",
                    within=1000,
                )
            ],
        ),
        _req(
            "REQ-SNS-02",
            "Mode commands",
            "When it receives the command `mode active`, the board enters active mode and "
            "answers `MODE ACTIVE`. When it receives `mode idle`, it answers `MODE IDLE`.",
            [
                _crit(
                    "REQ-SNS-02a",
                    "Answers 'MODE ACTIVE' to 'mode active'",
                    "uart_text",
                    uart,
                    text="MODE ACTIVE",
                    within=1000,
                ),
                _crit(
                    "REQ-SNS-02b",
                    "Answers 'MODE IDLE' to 'mode idle'",
                    "uart_text",
                    uart,
                    text="MODE IDLE",
                    within=1000,
                ),
            ],
        ),
        _req(
            "REQ-FW-01",
            "Firmware release",
            "When it receives the command `version` on the debug UART, the board answers "
            f"`SN-B fw {release}` (the release under test).",
            [
                _crit(
                    "REQ-FW-01a",
                    f"Answers exactly 'SN-B fw {release}' to 'version'",
                    "uart_text",
                    uart,
                    text=f"SN-B fw {release}",
                    within=1000,
                )
            ],
        ),
        _req(
            "REQ-CLK-01",
            "MCU clock frequency",
            "The microcontroller clock (TP_CLK) is 16.000 MHz ± 50 ppm.",
            [
                _crit(
                    "REQ-CLK-01a",
                    "TP_CLK between 15 999 200 Hz and 16 000 800 Hz",
                    "frequency",
                    "TP_CLK",
                    vin=12.0,
                    lo=15999200.0,
                    hi=16000800.0,
                    unit="Hz",
                )
            ],
            testable=False,
            reason="The bench has no frequency counter or oscilloscope to measure TP_CLK.",
        ),
    ]
    abs_max = [
        {
            "part": "BK5-1A",
            "ref": "U1",
            "parameter": "input voltage VIN",
            "net": "VIN_P",
            "min": -0.3,
            "max": 20.0,
            "unit": "V",
            "exposed_to_supply": True,
            "protects": "U1 buck converter input (fed from J1 through D1)",
            "source_doc": DS_DOC,
            "source_quote": "**Absolute maximum:** input voltage VIN | −0.3 | | 20.0 | V",
        },
        {
            "part": "SS34",
            "ref": "D1",
            "parameter": "reverse voltage",
            "net": "VIN",
            "min": None,
            "max": 40.0,
            "unit": "V",
            "exposed_to_supply": True,
            "protects": "D1 reverse-polarity diode at the input",
            "source_doc": DS_DOC,
            "source_quote": "**Absolute maximum:** reverse voltage | | | 40 | V",
        },
        {
            "part": "LD33",
            "ref": "U2",
            "parameter": "input voltage",
            "net": "+5V0",
            "min": -0.3,
            "max": 7.0,
            "unit": "V",
            "exposed_to_supply": False,
            "protects": "U2 3.3 V regulator input (behind U1)",
            "source_doc": DS_DOC,
            "source_quote": "**Absolute maximum:** input voltage | −0.3 | | 7.0 | V",
        },
        {
            "part": "M0X-48",
            "ref": "U3",
            "parameter": "supply voltage VDD",
            "net": "+3V3",
            "min": -0.3,
            "max": 3.9,
            "unit": "V",
            "exposed_to_supply": False,
            "protects": "U3 microcontroller supply (behind U2)",
            "source_doc": DS_DOC,
            "source_quote": "**Absolute maximum:** supply voltage VDD | −0.3 | | 3.9 | V",
        },
    ]
    return TestBasis.model_validate(
        {
            "board": "SN-B Sensor Node",
            "revision": revision,
            "supply": {"connector": "J1", "net": "VIN", "test_point": "TP_VIN"},
            "ground": "TP_GND",
            "test_points": [
                {"name": "TP_VIN", "net": "VIN", "expected": "Input voltage"},
                {"name": "TP_5V0", "net": "+5V0", "expected": "5.00 V"},
                {"name": "TP_3V3", "net": "+3V3", "expected": "3.30 V"},
                {"name": "TP_CLK", "net": "CLK (buffered)", "expected": "16.000 MHz square wave"},
                {"name": "TP_GND", "net": "GND", "expected": "Reference"},
            ],
            "serial_interface": "J2 (TX J2.1, RX J2.2, GND J2.3), 115200 baud",
            "absolute_maximums": abs_max,
            "test_constraints": [
                {
                    "parameter": "supply current limit",
                    "max": 0.25,
                    "unit": "A",
                    "source_doc": REQ_DOC,
                    "source_quote": "Limit the supply current to 250 mA during validation.",
                }
            ],
            "requirements": reqs,
        }
    )


# ------------------------------------------------------------------ the canned plan
@dataclass
class _Steps:
    psu: str
    ch: str
    dmm: str
    uart: str
    ilim: float
    items: list[PlanStep] = field(default_factory=list)

    def add(self, op: str, **kw: Any) -> None:
        base: dict[str, Any] = {k: None for k in PlanStep.model_fields}
        base.update(op=op, **kw)
        self.items.append(PlanStep.model_validate(base))

    def cold(self, vin: float) -> None:
        self.add("psu.output", device=self.psu, channel=self.ch, enabled=False)
        self.add("wait", duration_ms=500)
        self.add("serial.read", device=self.uart, duration_ms=200)  # drop old UART output
        self.add("psu.set", device=self.psu, channel=self.ch, voltage=vin, current_limit=self.ilim)
        self.add("psu.output", device=self.psu, channel=self.ch, enabled=True)

    def off(self) -> None:
        self.add("psu.output", device=self.psu, channel=self.ch, enabled=False)

    def expect(
        self, sid: str, text: str, within: int, crit: str | None, *, exact: bool = False
    ) -> None:
        """Wait for `text` on the UART. `exact`: the whole line, so a longer answer such as a
        release-candidate version string does not pass for the release."""
        self.add(
            "serial.expect",
            id=sid,
            device=self.uart,
            pattern=_regex(text) + (r"\r?(\n|$)" if exact else ""),
            within_ms=within,
            criterion_id=crit,
        )

    def write(self, data: str) -> None:
        self.add("serial.write", device=self.uart, data=data)

    def volts(self, sid: str, point: str, lo: float, hi: float, crit: str) -> None:
        self.add("dmm.measure", id=sid, device=self.dmm, point=point, quantity="dc_voltage")
        self.add(
            "assert",
            id=f"{sid}_min",
            var=f"{sid}.value",
            compare="ge",
            value=lo,
            criterion_id=crit,
            message=f"{point} below {lo:.2f} V",
        )
        self.add(
            "assert",
            id=f"{sid}_max",
            var=f"{sid}.value",
            compare="le",
            value=hi,
            criterion_id=crit,
            message=f"{point} above {hi:.2f} V",
        )

    def amps(self, sid: str, hi: float, crit: str) -> None:
        self.add("psu.measure", id=sid, device=self.psu, channel=self.ch)
        self.add(
            "assert",
            id=f"{sid}_max",
            var=f"{sid}.current",
            compare="le",
            value=hi,
            criterion_id=crit,
            message=f"input current above {hi * 1000:.0f} mA",
        )

    def take(self) -> list[PlanStep]:
        out, self.items = self.items, []
        return out


def _regex(text: str) -> str:
    out = []
    for ch in text:
        out.append("\\" + ch if ch in r".^$*+?{}[]\|()" else ch)
    return "".join(out)


def snb_plan(basis: TestBasis, bench: BenchInfo, current_limit: float) -> PlanSpec:
    def first(kind: str) -> Any:
        devices = bench.of_type(kind)
        if not devices:
            raise ModelError(
                f"FAKE MODEL: the bench has no {kind}; the canned SN-B plan needs one."
            )
        return devices[0]

    rev = basis.revision if basis.revision in RELEASES else "B"
    release = RELEASES[rev]
    psu, uart = first("psu"), first("serial")
    dmms = bench.of_type("dmm")
    dmm_id = dmms[0].id if dmms else "dmm1"  # cases that need it are untestable without one
    s = _Steps(psu.id, psu.channels[0] if psu.channels else "ch1", dmm_id, uart.id, current_limit)
    cases: dict[str, tuple[str, list[PlanStep]]] = {}

    s.cold(9.0)
    s.expect("boot_9v", BOOT_TEXT, BOOT_WAIT_MS, "REQ-PWR-01a")
    s.off()
    s.cold(16.0)
    s.expect("boot_16v", BOOT_TEXT, BOOT_WAIT_MS, "REQ-PWR-01b")
    s.off()
    cases["REQ-PWR-01"] = ("Power up at 9.0 V and at 16.0 V; expect the boot line", s.take())

    s.cold(12.0)
    s.add("wait", duration_ms=1000)
    s.volts("v5v0", "TP_5V0", 4.85, 5.15, "REQ-PWR-02a")
    s.off()
    cases["REQ-PWR-02"] = ("5 V rail at 12.0 V input", s.take())

    s.cold(12.0)
    s.add("wait", duration_ms=1000)
    s.volts("v3v3", "TP_3V3", 3.20, 3.40, "REQ-PWR-03a")
    s.off()
    cases["REQ-PWR-03"] = ("3.3 V rail at 12.0 V input", s.take())

    s.cold(12.0)
    s.expect("boot", BOOT_TEXT, BOOT_WAIT_MS, None)
    s.write("mode idle")
    s.expect("idle_ack", "MODE IDLE", 1000, None)
    s.add("wait", duration_ms=500)
    s.amps("i_idle", 0.040, "REQ-PWR-04a")
    s.off()
    cases["REQ-PWR-04"] = ("Input current in idle mode at 12.0 V", s.take())

    s.cold(12.0)
    s.expect("boot", BOOT_TEXT, BOOT_WAIT_MS, None)
    s.write("mode active")
    s.expect("active_ack", "MODE ACTIVE", 1000, None)
    s.add("wait", duration_ms=500)
    s.amps("i_active", 0.090, "REQ-PWR-05a")
    s.off()
    cases["REQ-PWR-05"] = ("Input current in active mode at 12.0 V", s.take())

    s.cold(9.0)
    s.add("wait", duration_ms=1000)
    s.volts("v5v0_9v", "TP_5V0", 4.85, 5.15, "REQ-PWR-06a")
    s.volts("v3v3_9v", "TP_3V3", 3.20, 3.40, "REQ-PWR-06b")
    s.write("mode active")
    s.add("wait", duration_ms=2000)
    s.write("selftest")
    s.expect("alive_9v", "SELFTEST PASS", 1000, "REQ-PWR-06c")
    s.off()
    cases["REQ-PWR-06"] = ("Rails and no reset at the minimum input of 9.0 V", s.take())

    s.cold(16.0)
    s.add("wait", duration_ms=1000)
    s.volts("v5v0_16v", "TP_5V0", 4.85, 5.15, "REQ-PWR-07a")
    s.volts("v3v3_16v", "TP_3V3", 3.20, 3.40, "REQ-PWR-07b")
    s.off()
    cases["REQ-PWR-07"] = ("Rails at the maximum input of 16.0 V", s.take())

    s.cold(12.0)
    s.expect("boot", BOOT_TEXT, 500, "REQ-BOOT-01a")
    s.off()
    cases["REQ-BOOT-01"] = ("Boot line within 500 ms of power-up", s.take())

    s.cold(12.0)
    s.expect("boot", BOOT_TEXT, BOOT_WAIT_MS, None)
    s.write("selftest")
    s.expect("selftest", "SELFTEST PASS", 1000, "REQ-SNS-01a")
    s.off()
    cases["REQ-SNS-01"] = ("Selftest answer within 1 s", s.take())

    s.cold(12.0)
    s.expect("boot", BOOT_TEXT, BOOT_WAIT_MS, None)
    s.write("mode active")
    s.expect("ack_active", "MODE ACTIVE", 1000, "REQ-SNS-02a")
    s.write("mode idle")
    s.expect("ack_idle", "MODE IDLE", 1000, "REQ-SNS-02b")
    s.off()
    cases["REQ-SNS-02"] = ("Mode commands and their answers", s.take())

    s.cold(12.0)
    s.expect("boot", BOOT_TEXT, BOOT_WAIT_MS, None)
    s.write("version")
    s.expect("version", f"SN-B fw {release}", 1000, "REQ-FW-01a", exact=True)
    s.off()
    cases["REQ-FW-01"] = (f"Firmware version is the {release} release", s.take())

    testable = {r.id for r in basis.requirements if r.testable}
    return PlanSpec(
        name=f"snb-rev{rev}-validation",
        description=f"SN-B revision {rev}: rails, input current, boot, selftest, modes and "
        f"firmware release against SN-B-REQ {REQ_VERSIONS[rev]}",
        cases=[
            PlanCase(id=rid, requirement_id=rid, description=desc, steps=steps)
            for rid, (desc, steps) in cases.items()
            if rid in testable
        ],
    )


# ------------------------------------------------------------------ the model interface
@dataclass
class FakeModel:
    label: str = LABEL
    fake: bool = True
    usage: Usage = field(default_factory=Usage)
    current_limit: float = 0.25

    def extract(self, docs: list[Document], bench: BenchInfo) -> TestBasis:
        self.usage.calls += 1
        text = "\n".join(d.text for d in docs)
        if "SN-B" not in text:
            raise ModelError(
                "FAKE MODEL only knows the SN-B sensor node. Use a real API key for other boards."
            )
        return snb_test_basis(snb_revision(docs))

    def use_documents(self, docs: list[Document]) -> None:
        """The canned answers read no documents."""

    def plan(self, basis: TestBasis, bench: BenchInfo, limits: dict[str, str]) -> PlanSpec:
        self.usage.calls += 1
        try:
            ilim = min(self.current_limit, float(limits.get("imax", self.current_limit)))
        except ValueError:
            ilim = self.current_limit
        self._last = snb_plan(basis, bench, ilim)
        return self._last

    def replan(self, problems: list[str]) -> PlanSpec:
        raise ModelError(
            "FAKE MODEL has no other plan to offer; the guards rejected the canned plan:\n  "
            + "\n  ".join(problems)
        )

    def hypotheses(self, failures: str) -> HypothesisSet:
        """Rule-based hypotheses for the SN-B failure modes the documents make plausible. The
        `failures` text carries the measured values (see analyse.failure_brief)."""
        self.usage.calls += 1
        out: list[Hypothesis] = []
        for block in failures.split("\n\n"):
            head = block.strip().splitlines()[0] if block.strip() else ""
            rid = head.split()[0].rstrip(":") if head else ""
            if rid:
                out.append(_snb_hypothesis(rid, block, failures))
        return HypothesisSet(hypotheses=out)


def _value(block: str, key: str) -> str | None:
    for line in block.splitlines():
        line = line.strip()
        if line.startswith(f"{key}:"):
            return line.split(":", 1)[1].strip()
    return None


def _number(text: str | None) -> float | None:
    try:
        return float(text) if text is not None else None
    except ValueError:
        return None


UVLO_TEXT = (
    "the enable divider R3/R4 (100 kΩ / 18.2 kΩ) is documented to set the undervoltage lockout "
    "of U1 to 8.0 V, and U1 operates from 6.5 V; even after up to 0.40 V across D1 the "
    "converter sees about 8.6 V. A lockout threshold above 9.0 V would explain it: a lower R4 "
    "or a higher R3 than documented raises the threshold."
)


def _snb_hypothesis(rid: str, block: str, everything: str) -> Hypothesis:
    failed = _value(block, "failed check") or ""
    measured = _value(block, "measured") or "no value"
    condition = _value(block, "condition") or ""
    value = _number(_value(block, "measured value"))
    point = failed.split(" at ", 1)[1] if " at " in failed else ""
    if "TP_3V3" in point and value is not None and value >= 1.0:
        same = ""
        if rid != "REQ-PWR-03" and "REQ-PWR-03:" in everything:
            same = (
                " It matches the low value at nominal input (REQ-PWR-03), so the error does not "
                "depend on the input voltage."
            )
        return Hypothesis(
            requirement_id=rid,
            text=(
                f"TP_3V3 measured {measured} ({condition}), below the 3.20 V limit and below "
                "the LD33 datasheet minimum output of 3.234 V. With U2 fed from the 5 V rail, "
                "LD33 has about 1.7 V of headroom against its 350 mV maximum dropout, so "
                "dropout is unlikely. A regulator outside its own datasheet range points at the "
                "fitted part, for example a different output-voltage variant of U2, or at an "
                f"excess load on +3V3.{same}"
            ),
            next_check="Read the marking on U2 and compare it with LD33; then measure TP_3V3 "
            "with U3 and U4 unpowered to separate the regulator from the load.",
        )
    board_off = (value is not None and value < 1.0 and point in ("TP_5V0", "TP_3V3")) or (
        "boot ok" in measured and "VIN 9.0 V" in condition
    )
    if board_off:
        what = f"{point} measured {measured}" if point.startswith("TP_") else "no boot line came"
        return Hypothesis(
            requirement_id=rid,
            text=f"At 9.0 V input {what}: the board did not start. Yet {UVLO_TEXT}",
            next_check="Measure R3 and R4 on the board, then raise the input from 8.0 V in "
            "0.1 V steps and note the voltage at which TP_5V0 comes up.",
        )
    if "TP_5V0" in point:
        return Hypothesis(
            requirement_id=rid,
            text=(
                f"TP_5V0 measured {measured} ({condition}). R1/R2 (52.3 kΩ / 10.0 kΩ) set "
                "0.8 × (1 + R1/R2) = 4.98 V and BK5-1A is accurate to ± 2 %, so a value "
                "outside 4.85 V to 5.15 V points at the feedback divider or the converter's "
                "input headroom."
            ),
            next_check="Measure R1 and R2 and the voltage at U1.VIN under the same condition.",
        )
    return Hypothesis(
        requirement_id=rid,
        text=f"{failed or rid} measured {measured} ({condition}), outside the documented "
        "limit. The documents give no specific cause for this deviation.",
        next_check="Repeat the measurement and compare it with the schematic values.",
    )

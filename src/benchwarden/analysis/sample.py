"""The built-in samples of the Trace Triage tool (docs/tools/TRACE_TRIAGE.md §6).

`SAMPLES` is the gallery (id, title, one-line story, file names) and `sample_inputs(case)`
returns a sample's four inputs as text, made here, so opening a sample in the browser needs no
download: a failing and a passing trace (Vector ASC, 500 kbit/s), a DBC and a JUnit log.
`sample_inputs()` is the brown-out sample. Everything is synthetic (no OEM content) and
deterministic: times are whole microseconds and values whole raw numbers, so the text is
identical on every platform. Times below are seconds from the trace start.

**`brownout`** (20 s from 2026-10-10 09:00:00):

- `EngineStatus` (0x100, 10 ms, EngineECU): AliveCounter (4 bit), EngineState (0 OFF, 1 CRANK,
  2 RUN), Checksum (8 bit, sum of the other bytes);
- `BatteryMonitor` (0x1A0, 20 ms, PowerMgmt): BattVoltage (0.01 V);
- `BrakeStatus` (0x200, 20 ms, BrakeCtrl): Pressure (0 to 200 bar, 255 = Invalid),
  AliveCounter;
- `DoorStatus` (0x3A0, 50 ms, BodyCtrl): DriverDoor;
- `EngineBoot` (0x6A0, sent once at start-up, EngineECU): SwVersion.

The test cranks at 12.0 s: the supply sags from 12.6 V to 10.0 V by 12.1 s. In the failing
run it falls to 6.4 V at 12.25 s; EngineECU sends its last frame at 12.29 s, its boot frame at
12.80 s, and the counter restarts at 0 (EngineState stays OFF); BrakeCtrl reports Pressure 255
from 12.40 s to 13.10 s; `check_engine_running` fails at 12.60 s. In the passing run the supply
only falls to 8.6 V, the engine reaches RUN at 12.70 s and nothing resets.

**`busoff`** (15 s from 2026-10-11 14:00:00):

- `WheelSpeed` (0x0C8, 20 ms, ChassisCtrl): WheelSpeedFL, WheelSpeedFR (0.01 km/h),
  AliveCounter;
- `ChassisStatus` (0x0D0, 100 ms, ChassisCtrl): EscState (0 Standby, 1 Active), AliveCounter;
- `EngineStatus` (0x100, 10 ms, EngineECU): EngineSpeed (0.25 rpm), AliveCounter;
- `BrakeStatus` (0x200, 20 ms, BrakeCtrl): Pressure (bar), AliveCounter;
- `DoorStatus` (0x3A0, 50 ms, BodyCtrl): DriverDoor.

The car accelerates from 1.0 s to 30 km/h at 7.0 s. In the failing run 32 error frames, 4 ms
apart, hit the bus from 8.000 s to 8.124 s (32 errors of +8 each take a transmitter's error
counter to 256, bus-off); ChassisCtrl sends its last frame at 7.98 s and nothing after, while
the other nodes carry on; `check_wheel_speed` fails at 8.60 s. The passing run has no error
frames and WheelSpeed runs to the end.

**`flash`** (10 s from 2026-10-12 10:00:00, recorded after the flash):

- `BmsStatus` (0x2F0, 100 ms, BatteryMgmt): PackVoltage (0.1 V), BmsState (0 INIT, 1 STANDBY,
  2 READY), AliveCounter;
- `BmsLimits` (0x2F1, 100 ms, BatteryMgmt): MaxChargeCurrent, MaxDischargeCurrent (0.1 A);
- `ChargerStatus` (0x310, 100 ms, OnBoardCharger): ChargeCurrent (0.1 A), AliveCounter;
- `BmsBoot` (0x6F0, sent once at start-up, BatteryMgmt): SwMajor, SwMinor, SwPatch.

The test log flashes the BMS (`flash_bms_firmware`, ending at 0.0 s), waits for READY (reached
at 0.52 s) and fails `check_bms_limits` at 2.00 s. The new firmware (2.0.0) never sends
BmsLimits and the charger stays at 0 A; the passing run (firmware 1.4.2) sends BmsLimits every
100 ms from 0.52 s and the charger ramps to 16 A from 1.0 s to 2.0 s.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass

from benchwarden.analysis.errors import AnalysisError

__all__ = [
    "SAMPLES",
    "Sample",
    "SampleInputs",
    "sample_inputs",
    "sample_trace",
    "samples_json",
]

S = 1_000_000  # microseconds per second: all times are integers until they are written
CRANK = 12 * S
DATE = "Sat Oct 10 09:00:00.000 2026"
SW_VERSION = bytes((0x01, 0x02, 0x03, 0x00))
ERROR = -1  # the id of an error frame in a frame list

# (time µs, order at equal times, id or ERROR, payload)
Frames = list[tuple[int, int, int, bytes]]

DBC = """VERSION "trace-triage-sample-1"

NS_ :

BS_:

BU_: EngineECU PowerMgmt BrakeCtrl BodyCtrl Tester

BO_ 256 EngineStatus: 8 EngineECU
 SG_ AliveCounter : 0|4@1+ (1,0) [0|15] "" Tester
 SG_ EngineState : 8|2@1+ (1,0) [0|2] "" Tester
 SG_ Checksum : 56|8@1+ (1,0) [0|255] "" Tester

BO_ 416 BatteryMonitor: 2 PowerMgmt
 SG_ BattVoltage : 0|16@1+ (0.01,0) [0|20] "V" Tester

BO_ 512 BrakeStatus: 2 BrakeCtrl
 SG_ Pressure : 0|8@1+ (1,0) [0|200] "bar" Tester
 SG_ AliveCounter : 8|4@1+ (1,0) [0|15] "" Tester

BO_ 928 DoorStatus: 1 BodyCtrl
 SG_ DriverDoor : 0|1@1+ (1,0) [0|1] "" Tester

BO_ 1696 EngineBoot: 4 EngineECU
 SG_ SwVersion : 0|32@1+ (1,0) [0|0] "" Tester

CM_ "Synthetic sample of the BenchWarden Trace Triage tool (no third-party content).";
BA_DEF_ BO_ "GenMsgCycleTime" INT 0 65535;
BA_DEF_DEF_ "GenMsgCycleTime" 0;
BA_ "GenMsgCycleTime" BO_ 256 10;
BA_ "GenMsgCycleTime" BO_ 416 20;
BA_ "GenMsgCycleTime" BO_ 512 20;
BA_ "GenMsgCycleTime" BO_ 928 50;
VAL_ 256 EngineState 0 "OFF" 1 "CRANK" 2 "RUN" ;
VAL_ 512 Pressure 255 "Invalid" ;
VAL_ 928 DriverDoor 0 "Closed" 1 "Open" ;
"""

JUNIT = """<?xml version="1.0" encoding="UTF-8"?>
<testsuites>
  <testsuite name="EngineStart_BrownOut" tests="3" failures="1" errors="0" skipped="0"
             timestamp="2026-10-10T09:00:00" time="12.600">
    <testcase classname="EngineStart" name="power_on"
              timestamp="2026-10-10T09:00:00.000" time="1.000"/>
    <testcase classname="EngineStart" name="crank_engine"
              timestamp="2026-10-10T09:00:12.000" time="0.500"/>
    <testcase classname="EngineStart" name="check_engine_running"
              timestamp="2026-10-10T09:00:12.500" time="0.100">
      <failure message="EngineState != RUN" type="AssertionError">
        EngineState was OFF (0), expected RUN (2).
      </failure>
    </testcase>
  </testsuite>
</testsuites>
"""


@dataclass(frozen=True, slots=True)
class SampleInputs:
    """A sample's inputs, as text, with the file names the tool shows."""

    trace: str
    reference: str
    dbc: str
    test_log: str
    trace_name: str = "failing_run.asc"
    reference_name: str = "passing_run.asc"
    dbc_name: str = "powertrain.dbc"
    test_log_name: str = "junit.xml"
    fmt: str = "asc"
    test_log_fmt: str = "junit"
    bitrate: int = 500_000

    def as_kwargs(self) -> dict[str, str | int]:
        """The keyword arguments of `analyze_failure` for this sample. Pure."""
        return {
            "trace": self.trace,
            "fmt": self.fmt,
            "dbc": self.dbc,
            "reference": self.reference,
            "reference_fmt": self.fmt,
            "test_log": self.test_log,
            "test_log_fmt": self.test_log_fmt,
            "bitrate": self.bitrate,
            "trace_name": self.trace_name,
            "dbc_name": self.dbc_name,
            "reference_name": self.reference_name,
            "test_log_name": self.test_log_name,
        }


def _asc(date: str, frames: Frames) -> str:
    """Frames as Vector ASC text on channel 1 (an id of ERROR writes an error frame)."""
    lines = [
        f"date {date}",
        "base hex  timestamps absolute",
        "internal events logged",
        f"Begin Triggerblock {date}",
        "   0.000000 Start of measurement",
    ]
    for t, _, can_id, data in sorted(frames):
        stamp = f"{t // S}.{t % S:06d}"
        if can_id == ERROR:
            lines.append(f"{stamp:>11} 1  ErrorFrame")
        else:
            body = f"{len(data)} {data.hex(' ').upper()}".rstrip()
            lines.append(f"{stamp:>11} 1  {can_id:<15X} Rx   d {body}")
    lines.append("End TriggerBlock")
    return "\n".join(lines) + "\n"


# ------------------------------------------------------------------ brownout
def _volts(t: int, failing: bool) -> int:
    """BattVoltage in 0.01 V at `t` µs."""
    if t < CRANK:
        return 1260
    if t < CRANK + 100_000:  # the crank sag: 0.52 V per 20 ms, never a 2 V step
        return 1260 - (2600 * (t - CRANK)) // S
    if t < CRANK + 250_000:
        return 1000
    if t < CRANK + 400_000:
        return 640 if failing else 860
    if t < 13 * S:
        return 1050 if failing else 1350
    return 1260 if failing else 1400


def _pressure(t: int, failing: bool) -> int:
    """Brake pressure in bar at `t` µs (255: invalid)."""
    if failing and 12_400_000 <= t < 13_100_000:
        return 255
    if t < 11_500_000:
        return 0
    if t < 11_900_000:
        return (100 * (t - 11_500_000)) // S
    if t < 13_500_000:
        return 40
    if t < 13_900_000:
        return 40 - (100 * (t - 13_500_000)) // S
    return 0


def _frames(failing: bool, duration: int) -> Frames:
    """(time µs, order at equal times, id, payload) of every frame."""
    out: Frames = [(0, 0, 0x6A0, SW_VERSION)]
    for k in range(duration // 10_000):
        t = k * 10_000
        if failing and 12_300_000 <= t < 12_800_000:
            continue  # EngineECU is resetting
        restarted = failing and t >= 12_800_000
        counter = ((k - 1280) if restarted else k) % 16
        if restarted or t < CRANK:
            state = 0
        elif failing or t < 12_700_000:
            state = 1
        else:
            state = 2
        body = bytes((counter, state, 0, 0, 0, 0, 0))
        out.append((t, 1, 0x100, body + bytes(((sum(body) + 0x5A) & 0xFF,))))
    if failing:
        out.append((12_800_000, 0, 0x6A0, SW_VERSION))  # the boot frame comes first
    for j in range(duration // 20_000):
        t = 10_000 + j * 20_000
        if t < duration:
            out.append((t, 1, 0x1A0, _volts(t, failing).to_bytes(2, "little")))
        t = j * 20_000
        out.append((t, 1, 0x200, bytes((_pressure(t, failing), j % 16))))
    for j in range(duration // 50_000):
        out.append((30_000 + j * 50_000, 1, 0x3A0, b"\x00"))
    return out


def sample_trace(*, failing: bool, duration_s: float = 20.0) -> str:
    """The brown-out sample's failing or passing run as Vector ASC text (`duration_s` longer
    than 20 s gives a larger trace with the same events, for performance runs). Pure."""
    return _asc(DATE, _frames(failing, round(duration_s * S)))


# ------------------------------------------------------------------ busoff
BUSOFF_DATE = "Sun Oct 11 14:00:00.000 2026"
BUSOFF_END = 15 * S
BURST = 8 * S  # the first error frame
BURST_FRAMES = 32
BURST_STEP = 4_000

BUSOFF_DBC = """VERSION "trace-triage-sample-busoff-1"

NS_ :

BS_:

BU_: ChassisCtrl EngineECU BrakeCtrl BodyCtrl Tester

BO_ 200 WheelSpeed: 5 ChassisCtrl
 SG_ WheelSpeedFL : 0|16@1+ (0.01,0) [0|300] "km/h" Tester
 SG_ WheelSpeedFR : 16|16@1+ (0.01,0) [0|300] "km/h" Tester
 SG_ AliveCounter : 32|4@1+ (1,0) [0|15] "" Tester

BO_ 208 ChassisStatus: 2 ChassisCtrl
 SG_ EscState : 0|1@1+ (1,0) [0|1] "" Tester
 SG_ AliveCounter : 8|4@1+ (1,0) [0|15] "" Tester

BO_ 256 EngineStatus: 3 EngineECU
 SG_ EngineSpeed : 0|16@1+ (0.25,0) [0|8000] "rpm" Tester
 SG_ AliveCounter : 16|4@1+ (1,0) [0|15] "" Tester

BO_ 512 BrakeStatus: 2 BrakeCtrl
 SG_ Pressure : 0|8@1+ (1,0) [0|200] "bar" Tester
 SG_ AliveCounter : 8|4@1+ (1,0) [0|15] "" Tester

BO_ 928 DoorStatus: 1 BodyCtrl
 SG_ DriverDoor : 0|1@1+ (1,0) [0|1] "" Tester

CM_ "Synthetic sample of the BenchWarden Trace Triage tool (no third-party content).";
BA_DEF_ BO_ "GenMsgCycleTime" INT 0 65535;
BA_DEF_DEF_ "GenMsgCycleTime" 0;
BA_ "GenMsgCycleTime" BO_ 200 20;
BA_ "GenMsgCycleTime" BO_ 208 100;
BA_ "GenMsgCycleTime" BO_ 256 10;
BA_ "GenMsgCycleTime" BO_ 512 20;
BA_ "GenMsgCycleTime" BO_ 928 50;
VAL_ 208 EscState 0 "Standby" 1 "Active" ;
VAL_ 928 DriverDoor 0 "Closed" 1 "Open" ;
"""

BUSOFF_JUNIT = """<?xml version="1.0" encoding="UTF-8"?>
<testsuites>
  <testsuite name="WheelSpeed_Plausibility" tests="3" failures="1" errors="0" skipped="0"
             timestamp="2026-10-11T14:00:00" time="8.600">
    <testcase classname="WheelSpeed" name="power_on"
              timestamp="2026-10-11T14:00:00.000" time="1.000"/>
    <testcase classname="WheelSpeed" name="accelerate_to_30_kph"
              timestamp="2026-10-11T14:00:01.000" time="6.000"/>
    <testcase classname="WheelSpeed" name="check_wheel_speed"
              timestamp="2026-10-11T14:00:08.500" time="0.100">
      <failure message="WheelSpeed timeout" type="AssertionError">
        No WheelSpeed (0x0C8) frame for 500 ms; expected a 20 ms cycle.
      </failure>
    </testcase>
  </testsuite>
</testsuites>
"""


def _speed(t: int) -> int:
    """Wheel speed in 0.01 km/h at `t` µs: standstill, a ramp from 1 s to 7 s, 30 km/h."""
    if t < S:
        return 0
    if t < 7 * S:
        return (3000 * (t - S)) // (6 * S)
    return 3000


def _busoff_frames(failing: bool) -> Frames:
    out: Frames = []
    silent = BURST if failing else BUSOFF_END  # ChassisCtrl sends nothing from here on
    for k in range(BUSOFF_END // 10_000):
        t = k * 10_000
        rpm = 3200 if t < S else 3200 + (2800 * min(t - S, 6 * S)) // (6 * S)
        out.append((t, 1, 0x100, rpm.to_bytes(2, "little") + bytes((k % 16,))))
    for j in range(BUSOFF_END // 20_000):
        t = j * 20_000
        if t < silent:
            v = _speed(t).to_bytes(2, "little")
            out.append((t, 1, 0x0C8, v + v + bytes((j % 16,))))
        out.append((t, 1, 0x200, bytes((0, j % 16))))
    for j in range(BUSOFF_END // 100_000):
        t = 50_000 + j * 100_000
        if t < silent:
            out.append((t, 1, 0x0D0, bytes((1 if t >= S else 0, j % 16))))
    for j in range(BUSOFF_END // 50_000):
        out.append((30_000 + j * 50_000, 1, 0x3A0, b"\x00"))
    if failing:
        out += [(BURST + i * BURST_STEP, 0, ERROR, b"") for i in range(BURST_FRAMES)]
    return out


# ------------------------------------------------------------------ flash
FLASH_DATE = "Mon Oct 12 10:00:00.000 2026"
FLASH_END = 10 * S
READY = 520_000  # BmsState READY, and the passing run's first BmsLimits

FLASH_DBC = """VERSION "trace-triage-sample-flash-1"

NS_ :

BS_:

BU_: BatteryMgmt OnBoardCharger Tester

BO_ 752 BmsStatus: 4 BatteryMgmt
 SG_ PackVoltage : 0|16@1+ (0.1,0) [0|800] "V" Tester
 SG_ BmsState : 16|2@1+ (1,0) [0|2] "" Tester
 SG_ AliveCounter : 24|4@1+ (1,0) [0|15] "" Tester

BO_ 753 BmsLimits: 4 BatteryMgmt
 SG_ MaxChargeCurrent : 0|16@1+ (0.1,0) [0|500] "A" Tester
 SG_ MaxDischargeCurrent : 16|16@1+ (0.1,0) [0|500] "A" Tester

BO_ 784 ChargerStatus: 3 OnBoardCharger
 SG_ ChargeCurrent : 0|16@1+ (0.1,0) [0|50] "A" Tester
 SG_ AliveCounter : 16|4@1+ (1,0) [0|15] "" Tester

BO_ 1776 BmsBoot: 3 BatteryMgmt
 SG_ SwMajor : 0|8@1+ (1,0) [0|0] "" Tester
 SG_ SwMinor : 8|8@1+ (1,0) [0|0] "" Tester
 SG_ SwPatch : 16|8@1+ (1,0) [0|0] "" Tester

CM_ "Synthetic sample of the BenchWarden Trace Triage tool (no third-party content).";
BA_DEF_ BO_ "GenMsgCycleTime" INT 0 65535;
BA_DEF_DEF_ "GenMsgCycleTime" 0;
BA_ "GenMsgCycleTime" BO_ 752 100;
BA_ "GenMsgCycleTime" BO_ 753 100;
BA_ "GenMsgCycleTime" BO_ 784 100;
VAL_ 752 BmsState 0 "INIT" 1 "STANDBY" 2 "READY" ;
"""

FLASH_JUNIT = """<?xml version="1.0" encoding="UTF-8"?>
<testsuites>
  <testsuite name="BMS_Flash_Update" tests="4" failures="1" errors="0" skipped="1"
             timestamp="2026-10-12T09:59:15" time="47.000">
    <testcase classname="BmsFlash" name="flash_bms_firmware"
              timestamp="2026-10-12T09:59:15.000" time="45.000"/>
    <testcase classname="BmsFlash" name="wait_for_bms_ready"
              timestamp="2026-10-12T10:00:00.000" time="0.600"/>
    <testcase classname="BmsFlash" name="check_bms_limits"
              timestamp="2026-10-12T10:00:00.600" time="1.400">
      <failure message="BmsLimits not received" type="AssertionError">
        No BmsLimits (0x2F1) frame within 1.4 s after READY; expected a 100 ms cycle.
      </failure>
    </testcase>
    <testcase classname="BmsFlash" name="start_charging"
              timestamp="2026-10-12T10:00:02.000" time="0.000">
      <skipped message="check_bms_limits failed"/>
    </testcase>
  </testsuite>
</testsuites>
"""


def _flash_frames(failing: bool) -> Frames:
    version = (2, 0, 0) if failing else (1, 4, 2)
    out: Frames = [(0, 0, 0x6F0, bytes(version))]
    for j in range(FLASH_END // 100_000):
        t = 20_000 + j * 100_000
        state = 0 if t < 300_000 else 1 if t < READY else 2
        out.append((t, 1, 0x2F0, (3960).to_bytes(2, "little") + bytes((state, j % 16))))
        t = READY + j * 100_000
        if not failing and t < FLASH_END:
            out.append((t, 1, 0x2F1, (320).to_bytes(2, "little") + (1500).to_bytes(2, "little")))
        t = 50_000 + j * 100_000
        amps = 0 if failing or t < S else min(160, (160 * (t - S)) // S)
        out.append((t, 1, 0x310, amps.to_bytes(2, "little") + bytes((j % 16,))))
    return out


# ------------------------------------------------------------------ the catalogue
@dataclass(frozen=True, slots=True)
class Sample:
    """One sample of the gallery: `id` for `sample_inputs`, a title, a one-line story for an
    engineer, and the file names of its inputs (failing run, passing run, DBC, test log)."""

    id: str
    title: str
    story: str
    files: tuple[str, str, str, str]


def _inputs(
    date: str, frames: Callable[[bool], Frames], dbc: str, log: str, name: str
) -> SampleInputs:
    return SampleInputs(
        trace=_asc(date, frames(True)),
        reference=_asc(date, frames(False)),
        dbc=dbc,
        test_log=log,
        dbc_name=name,
    )


_MAKERS: dict[str, Callable[[], SampleInputs]] = {
    "brownout": lambda: SampleInputs(
        trace=sample_trace(failing=True),
        reference=sample_trace(failing=False),
        dbc=DBC,
        test_log=JUNIT,
    ),
    "busoff": lambda: _inputs(BUSOFF_DATE, _busoff_frames, BUSOFF_DBC, BUSOFF_JUNIT, "chassis.dbc"),
    "flash": lambda: _inputs(FLASH_DATE, _flash_frames, FLASH_DBC, FLASH_JUNIT, "bms.dbc"),
}


def _files(dbc_name: str) -> tuple[str, str, str, str]:
    return ("failing_run.asc", "passing_run.asc", dbc_name, "junit.xml")


SAMPLES: tuple[Sample, ...] = (
    Sample(
        "brownout",
        "Brown-out reset while cranking",
        "The supply sags to 6.4 V during the crank, EngineECU resets and check_engine_running "
        "fails; in the passing run the supply only dips to 8.6 V.",
        _files("powertrain.dbc"),
    ),
    Sample(
        "busoff",
        "Error burst, then WheelSpeed goes silent",
        "32 error frames hit the bus at 8.0 s, ChassisCtrl never sends WheelSpeed again and "
        "check_wheel_speed fails; the passing run has no error frames.",
        _files("chassis.dbc"),
    ),
    Sample(
        "flash",
        "BmsLimits missing after a firmware flash",
        "After flash_bms_firmware the BMS runs software 2.0.0 and never sends BmsLimits, so "
        "check_bms_limits fails; the old 1.4.2 sent it every 100 ms.",
        _files("bms.dbc"),
    ),
)


def sample_inputs(case: str = "brownout") -> SampleInputs:
    """The inputs of sample `case` (an id of `SAMPLES`; default the brown-out sample): failing
    and passing ASC traces, the DBC and the JUnit log. Raises `AnalysisError` for an unknown
    id. Pure; builds up to about 9 000 lines of text."""
    maker = _MAKERS.get(case) if isinstance(case, str) else None
    if maker is None:
        raise AnalysisError(
            f"There is no sample named {case!r}.",
            hint=f"The samples are: {', '.join(s.id for s in SAMPLES)}.",
        )
    return maker()


def samples_json() -> str:
    """schemas/analysis/samples.json: `[{id, title, story}]` of `SAMPLES`, in order. Pure."""
    rows = [{"id": s.id, "title": s.title, "story": s.story} for s in SAMPLES]
    return json.dumps(rows, indent=2, ensure_ascii=False) + "\n"

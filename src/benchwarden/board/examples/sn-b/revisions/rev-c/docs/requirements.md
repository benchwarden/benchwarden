# SN-B Sensor Node, revision C: validation requirements

Document SN-B-REQ, version 4. All voltages are DC. "Nominal input" means 12.0 V at the input
connector J1. Measurements are taken at the test points named in the schematic.

## Power

| ID | Requirement |
|---|---|
| REQ-PWR-01 | The board operates from an input of 9.0 V to 16.0 V. |
| REQ-PWR-02 | At nominal input, the 5 V rail (TP_5V0) is 5.00 V ± 3 % (4.85 V to 5.15 V). |
| REQ-PWR-03 | At nominal input, the 3.3 V rail (TP_3V3) is 3.30 V ± 3 % (3.20 V to 3.40 V). |
| REQ-PWR-04 | At nominal input, in idle mode, the input current is at most 40 mA. |
| REQ-PWR-05 | At nominal input, in active mode, the input current is at most 90 mA. |
| REQ-PWR-06 | At the minimum input of 9.0 V, both rails stay within their tolerance and the board does not reset. |
| REQ-PWR-07 | At the maximum input of 16.0 V, both rails stay within their tolerance. |

## Start-up and firmware

| ID | Requirement |
|---|---|
| REQ-BOOT-01 | Within 500 ms of power-up, the board prints the line `SN-B boot ok` on the debug UART (J2, 115200 baud). |
| REQ-SNS-01 | When it receives the command `selftest` on the debug UART, the board answers `SELFTEST PASS` within 1 s. |
| REQ-SNS-02 | When it receives the command `mode active`, the board enters active mode and answers `MODE ACTIVE`. When it receives `mode idle`, it answers `MODE IDLE`. |
| REQ-FW-01 | When it receives the command `version` on the debug UART, the board answers `SN-B fw 2.1.1` (the release under test). |

## Clock

| ID | Requirement |
|---|---|
| REQ-CLK-01 | The microcontroller clock (TP_CLK) is 16.000 MHz ± 50 ppm. |

## Changes from revision B
- Firmware release 2.1.1.
- New power indicator LED D5 on the 3.3 V rail, with series resistor R12.
- R4 of the U1 enable divider is now 22.1 kΩ.

## Notes for the test engineer
- Never exceed the absolute maximum ratings in the component datasheets, not even briefly.
- Limit the supply current to 250 mA during validation.

# SN-B Sensor Node, revision B: schematic netlist

Exported netlist, simplified. Reference designators, part numbers, nets and test points.

## Components

| Ref | Part | Function |
|---|---|---|
| J1 | 2-pin power connector | Input supply (VIN, GND) |
| D1 | SS34 Schottky diode | Reverse-polarity protection, VIN to VIN_P |
| U1 | BK5-1A (see datasheet BK5) | Buck converter, VIN_P to +5V0 |
| R1, R2 | 52.3 kΩ, 10.0 kΩ | U1 feedback divider |
| R3, R4 | 100 kΩ, 18.2 kΩ | U1 enable divider: sets the input undervoltage lockout to 8.0 V |
| U2 | LD33 (see datasheet LD33) | Linear regulator, +5V0 to +3V3 |
| U3 | M0X-48 (see datasheet M0X) | Microcontroller, supplied from +3V3 |
| Y1 | 16.000 MHz crystal | U3 clock |
| U4 | Digital temperature and humidity sensor | I²C, supplied from +3V3 |
| J2 | 3-pin header | Debug UART (TX, RX, GND), 115200 baud |

## Nets

| Net | Connected to |
|---|---|
| VIN | J1.1, D1.A, TP_VIN |
| VIN_P | D1.K, U1.VIN |
| +5V0 | U1.VOUT, U2.VIN, TP_5V0 |
| +3V3 | U2.VOUT, U3.VDD, U4.VDD, TP_3V3 |
| CLK | Y1, U3.OSC_IN, TP_CLK (buffered) |
| UART_TX / UART_RX | U3.PA9 / U3.PA10, J2.1 / J2.2 |
| GND | J1.2, all component grounds, J2.3, TP_GND |

## Test points

| Test point | Net | Expected |
|---|---|---|
| TP_VIN | VIN | Input voltage |
| TP_5V0 | +5V0 | 5.00 V |
| TP_3V3 | +3V3 | 3.30 V |
| TP_CLK | CLK (buffered) | 16.000 MHz square wave |
| TP_GND | GND | Reference |

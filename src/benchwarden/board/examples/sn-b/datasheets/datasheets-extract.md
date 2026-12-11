# Datasheet extracts for the SN-B components

These are fictional parts written for this example. The values are typical for their kind.

## BK5-1A, 1 A synchronous buck converter

| Parameter | Min | Typ | Max | Unit |
|---|---|---|---|---|
| **Absolute maximum:** input voltage VIN | −0.3 | | 20.0 | V |
| Operating input voltage | 6.5 | | 18.0 | V |
| Output voltage (set by R1, R2) | | 0.8 × (1 + R1/R2) | | V |
| Output accuracy | −2 | | +2 | % |
| Dropout (VIN − VOUT) at 100 mA | | | 1.2 | V |
| Quiescent current | | 12 | 20 | mA |

## LD33, 300 mA low-dropout linear regulator, 3.3 V fixed output

| Parameter | Min | Typ | Max | Unit |
|---|---|---|---|---|
| **Absolute maximum:** input voltage | −0.3 | | 7.0 | V |
| Output voltage | 3.234 | 3.300 | 3.366 | V |
| Dropout voltage at 100 mA | | 250 | 350 | mV |
| Quiescent current | | 50 | 90 | µA |

## M0X-48, 32-bit microcontroller

| Parameter | Min | Typ | Max | Unit |
|---|---|---|---|---|
| **Absolute maximum:** supply voltage VDD | −0.3 | | 3.9 | V |
| Operating supply voltage | 3.0 | | 3.6 | V |
| Brown-out reset threshold (falling) | 2.85 | 2.90 | 2.95 | V |
| Supply current, idle (sleep, RTC running) | | 6 | 10 | mA |
| Supply current, active (48 MHz core, sensor polling) | | 38 | 50 | mA |
| UART baud rates | | 9600 to 921600 | | baud |

## SS34, 3 A Schottky diode

| Parameter | Min | Typ | Max | Unit |
|---|---|---|---|---|
| **Absolute maximum:** reverse voltage | | | 40 | V |
| Forward voltage at 100 mA | | 0.32 | 0.40 | V |

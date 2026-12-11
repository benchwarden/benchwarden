# ADR-0029: Real firmware in an emulator is the digital half of a simulated board

- **Status:** Accepted
- **Date:** 2026-11-11
- **Deciders:** project owner ("Reading 2 for now": an emulated real microcontroller before
  real instruments)

## Context

The MVP's Phase B asked for "real instruments". The owner chose to put a real microcontroller
in the loop first, emulated: the simulated SN-B board keeps its analog model (rails, undervoltage
lockout, currents, the two assembly faults), but its microcontroller becomes an emulator running
the real SN-B firmware. The validation flow then exercises real firmware behaviour (boot, UART
protocol, timing, version) with no hardware on anyone's desk, and the same firmware image flashes
a devkit later.

Candidates, as of November 2026:

- **Espressif's QEMU fork** (`esp-develop-9.2.2-20261109`): prebuilt for Linux, macOS (x86_64 and
  arm64) and Windows; emulates ESP32, ESP32-S3 and ESP32-C3 with UART, timers, flash, eFuse,
  RNG and TWAI/CAN. No GPIO matrix, ADC, I2C, SPI or Wi-Fi. UART0 can be served on a TCP port;
  with `wait=on` the guest only starts once a client is connected.
- **esp-emu** (Espressif's Rust emulator, Apache-2.0): ESP32-C3/C5/C6/H2/P4/S3 with GPIO, ADC
  (C3/C5/C6/H2), I2C, timers, Wi-Fi, a UART TCP bridge and a host control socket. Native builds
  for Linux and Apple Silicon only; on an Intel Mac it runs in Docker.
- **Wokwi** and **Velxio**: richer peripherals, but a cloud service with a token (Wokwi) or a
  self-hosted web app (Velxio, AGPL). Neither fits a `pip install` runtime.

## Decision

1. **The board keeps its model; the emulator replaces the firmware.** `sim.sensor_node` gains an
   optional `firmware:` wiring (`image`, `chip`, `emulator`, `executable`, `argv`,
   `boot_timeout`). With it, power-on starts the emulator process and power-off kills it, as a
   power cut would. The board is "booting" until the emulator's UART is connected and "running"
   from then on. The model answers nothing on the UART any more; it only follows `mode` commands
   for the current draw.
2. **The console stays `sim.serial`.** The firmware's UART0 is a TCP port the emulator serves;
   the board relays bytes both ways between that socket and the console the bench reads. Rails,
   current and the meter stay in the Python model, because neither emulator can be told "this
   rail is 3.17 V".
3. **QEMU is the default emulator, esp-emu the second target** through the same argv template.
   The templates live in `config/bench.py` (`EMULATORS`): QEMU with `-serial
   tcp:127.0.0.1:{uart_port},server=on,wait=on` and the Timer Group watchdog disabled; esp-emu
   with `--uart-tcp`. A bench file may override `executable` and `argv`; the placeholders are
   `{chip}`, `{image}` and `{uart_port}` and nothing else (checked at load).
4. **Process rules.** The emulator is started as an argv list, never a shell, with an
   environment of PATH only, its stdout and stderr in `emulator.log` in the board's data
   directory (nothing reaches BenchWarden's stdout, which stdio mode reserves for JSON-RPC).
   `drivers/sim/emulator.py` joins `drivers/actions.py` as the second module that starts
   processes (per-file ruff exception for S603). The flash image is copied, and gunzipped if
   packaged as `.bin.gz`, into the data directory once per bench start, so the firmware's own
   flash writes persist across power cycles and the packaged image is never modified.
5. **Failures never raise into the world tick.** A missing executable, an image that cannot be
   read, a process that exits early or one that does not open its UART within `boot_timeout`
   leave the board "booting" with a silent UART and an error the tests and `doctor` can read.
   `benchwarden validate` checks the image exists and the chip is one the emulator runs;
   `benchwarden doctor` checks the executable is on this host.
6. **The SN-B firmware** lives in `firmware/sn-b/` (ESP-IDF, C). It answers the SN-B-REQ
   protocol plus `version`. The image under test is built from the release-candidate tag
   (`2.1.0-rc1`), while SN-B-REQ v3 asks for release 2.1.0: a finding only real firmware can
   produce. The modelled firmware answers `2.1.0`, so the pure-simulation demo still passes it.
   The merged 2 MB flash image ships gzipped in the packaged example; it is built in Docker with
   `espressif/idf` (docs/EMULATION.md) and its SHA-256 is recorded next to it.
7. **Tests** use a stand-in emulator (`tests/fixtures/sim/fake_emulator.py`, Python) that speaks
   the firmware's protocol over the same TCP relay, so the driver is tested everywhere; the real
   QEMU run is an end-to-end test with the `emulator` marker, skipped when the binary is missing,
   and a CI job that installs it.

## Consequences

- `benchwarden board demo --firmware` validates SN-B with real firmware in the loop; without the
  flag nothing changes and `pip install` users need no emulator.
- Emulated time is not real time: boot latency under QEMU depends on the host. REQ-BOOT-01's
  500 ms is measured against the host clock and documented as such.
- Real instruments remain the next phase; the firmware image is ready to flash a devkit when a
  bench exists.

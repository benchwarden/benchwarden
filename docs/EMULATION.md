# Real firmware in the loop: the emulated board (ADR-0029)

The simulated SN-B board can run the **real SN-B firmware** in an ESP32 emulator instead of the
modelled firmware. The analog half of the board stays modelled (rails, undervoltage lockout,
currents, the two assembly faults); the digital half is an emulator process that BenchWarden
starts with the board's power and kills with it. Everything the bench sees on the debug UART then
comes from real firmware: boot output, protocol answers, timing, version string.

```
benchwarden board demo --firmware        # the SN-B example, firmware in QEMU (about 60 s)
```

## 1. What you need

| Piece | Where | Notes |
|---|---|---|
| Espressif's QEMU fork | https://github.com/espressif/qemu/releases (`esp-develop-9.2.2-20261109` or later) | prebuilt for Linux, macOS (x86_64 and arm64) and Windows. Unpack it and put `qemu/bin` on PATH, or set `executable` in the bench file. Verify the download against the release's `.sha256` file. |
| The firmware image | shipped: `firmware/sn-b-esp32.bin.gz` next to the example bench | a merged 2 MB flash image, built from `firmware/sn-b/` (section 4) |
| Python 3.11+ with BenchWarden | `pip install benchwarden` | no extra dependency: the relay is standard sockets |

`benchwarden doctor --bench bench-firmware.yaml` reports the emulator and the image before a run.

esp-emu (Espressif's newer Rust emulator, with GPIO and ADC models) works through the same
configuration with `emulator: esp-emu`; it ships for Linux and Apple Silicon only.

## 2. Bench file

```yaml
devices:
  snb:
    driver: sim.sensor_node
    sim:
      power: {psu: psu1, channel: ch1}
      serial: console
      dmm: dmm1
      firmware:
        image: firmware/sn-b-esp32.bin.gz   # .bin or .bin.gz, relative to this file
        chip: esp32                         # esp32 | esp32s3 | esp32c3 (QEMU)
        emulator: qemu                      # qemu | esp-emu
        executable: null                    # a name on PATH or a path; default per emulator
        argv: null                          # override of the arguments after argv[0]
        boot_timeout: 15s                   # process start + UART open
```

The argv template may use the placeholders `{chip}`, `{image}` and `{uart_port}`, filled in by
BenchWarden. The defaults (in `benchwarden.config.bench.EMULATORS`) are, for QEMU:

```
qemu-system-xtensa -nographic -machine {chip} -drive file={image},if=mtd,format=raw
  -serial tcp:127.0.0.1:{uart_port},server=on,wait=on -monitor none
  -global driver=timer.esp32.timg,property=wdt_disable,value=true
```

`wait=on` makes QEMU hold the guest until BenchWarden's relay is connected, so the first boot
bytes are never lost. The process runs as an argv list (never a shell) with an environment of
PATH only; its stdout and stderr go to `<data dir>/sim/<board>/emulator.log`.

## 3. What happens on the bench

1. The PSU output rises above the board's turn-on threshold: the board model starts the
   emulator, copies the flash image into the data directory (once per bench start, gunzipping
   it if needed), connects to the emulator's UART port and relays bytes both ways with the
   bench's console device. Until the relay is up the board is "booting" and UART input is lost,
   as on a real board.
2. The firmware boots and prints; the bench reads it with `serial.read` / `serial.expect` as
   with any board.
3. The PSU output drops: the process is killed. The next power-on starts a fresh process; the
   firmware's flash writes (NVS and the like) persist in the working copy of the image.

Failures never stop the bench: a missing emulator, an image that cannot be read or a process
that does not open its UART within `boot_timeout` leave the board "booting" with a silent UART
and an error in the log. The validation then fails the requirements that needed the UART, as it
should.

## 4. Building the firmware

`firmware/sn-b/` is a plain ESP-IDF project (C). Build it in Espressif's Docker image, so the
toolchain never touches your machine:

```bash
cd firmware/sn-b
docker run --rm -v "$PWD:/project" -w /project espressif/idf:latest bash -lc \
  'idf.py set-target esp32 && idf.py build && cd build && \
   esptool.py --chip esp32 merge_bin --fill-flash-size 2MB -o flash-2mb.bin @flash_args'
gzip -9 -n -c build/flash-2mb.bin > ../../examples/sensor-node-bench/firmware/sn-b-esp32.bin.gz
```

The same `flash-2mb.bin` flashes a real ESP32 devkit (`esptool.py write_flash 0x0
flash-2mb.bin`). The shipped image was built with ESP-IDF v6.1-dev (g586ca07720a); its hashes
are in `firmware/sn-b/README.md`.

## 5. Measured on a 2019 Intel MacBook (QEMU 9.2.2, esp-develop-20261109)

| Step | Time |
|---|---|
| process start to UART port open | 0.27 s |
| UART open to `SN-B boot ok` | 0.81 s |
| `selftest` to `SELFTEST PASS` | 0.29 s (the firmware's 300 ms) |
| `version`, `mode` answers | < 5 ms |

So an emulated boot takes about 1.1 s from power-on. **REQ-BOOT-01 (boot line within 500 ms)
fails under emulation**; that is the emulator's speed, not the firmware's. The report says so in
plain numbers; read it with that in mind. Every other verdict is the same as with the modelled
firmware, except REQ-FW-01: the shipped image is the release candidate (`SN-B fw 2.1.0-rc1`),
which the requirements (release 2.1.0) reject. That is the finding real firmware adds.

## 6. Limits

- QEMU models no ADC, GPIO matrix, I2C or Wi-Fi on the ESP32: rail voltages and currents stay in
  BenchWarden's model. esp-emu adds ADC and GPIO on the RISC-V chips; its host control socket is
  the way to drive them, not yet used here.
- Emulated time is host time. Timing requirements tighter than a few hundred milliseconds are
  not meaningful under emulation.
- One emulator process per board; one board per bench file today.

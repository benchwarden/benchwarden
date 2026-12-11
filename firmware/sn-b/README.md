# SN-B sensor node firmware (ESP32, ESP-IDF)

The firmware of the SN-B example board: the debug UART protocol of SN-B-REQ (`SN-B boot ok`,
`selftest`, `mode active|idle`, `version`). It runs in Espressif's QEMU on the simulated bench
(`benchwarden board demo --firmware`, docs/EMULATION.md) and flashes a real ESP32 devkit.

The build under test is the release candidate `2.1.0-rc1`, while SN-B-REQ v3 asks for release
2.1.0, so a validation against the requirements fails REQ-FW-01. That is deliberate: it is the
finding only real firmware can produce.

## Build (Docker, no toolchain on your machine)

```bash
docker run --rm -v "$PWD:/project" -w /project espressif/idf:latest bash -lc \
  'idf.py set-target esp32 && idf.py build && cd build && \
   esptool.py --chip esp32 merge_bin --fill-flash-size 2MB -o flash-2mb.bin @flash_args'
gzip -9 -n -c build/flash-2mb.bin > ../../examples/sensor-node-bench/firmware/sn-b-esp32.bin.gz
cp ../../examples/sensor-node-bench/firmware/sn-b-esp32.bin.gz \
   ../../src/benchwarden/board/examples/sn-b/bench/firmware/
```

## Shipped image

Built 2026-11-11 with ESP-IDF v6.1-dev-9211-g586ca07720a (`espressif/idf:latest`).

| File | SHA-256 |
|---|---|
| `build/flash-2mb.bin` (2,097,152 bytes) | `a9a8eec560b3de0bfe80b28f5b9d4b7db95eed0beaba0f1aa1077598a8371a3f` |
| `build/sn-b.bin` (application, 159,184 bytes) | `66ea275335298f9be862b05802748a49b16443bcd87ed5145b38e6e750204cc0` |
| `build/sn-b.elf` | `6dae085281873eb47825940d4e35db099c239061644e093d4ffe893a7ac76ae4` |
| `sn-b-esp32.bin.gz` (shipped, 112,273 bytes) | `7b09a625b6ab9d9f562c41bd87ee53f3e4a7cd38d328a3c487f21648d592594a` |

ESP-IDF builds are not bit-reproducible across toolchain versions; a rebuild gives a different
hash. Record the new hashes here when you ship a new image.

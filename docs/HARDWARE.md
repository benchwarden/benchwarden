# Hardware guide

How to move from the simulated bench to real equipment: a SCPI power supply, a CAN interface,
relays and a serial console, a device profile for your instrument, and running BenchWarden as a
service. Start from `benchwarden init my-bench --template scpi-can` (the same files as
[`examples/real-bench-template/`](../examples/real-bench-template/)); every value marked `CHANGE`
needs your bench's value.

> BenchWarden is not a safety function. Keep the hardwired safety chain of your bench (fuses,
> emergency stops, current-limited supplies, interlocks) in place, and test every change on a
> dummy load before connecting a DUT.

## 1. Before you start

1. Install the extras you need: `pip install "benchwarden[visa,serial,modbus,dbc]"` (or
   `benchwarden[all]`).
2. Start in **observe mode** (`mode: observe` in `policy.yaml`, the template's default): agents can
   read but nothing is actuated. Switch with `benchwarden mode set assisted` once the checks below
   pass.
3. Run `benchwarden validate` and `benchwarden doctor` (it checks packages, files, actions,
   permissions, the audit chain and every device: identity, profile, protection).
4. No instruments yet? The simulated bench can run your board's real firmware in an ESP32
   emulator first: see docs/EMULATION.md.

## 2. A SCPI power supply (PyVISA)

```yaml
psu1:
  driver: scpi.psu
  profile: generic_scpi_psu            # or your model-specific profile (section 5)
  connection:
    resource: "TCPIP0::192.168.10.50::INSTR"    # USB: "USB0::<vendor>::<product>::<serial>::INSTR"
    timeout: 2s
    backend: "@py"                     # pyvisa-py; omit to use an installed NI/Keysight VISA
  expect_identity: "VENDOR,MODEL"      # a regex your *IDN? answer must match
  native_protection:
    mode: required                     # OVP is programmed and read back before the first actuation
    ovp_margin_v: 0.5
    ocp_margin_a: 0.2
    reverify_interval: 10m
  channels:
    ch1: {label: "KL30 supply"}
```

- **Find the resource string** with `python -m pyvisa info` and
  `python -c "import pyvisa; print(pyvisa.ResourceManager('@py').list_resources())"`.
- **Identity pinning.** `expect_identity` must match the instrument's `*IDN?` answer, or the device
  is disabled and nothing is sent to it. This protects against controlling the wrong instrument
  after a re-cabling.
- **Native protection.** With `mode: required`, BenchWarden programs the supply's over-voltage
  protection to the policy maximum plus `ovp_margin_v`, switches it on, reads back the level and
  the on/off state, and refuses to actuate if either is wrong. It re-verifies every `reverify_interval` while the bench is energized. Set `mode:
  unsupported` only for a supply that has no OVP; the policy limits then are the only software
  barrier. If the device is disabled because reading protection failed, the supply may lack the
  standard `VOLT:PROT:STAT` command of `generic_scpi_psu`: write a profile for it (section 5).
- **Ratings.** The policy limits must lie within the profile's ratings (checked at load time).

## 3. CAN interfaces (python-can)

The `can` driver uses python-can, so every interface python-can supports works. Typical
configurations:

```yaml
can0:
  driver: can
  # Linux SocketCAN (bring the interface up first:  ip link set can0 up type can bitrate 500000)
  connection: {interface: socketcan, channel: can0, bitrate: 500000}
  # Windows + Vector (needs the Vector driver and XL library):
  # connection: {interface: vector, channel: 0, bitrate: 500000, app_name: BenchWarden}
  # PEAK PCAN-USB (needs the PEAK driver / PCAN-Basic):
  # connection: {interface: pcan, channel: PCAN_USBBUS1, bitrate: 500000}
  dbc: dbc/body.dbc                    # optional: decode can_read frames (the `dbc` extra)
```

- On Linux, give the service user access to the interface (SocketCAN needs no special rights once
  the link is up; `ip link set` itself needs root, so do it in a systemd `ExecStartPre=` with
  `+` or a udev/networkd configuration).
- The policy's `can.send` rules allow-list ids and data patterns; everything else is denied. Reads
  (`can.read`) are allowed separately, and run captures (`.asc`/`.blf` traces) need `can.read`.
- Check the wiring with two interfaces in loopback (or the real ECU): send an allowed and a denied
  id and watch with `candump can0` (Linux) or your vendor's viewer.

## 4. Relays and the serial console

- **Modbus relay boards** (`driver: modbus.relay`, the `modbus` extra): RTU over a serial port or
  TCP. Give every relay a `safe:` position; the safe state sets them all.
- **Serial consoles** (`driver: serial`, the `serial` extra): `serial_read` returns the text as
  untrusted `device_text`; `serial_write` must be allowed by the policy and sends at most
  4 KiB per call.
- On Linux, add the service user to the `dialout` group for `/dev/ttyUSB*`.

## 5. Writing a device profile

Profiles describe an instrument model: ratings, channels, the SCPI command templates and the
protection features. BenchWarden ships `generic_scpi_psu` (standard SCPI-99 commands),
`rigol_dp832` (written from the manual, not yet tested on an instrument: read
[docs/hardware/rigol_dp832.md](hardware/rigol_dp832.md) first) and the simulator's profile; for
your model:

1. Copy `generic_scpi_psu.yaml` (in the installed package, `benchwarden/profiles/`) to
   `profiles/<vendor>_<model>.yaml` in your bench project and give it a new `id`.
2. Take **every command from the instrument's programming manual**; never guess. Fill in the
   ratings, the channel list and, for multi-channel models, `select_channel`. Leave a template
   `null` if the model has no such command (for example a settable OCP level).
   **Check how OVP and OCP are switched on.** On many supplies the level and the on/off state are
   separate commands, and some start with the protection off. Give `enable_ovp` and
   `get_ovp_enabled` (and the OCP pair). Set `ovp_always_on: true` only if the manual says that the
   protection cannot be switched off.
3. Keep `verified: false`. Reference it from `bench.yaml` (`profile: <id>`) and run
   `benchwarden validate` and `benchwarden doctor`.
4. Run the hardware validation protocol below on a dummy load. Only then set `verified: true`,
   record the results in `docs/hardware/<profile_id>.md`, and consider contributing the profile
   (see CONTRIBUTING.md).

### Hardware validation protocol (TEST_PLAN §7)

1. `benchwarden doctor` on the real bench: identity, protection capability.
2. With the DUT replaced by a dummy load (for example a 10 Ω power resistor within its ratings):
   check the OVP/OCP levels, and that both are switched on, on the front panel; request a value above the maximum and confirm
   it is denied and the supply unchanged.
3. Toggle the output and the relays; compare `benchwarden status` with the front panel.
4. Stop the client (HTTP mode, `lease_ttl: 20s`): the safe state is visible on the front panel and
   the bench latches.
5. `kill -9` the server: the outputs stay as they were (a documented residual risk); check that
   OVP is still set and switched on; restart: safe-on-boot turns the outputs off.
6. CAN: send allowed and denied ids; check with `candump` or your viewer.

## 6. Running as a Linux service (systemd)

BenchWarden supports `sd_notify`: with `Type=notify` it reports `READY=1` once it listens, and with
`WatchdogSec=` its lease-watchdog thread (the thread that makes an abandoned, energized bench
safe) pings systemd. If that thread hangs, systemd restarts the service, and the restart runs the
safe state at boot.

```ini
# /etc/systemd/system/benchwarden-ecu-bench-01.service
[Unit]
Description=BenchWarden (ecu-bench-01)
After=network-online.target
Wants=network-online.target

[Service]
Type=notify
NotifyAccess=main
User=bench
Group=bench
WorkingDirectory=/opt/benches/ecu-bench-01
ExecStart=/opt/benchwarden/bin/benchwarden serve --transport http --bench bench.yaml --policy policy.yaml
Restart=always
RestartSec=2
WatchdogSec=10
TimeoutStopSec=30
KillSignal=SIGTERM
# Hardening: the bench project and its data directory are the only writable paths.
NoNewPrivileges=yes
ProtectSystem=strict
ReadWritePaths=/opt/benches/ecu-bench-01
PrivateTmp=yes

[Install]
WantedBy=multi-user.target
```

- `SIGTERM` runs the shutdown sequence (abort runs, safe state, flush the audit), so give it
  `TimeoutStopSec=30`.
- The data directory is `./.benchwarden` under `WorkingDirectory` unless you pass `--data-dir`.
  `secrets/admin.token` is created with mode 0600 for the first human admin of the policy.
- One service per bench: several benches on one PC use separate projects, data directories and
  ports (`--port`).
- Serving on the LAN needs TLS (`--tls-cert`/`--tls-key`) or the explicit, logged
  `--insecure-lan`.

## 7. Running as a Windows service

v0.1 has no Windows service code of its own. Use a service wrapper such as
[WinSW](https://github.com/winsw/winsw) or NSSM to run
`benchwarden.exe serve --transport http --bench bench.yaml --policy policy.yaml` in the bench
project directory:

- configure the wrapper to stop the process with Ctrl+C / Ctrl+Break first (BenchWarden maps both
  to its shutdown sequence) and to wait at least 30 s before killing it;
- restart on failure (the restart runs the safe state at boot);
- run it as a dedicated user with access to the bench project and the instrument drivers (Vector
  XL, PEAK PCAN-Basic, NI-VISA as needed);
- the admin token file gets the data directory's permissions; restrict the directory to that user.

This setup is documented but not yet tested on Windows (STATUS known issues); report problems.

## 8. Keeping the agent out of the admin path

INV-5 (agents never approve, reset, change the mode or reload the policy) is enforced for MCP: no
tool can do it. An agent that *also* has a shell as the OS user that owns the bench project could
run the admin CLI, read `secrets/admin.token` or edit `policy.yaml`. On a real bench:

1. Run `benchwarden serve` as a dedicated OS user (the systemd unit in section 6 uses `bench`)
   that owns the bench project and its data directory; `secrets/admin.token` is 0600 for that
   user.
2. Give the human admins their own tokens (`benchwarden token create --principal <admin>
   --label "Their Name"` as the service user) and use them with `--token` and in the console;
   never give the agent's OS user access to the data directory. The console's sign-off needs
   such a named token: the shared bootstrap token in `secrets/admin.token` never signs.
   **After upgrading, revoke any older bootstrap admin token, never the live one.** The live
   one is in `secrets/admin.token`; its record id is `tok_` plus the 8 hex characters after
   `bwt_` (the file `bwt_35add943_…` is record `tok_35add943`). Run `benchwarden token list`,
   then `benchwarden token revoke <token_id>` for each other token labelled
   `bootstrap admin token`. The server knows the bootstrap token by the file, when the file's
   value verifies and its record carries that label; an older one whose file is gone looks like
   a named token and could still sign (`docs/ADMIN_API.md` §1).
3. Run the agent (Claude Code or another MCP client) as a different OS user, connected over HTTP
   with its own agent token.
4. As an extra layer (not a security boundary: a shell can reach the same things other ways),
   deny the admin commands and files in Claude Code's project settings, `.claude/settings.json`:

```json
{
  "permissions": {
    "deny": [
      "Bash(benchwarden approvals:*)",
      "Bash(benchwarden reset:*)",
      "Bash(benchwarden mode:*)",
      "Bash(benchwarden policy:*)",
      "Bash(benchwarden token:*)",
      "Bash(benchwarden lock:*)",
      "Read(./.benchwarden/**)",
      "Edit(./policy.yaml)",
      "Edit(./bench.yaml)"
    ]
  }
}
```

## 9. Checklist before unattended runs

- [ ] `benchwarden doctor` is clean; identities and protection are verified.
- [ ] The safe state in `bench.yaml` de-energizes everything (outputs off, relays safe, periodic
      CAN stopped, actions cancelled), and you have watched it work.
- [ ] Policy limits are within the DUT's operating range, not just the supply's ratings.
- [ ] `runs.windows` and `runs.max_duration` match when the bench may run unattended.
- [ ] The server runs as its own OS user; the agent cannot read its data directory (section 8).
- [ ] The hardwired safety chain is in place.

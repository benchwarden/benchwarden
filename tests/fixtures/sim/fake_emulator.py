"""A stand-in for the ESP32 emulator in tests: speaks the SN-B firmware's UART protocol over the
same TCP relay the real emulator offers, so the board driver is tested without QEMU.

    python fake_emulator.py --chip esp32 --image flash.bin --port 5555 [--boot-ms 50] [--exit-early]

Like QEMU with `wait=on`, it listens, waits for the relay to connect, then "boots": prints the
boot line after `--boot-ms` and answers one command per line. `--exit-early` exits before
listening (a broken emulator). The image must exist, as the real emulator would insist.
"""

from __future__ import annotations

import argparse
import signal
import socket
import sys
import time
from pathlib import Path

VERSION = "2.1.0-rc1"  # the build under test; the firmware source says the same


def serve(conn: socket.socket, boot_ms: int) -> None:
    time.sleep(boot_ms / 1000)
    conn.sendall(b"SN-B boot ok\n")
    line = bytearray()
    while True:
        data = conn.recv(4096)
        if not data:
            return
        for byte in data:
            if byte == 0x0A:
                text = bytes(line).decode("utf-8", errors="replace").strip("\r")
                line.clear()
                if text == "selftest":
                    time.sleep(0.3)
                    conn.sendall(b"SELFTEST PASS\n")
                elif text == "mode active":
                    conn.sendall(b"MODE ACTIVE\n")
                elif text == "mode idle":
                    conn.sendall(b"MODE IDLE\n")
                elif text == "version":
                    conn.sendall(f"SN-B fw {VERSION}\n".encode())
                elif text:
                    conn.sendall(b"ERR unknown command\n")
            elif len(line) < 255:
                line.append(byte)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--chip", required=True)
    parser.add_argument("--image", required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--boot-ms", type=int, default=50)
    parser.add_argument("--exit-early", action="store_true")
    args = parser.parse_args()
    if not Path(args.image).is_file():
        print(f"no such image: {args.image}", file=sys.stderr)
        return 2
    if args.exit_early:
        print("fake emulator: exiting early as told", file=sys.stderr)
        return 3
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(("127.0.0.1", args.port))
        server.listen(1)
        conn, _ = server.accept()
        with conn:
            serve(conn, args.boot_ms)
    return 0


if __name__ == "__main__":
    sys.exit(main())

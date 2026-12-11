"""SEC-5 network guard for tests: put this directory on PYTHONPATH and set BW_NETGUARD_LOG.

Every Python process started with it (the demo and its server subprocess) records each socket
connection, datagram or name lookup aimed at a non-loopback address in the log file, one JSON
line per event. Recording only: the test asserts the log stays empty. Never part of the product.
"""

from __future__ import annotations

import ipaddress
import json
import os
import sys
from pathlib import Path

_LOG = os.environ.get("BW_NETGUARD_LOG")


def _local(host: object) -> bool:
    if host is None or host in ("", "localhost", b"localhost"):
        return True
    text = host.decode() if isinstance(host, bytes) else str(host)
    try:
        return ipaddress.ip_address(text.split("%")[0]).is_loopback
    except ValueError:
        return False  # a name other than localhost would need DNS


def _hook(event: str, args: tuple[object, ...]) -> None:
    if event in ("socket.connect", "socket.sendto"):
        address = args[1]
        if not isinstance(address, tuple):  # AF_UNIX path: local IPC
            return
        host = address[0]
    elif event == "socket.getaddrinfo":
        host = args[0]
    else:
        return
    if not _local(host):
        with Path(str(_LOG)).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"event": event, "host": str(host), "pid": os.getpid()}) + "\n")


if _LOG:
    sys.addaudithook(_hook)

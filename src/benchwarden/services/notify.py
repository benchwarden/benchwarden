"""Webhook notifier (APR-6): a JSON POST on safety, approval and run events.

The URL comes from `bench.yaml` `notifications.webhook_url` (the only outbound connection
BenchWarden makes, SEC-5); `notifications.events` selects the events. Delivery happens on a
background thread with a bounded queue and a short timeout, so a slow or failing endpoint never
blocks safety or a tool call: failures are logged and the event is dropped. Payloads carry no
secrets (they are built from audit-safe fields only).
"""

from __future__ import annotations

import contextlib
import json
import logging
import queue
import threading
import urllib.request
from collections.abc import Callable, Collection, Mapping
from typing import Any

log = logging.getLogger(__name__)

QUEUE_SIZE = 100
TIMEOUT_S = 5.0

Sender = Callable[[str, bytes, float], None]


def _post(url: str, body: bytes, timeout: float) -> None:
    request = urllib.request.Request(  # noqa: S310 - http(s) only (validated in config)
        url, data=body, method="POST", headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
        response.read(1024)


class Notifier:
    """Fire-and-forget webhook delivery. `notify()` never blocks and never raises."""

    def __init__(
        self,
        url: str | None,
        events: Collection[str],
        *,
        bench: str,
        send: Sender = _post,
    ) -> None:
        self._url = url
        self._events = frozenset(events)
        self._bench = bench
        self._send = send
        self._queue: queue.Queue[dict[str, Any] | None] = queue.Queue(QUEUE_SIZE)
        self._thread: threading.Thread | None = None
        if url:
            self._thread = threading.Thread(target=self._loop, name="notifier", daemon=True)
            self._thread.start()

    @property
    def enabled(self) -> bool:
        return self._thread is not None

    def notify(self, event: str, data: Mapping[str, Any]) -> bool:
        """Queue an event if it is configured. False if dropped (disabled, not selected, full)."""
        if self._thread is None or event not in self._events:
            return False
        try:
            self._queue.put_nowait({"event": event, "bench": self._bench, "data": dict(data)})
        except queue.Full:
            log.warning("notifier queue full; dropped %s", event)
            return False
        return True

    def _loop(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                return
            try:
                assert self._url is not None  # noqa: S101 - only started with a URL
                self._send(self._url, json.dumps(item, default=str).encode("utf-8"), TIMEOUT_S)
            except Exception as exc:  # any delivery problem: log, drop, carry on
                log.warning("webhook %s failed: %s", item["event"], exc)
            finally:
                self._queue.task_done()

    def flush(self, timeout: float = 5.0) -> bool:
        """Wait (bounded) until queued events were attempted. For tests and shutdown."""
        if self._thread is None:
            return True
        done = threading.Event()

        def wait() -> None:
            self._queue.join()
            done.set()

        threading.Thread(target=wait, daemon=True).start()
        return done.wait(timeout)

    def close(self) -> None:
        if self._thread is not None:
            with contextlib.suppress(queue.Full):
                self._queue.put_nowait(None)
            self._thread.join(timeout=TIMEOUT_S + 1)
            self._thread = None

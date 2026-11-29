"""systemd watchdog heartbeats and the restart rate limit of the 🟢 message (task 11).

The heartbeat comes from a thread, but only while the event loop keeps calling `beat()`: a hung
loop or a dead worker stops it and systemd restarts the bot. Before the first beat (startup, which
may wait a long time for the network) the thread pings unconditionally.
"""

from __future__ import annotations

import contextlib
import os
import socket
import threading
import time

RESTART_WINDOW_S = 600
MAX_HELLOS = 3  # starts within the window that are still announced
STARTS_KEY = "starts"


def sd_notify(message: str) -> None:
    """Send one datagram to systemd; nothing happens outside systemd."""
    address = os.environ.get("NOTIFY_SOCKET")
    if not address:
        return
    if address.startswith("@"):  # abstract socket
        address = "\0" + address[1:]
    with contextlib.suppress(OSError), socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        sock.sendto(message.encode(), address)


def watchdog_interval() -> float | None:
    """Seconds between pings (a quarter of WatchdogSec), or None without a watchdog."""
    try:
        usec = int(os.environ.get("WATCHDOG_USEC", ""))
    except ValueError:
        return None
    return usec / 4_000_000 if usec > 0 else None


class Heartbeat:
    def __init__(self, interval: float):
        self.interval = interval
        self._last: float | None = None
        self._stop = threading.Event()

    def beat(self) -> None:
        self._last = time.monotonic()

    def alive(self) -> bool:
        return self._last is None or time.monotonic() - self._last < 2 * self.interval

    def start(self) -> None:
        threading.Thread(target=self._run, name="ctc-watchdog", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while True:
            if self.alive():
                sd_notify("WATCHDOG=1")
            if self._stop.wait(self.interval):
                return


def note_start(state: object, now: int) -> tuple[str, dict]:
    """Record a start. Returns ("hello" | "warn" | "quiet", the new state): the first
    MAX_HELLOS starts in the window are announced, then one warning, then silence until the
    starts calm down."""
    old = state if isinstance(state, dict) else {}
    starts = [t for t in old.get("times", []) if 0 <= now - t < RESTART_WINDOW_S]
    starts = [*starts, now][-20:]
    if len(starts) <= MAX_HELLOS:
        return "hello", {"times": starts, "warned": False}
    return ("quiet" if old.get("warned") else "warn"), {"times": starts, "warned": True}

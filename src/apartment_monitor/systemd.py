"""systemd service notifications (sd_notify), without a libsystemd dependency.

Under ``Type=notify`` systemd sets ``NOTIFY_SOCKET``; outside systemd every
call here does nothing. With ``WatchdogSec=`` set, systemd restarts the service
when ``WATCHDOG=1`` stops arriving, which catches a capture loop that hangs
(e.g. a driver stuck in a read) rather than one that crashes.
"""

from __future__ import annotations

import logging
import os
import socket
import time
from collections.abc import Callable

log = logging.getLogger(__name__)


def notify(message: str, env: dict | None = None) -> bool:
    """Send one notification. Returns False when not running under systemd."""
    path = (env if env is not None else os.environ).get("NOTIFY_SOCKET", "")
    if not path:
        return False
    if path.startswith("@"):
        path = "\0" + path[1:]  # abstract namespace
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.connect(path)
            sock.sendall(message.encode())
    except OSError as exc:
        log.warning("sd_notify failed: %s", exc)
        return False
    return True


class Watchdog:
    """Pings systemd's watchdog from the main loop, at most every ``interval_s``.

    The interval defaults to half of ``WATCHDOG_USEC`` (as systemd recommends),
    capped at 10 s so a loop that hangs is noticed promptly.
    """

    def __init__(
        self,
        env: dict | None = None,
        clock: Callable[[], float] = time.monotonic,
        send: Callable[[str], bool] | None = None,
    ) -> None:
        env = env if env is not None else dict(os.environ)
        self._send = send or (lambda msg: notify(msg, env))
        self._clock = clock
        usec = env.get("WATCHDOG_USEC", "")
        pid = env.get("WATCHDOG_PID", "")
        enabled = usec.isdigit() and (not pid or pid == str(os.getpid()))
        self.interval_s = min(int(usec) / 2e6, 10.0) if enabled else 0.0
        self._next = 0.0

    @property
    def enabled(self) -> bool:
        return self.interval_s > 0

    def ping(self) -> None:
        if not self.enabled:
            return
        now = self._clock()
        if now >= self._next:
            self._send("WATCHDOG=1")
            self._next = now + self.interval_s

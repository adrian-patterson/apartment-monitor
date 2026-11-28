"""Health checks: heartbeat ping, and alerts when the camera, microphone or
mains power go away and come back.

The heartbeat is the alarm for the failures this process cannot report
itself: the machine is off, has crashed, or has lost its network for good.
It pings a URL on an external push monitor (healthchecks.io, Uptime Kuma,
Better Stack, ...) every few minutes, and that service alerts you when the
pings stop. A ping is only sent while the camera is delivering frames, so a
monitor that runs but sees nothing also counts as down.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import httpx

from .config import HealthConfig
from .notifier import format_delay

if TYPE_CHECKING:
    from .commands import LiveState

log = logging.getLogger(__name__)

POWER_SUPPLY = Path("/sys/class/power_supply")
LOW_BATTERY_PCT = 20


@dataclass(frozen=True)
class Power:
    on_ac: bool | None  # None when the machine reports no AC adapter
    battery_pct: int | None  # None when it has no battery


def read_power(root: Path = POWER_SUPPLY) -> Power | None:
    """Mains and battery state from Linux sysfs. None where unavailable."""
    if not root.is_dir():
        return None
    on_ac: bool | None = None
    battery: int | None = None
    for dev in sorted(root.iterdir()):
        kind = _read(dev / "type")
        if kind == "Mains":
            online = _read(dev / "online")
            if online in ("0", "1"):
                on_ac = bool(on_ac) or online == "1"
        elif kind == "Battery" and battery is None and _read(dev / "scope") != "Device":
            # scope=Device marks peripherals such as a wireless mouse.
            capacity = _read(dev / "capacity")
            if capacity.isdigit():
                battery = int(capacity)
    if on_ac is None and battery is None:
        return None
    return Power(on_ac, battery)


def describe_power(power: Power) -> str:
    pct = power.battery_pct
    if power.on_ac is False:
        return "⚠️ on battery" + (f", {pct}%" if pct is not None else "")
    source = "mains" if power.on_ac else "unknown"
    return source + (f", battery {pct}%" if pct is not None else "")


def http_ping(url: str) -> None:
    httpx.get(url, timeout=15.0, follow_redirects=True).raise_for_status()


def _read(path: Path) -> str:
    try:
        return path.read_text().strip()
    except OSError:
        return ""


class HealthMonitor:
    """Runs ``check_once`` every ``check_interval_s`` on its own thread."""

    def __init__(
        self,
        cfg: HealthConfig,
        live: LiveState,
        alert: Callable[[str], None] | None = None,
        ping: Callable[[str], None] = http_ping,
        power: Callable[[], Power | None] = read_power,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._cfg = cfg
        self._live = live
        self._alert = alert
        self._ping = ping
        self._power = power
        self._clock = clock
        self._down_since: dict[str, float | None] = {}  # check -> when it went down
        self._low_battery_sent = False
        self._next_ping = 0.0
        self._ping_failures = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="health", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(5)

    def _run(self) -> None:
        while not self._stop.wait(self._cfg.check_interval_s):
            try:
                self.check_once()
            except Exception:
                log.exception("health check failed")

    def check_once(self) -> None:
        now = self._clock()
        live, stale = self._live, self._cfg.stale_after_s
        in_grace = now - live.started_at < stale  # nothing is expected yet

        frame = live.frame
        camera_ok = frame is not None and now - frame.wall <= stale
        if camera_ok or not in_grace:
            change = self._transition("camera", camera_ok, now)
            if change == "down":
                self._send(
                    f"📷 Camera down: no frames for {format_delay(stale)}. "
                    "Nothing is recorded until it comes back."
                )
            elif change is not None:
                self._send(f"📷 Camera back after {change}.")

        if live.audio_enabled:
            mic_ok = live.audio_at > 0 and now - live.audio_at <= stale
            if mic_ok or not in_grace:
                change = self._transition("mic", mic_ok, now)
                if change == "down":
                    self._send(
                        f"🎙️ Microphone down: no audio for {format_delay(stale)}. "
                        "Video is still recorded."
                    )
                elif change is not None:
                    self._send(f"🎙️ Microphone back after {change}.")

        if self._cfg.alert_on_power:
            self._check_power(now)

        if self._cfg.heartbeat_url and camera_ok:
            self._heartbeat(now)

    def _check_power(self, now: float) -> None:
        power = self._power()
        if power is None or power.on_ac is None:
            return
        pct = power.battery_pct
        change = self._transition("power", power.on_ac, now)
        if change == "down":
            level = f" ({pct}%)" if pct is not None else ""
            self._send(f"🔌 Power lost: running on battery{level}.")
        elif change is not None:
            level = f" (battery {pct}%)" if pct is not None else ""
            self._send(f"🔌 Power restored after {change}{level}.")
        if power.on_ac:
            self._low_battery_sent = False
        elif pct is not None and pct <= LOW_BATTERY_PCT and not self._low_battery_sent:
            self._low_battery_sent = True
            self._send(f"🪫 Battery at {pct}%; the monitor will stop soon.")

    def _transition(self, name: str, ok: bool, now: float) -> str | None:
        """ "down" when ``name`` goes down, the outage length (e.g. "4m") when it
        comes back, None otherwise. A first observation that is ok is silent."""
        known = name in self._down_since
        since = self._down_since.get(name)
        if ok:
            self._down_since[name] = None
            return format_delay(now - since) if since is not None else None
        if known and since is not None:
            return None  # still down
        self._down_since[name] = now
        return "down"

    def _heartbeat(self, now: float) -> None:
        if now < self._next_ping:
            return
        try:
            self._ping(self._cfg.heartbeat_url)
        except Exception as exc:
            self._ping_failures += 1
            if self._ping_failures == 1 or self._ping_failures % 20 == 0:
                log.warning("heartbeat ping failed (%d in a row): %s", self._ping_failures, exc)
            return  # try again at the next check
        if self._ping_failures:
            log.info("heartbeat ping working again")
        self._ping_failures = 0
        self._next_ping = now + self._cfg.heartbeat_interval_s

    def _send(self, text: str) -> None:
        log.warning("health: %s", text)
        if self._alert is not None:
            self._alert(text)

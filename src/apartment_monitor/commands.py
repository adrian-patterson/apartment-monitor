"""Remote control over Telegram: /snapshot, /clip, /status, /mute, /unmute.

``CommandPoller`` long-polls the Bot API for messages and passes those from
the configured chat to ``CommandHandler``. Messages from anyone else are
ignored. Replies go through the outbox like alerts, so they are not lost if
the network drops in between.
"""

from __future__ import annotations

import logging
import re
import shutil
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import cv2

from .frames import Frame
from .health import Power, describe_power, read_power
from .notifier import AlertPolicy, format_delay, format_time, missed_text
from .storage import PARTIAL, write_bytes_atomic
from .telegram import RetryableError, TelegramError

log = logging.getLogger(__name__)

COMMANDS = [
    ("snapshot", "Photo from the camera right now"),
    ("clip", "Send the most recent recording"),
    ("status", "Health, disk space and today's events"),
    ("mute", "Pause alerts, e.g. /mute 2h (default 1h); still records"),
    ("unmute", "Resume alerts"),
    ("help", "List commands"),
]

# Commands older than this when they arrive (e.g. sent while the monitor was
# offline) are ignored rather than acted on out of context.
MAX_COMMAND_AGE_S = 600.0
# A camera that has delivered nothing for this long is reported as down.
STALE_S = 30.0


class LiveState:
    """What the capture loop last saw, for /snapshot and /status.

    Written by the capture loop, read by the command thread. Each field is
    replaced whole (never mutated), so no lock is needed.
    """

    def __init__(self, audio_enabled: bool, clock: Callable[[], float] = time.time) -> None:
        self.started_at = clock()
        self.audio_enabled = audio_enabled
        self.frame: Frame | None = None
        self.recording = False
        self.fps = 0.0
        self.audio_at = 0.0  # wall time of the last audio level
        self.audio_db: float | None = None

    def on_frame(self, frame: Frame, recording: bool) -> None:
        prev = self.frame
        if prev is not None and frame.mono > prev.mono:
            rate = 1.0 / (frame.mono - prev.mono)
            self.fps = rate if self.fps == 0 else 0.95 * self.fps + 0.05 * rate
        self.frame = frame
        self.recording = recording

    def on_audio(self, wall: float, db: float) -> None:
        self.audio_at, self.audio_db = wall, db


def parse_duration(text: str) -> float | None:
    """'90' (minutes), '30m', '2h', '1d', '1h30m' -> seconds. None if invalid."""
    text = text.strip().lower()
    if not text:
        return None
    if text.isdigit():
        return int(text) * 60.0
    parts = re.fullmatch(r"(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?", text)
    if not parts or not any(parts.groups()):
        return None
    d, h, m = (int(g or 0) for g in parts.groups())
    return float(d * 86400 + h * 3600 + m * 60)


@dataclass(frozen=True)
class Incoming:
    chat_id: int | str
    text: str
    date: float


class CommandHandler:
    def __init__(
        self,
        policy: AlertPolicy,
        live: LiveState,
        recordings: Path,
        pending_count: Callable[[], int] = lambda: 0,
        clock: Callable[[], float] = time.time,
        disk_usage: Callable[[Path], tuple[int, int, int]] = shutil.disk_usage,
        power: Callable[[], Power | None] = read_power,
    ) -> None:
        self._policy = policy
        self._live = live
        self._root = Path(recordings)
        self._pending = pending_count
        self._clock = clock
        self._disk_usage = disk_usage
        self._power = power

    def handle(self, text: str) -> None:
        name, _, arg = text.strip().partition(" ")
        name = name.split("@", 1)[0].lstrip("/").lower()  # "/status@my_bot" -> "status"
        handler = {
            "snapshot": self._snapshot,
            "clip": self._clip,
            "status": self._status,
            "mute": self._mute,
            "unmute": self._unmute,
        }.get(name)
        if handler is None:
            self._policy.send_text(self._help())
            return
        try:
            handler(arg.strip())
        except Exception as exc:
            log.exception("command /%s failed", name)
            self._policy.send_text(f"⚠️ /{name} failed: {exc}")

    def _snapshot(self, _arg: str) -> None:
        frame = self._live.frame
        now = self._clock()
        if frame is None or now - frame.wall > STALE_S:
            self._policy.send_text("⚠️ No recent camera frame; the camera may be down.")
            return
        ok, jpeg = cv2.imencode(".jpg", frame.image, [cv2.IMWRITE_JPEG_QUALITY, 90])
        if not ok:
            raise RuntimeError("could not encode JPEG")
        when = datetime.fromtimestamp(frame.wall)
        # Saved next to the clips (and aged out with them) before it is sent.
        path = self._root / when.strftime("%Y-%m-%d") / when.strftime("%H-%M-%S_live.jpg")
        write_bytes_atomic(path, jpeg.tobytes())
        self._policy.send_photo(f"📷 Live · {format_time(frame.wall)}", path)

    def _clip(self, _arg: str) -> None:
        latest = self._latest_clip()
        if latest is None:
            self._policy.send_text("No clips recorded yet.")
            return
        when = datetime.strptime(f"{latest.parent.name} {latest.stem[:8]}", "%Y-%m-%d %H-%M-%S")
        self._policy.send_video(f"🎥 Latest clip · {format_time(when.timestamp())}", latest)

    def _latest_clip(self) -> Path | None:
        days = sorted((d for d in self._root.glob("????-??-??") if d.is_dir()), reverse=True)
        for day in days:
            clips = [p for p in day.glob("*.mp4") if not p.name.endswith(PARTIAL)]
            if clips:
                return max(clips, key=lambda p: p.stat().st_mtime)
        return None

    def _status(self, _arg: str) -> None:
        live, now = self._live, self._clock()
        lines = [f"📊 Status · {format_time(now)}"]
        lines.append(f"Up {format_delay(now - live.started_at)}")

        frame = live.frame
        if frame is None or now - frame.wall > STALE_S:
            ago = "never" if frame is None else f"{format_delay(now - frame.wall)} ago"
            lines.append(f"Camera: ⚠️ no frames (last {ago})")
        else:
            lines.append(f"Camera: ok, {live.fps:.1f} fps")

        if not live.audio_enabled:
            lines.append("Microphone: off")
        elif now - live.audio_at > STALE_S:
            lines.append("Microphone: ⚠️ no audio")
        else:
            lines.append(f"Microphone: ok, {live.audio_db:.0f} dBFS")

        lines.append("Recording now" if live.recording else "Idle (not recording)")
        today = self._root / datetime.fromtimestamp(now).strftime("%Y-%m-%d")
        events = len(list(today.glob("*.json"))) if today.is_dir() else 0
        lines.append(f"Clips today: {events}")

        try:
            total, used, free = self._disk_usage(self._root)
            lines.append(f"Disk: {free / 1e9:.1f} GB free ({used / total:.0%} used)")
        except OSError as exc:
            lines.append(f"Disk: ⚠️ {exc}")

        power = self._power()
        if power is not None:
            lines.append(f"Power: {describe_power(power)}")

        muted = self._policy.muted_until
        if muted:
            lines.append(f"🔕 Muted until {format_time(muted)}")
        pending = self._pending()
        if pending:
            lines.append(f"Queued messages: {pending}")
        self._policy.send_text("\n".join(lines))

    def _mute(self, arg: str) -> None:
        seconds = parse_duration(arg) if arg else 3600.0
        if seconds is None or seconds <= 0:
            self._policy.send_text("Usage: /mute 30m, /mute 2h, /mute 1d (default 1h)")
            return
        until = self._clock() + seconds
        self._policy.mute(until)
        self._policy.send_text(
            f"🔕 Alerts muted until {format_time(until)}. Still recording; /unmute to resume."
        )

    def _unmute(self, _arg: str) -> None:
        if not self._policy.muted_until:
            self._policy.send_text("Alerts are not muted.")
            return
        missed = self._policy.unmute()
        self._policy.send_text(f"🔔 Alerts on. {missed_text(missed)}")

    def _help(self) -> str:
        return "Commands:\n" + "\n".join(f"/{name} — {desc}" for name, desc in COMMANDS)


class CommandPoller:
    """Long-polls Telegram for commands on its own thread."""

    def __init__(
        self,
        client,
        chat_id: int | str,
        handler: CommandHandler,
        policy: AlertPolicy,
        poll_timeout: int = 30,
        retry_max_s: float = 60.0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._client = client
        self._chat_id = str(chat_id)
        self._handler = handler
        self._policy = policy
        self._poll_timeout = poll_timeout
        self._retry_max_s = retry_max_s
        self._clock = clock
        self._offset: int | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._ignored_chats: set[str] = set()

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="commands", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        # The thread may be inside a long poll; it is a daemon, so don't wait long.
        if self._thread is not None:
            self._thread.join(2.0)

    def poll_once(self, timeout: int = 0) -> None:
        """One getUpdates round. Raises TelegramError on failure."""
        updates = self._client.get_updates(
            offset=self._offset, timeout=timeout, allowed_updates=["message"]
        )
        for update in updates:
            self._offset = update["update_id"] + 1
            incoming = _parse(update)
            if incoming is not None:
                self._dispatch(incoming)

    def _dispatch(self, msg: Incoming) -> None:
        chat = str(msg.chat_id)
        if chat != self._chat_id:
            if chat not in self._ignored_chats:
                self._ignored_chats.add(chat)
                log.warning("ignoring messages from unknown chat %s", chat)
            return
        if not msg.text.startswith("/"):
            return
        age = self._clock() - msg.date
        if age > MAX_COMMAND_AGE_S:
            log.info("ignoring %r sent %s ago", msg.text, format_delay(age))
            return
        log.info("command %r", msg.text)
        self._handler.handle(msg.text)

    def _run(self) -> None:
        registered = False
        backoff = 5.0
        while not self._stop.is_set():
            self._policy.tick(self._clock())
            try:
                if not registered:
                    self._client.set_my_commands(COMMANDS)
                    registered = True
                self.poll_once(self._poll_timeout)
                backoff = 5.0
            except TelegramError as exc:
                if self._stop.is_set():
                    break  # the client was closed under a long poll at shutdown
                delay = exc.retry_after if isinstance(exc, RetryableError) else None
                delay = delay or backoff
                backoff = min(backoff * 2, self._retry_max_s)
                log.debug("command poll failed: %s; retrying in %.0fs", exc, delay)
                self._stop.wait(delay)
            except Exception:
                if self._stop.is_set():
                    break
                log.exception("command poll crashed; retrying")
                self._stop.wait(backoff)


def _parse(update: dict) -> Incoming | None:
    msg = update.get("message")
    if not msg or "text" not in msg or "chat" not in msg:
        return None
    return Incoming(msg["chat"]["id"], msg["text"], float(msg.get("date", 0)))

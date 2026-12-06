"""What gets sent to the phone, and the worker that delivers it.

``AlertPolicy`` turns recorder events into outbox messages: a photo the moment
an event starts, the clip when it ends. ``DeliveryWorker`` drains the outbox
over Telegram, backing off as a whole while the network is down, then catching
up in order once it is back.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol

from .config import OutboxConfig, TelegramConfig
from .outbox import PRIORITY_TEXT, Message, Outbox
from .recorder import ClipFinished, EventStarted
from .telegram import PermanentError, RetryableError

log = logging.getLogger(__name__)

REASON_LABELS = {"motion": "Motion", "light": "Light change", "audio": "Sound"}


def describe_reasons(reasons) -> str:
    return " + ".join(REASON_LABELS.get(r, r) for r in reasons) or "Activity"


def format_time(wall: float) -> str:
    return datetime.fromtimestamp(wall).strftime("%a %d %b %H:%M:%S")


def format_delay(seconds: float) -> str:
    if seconds < 60:
        return f"{int(seconds)}s"
    minutes = int(seconds // 60)
    if minutes < 60:
        return f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h {minutes}m"
    days, hours = divmod(hours, 24)
    return f"{days}d {hours}h"


class AlertPolicy:
    """Decides what to enqueue. Called from the capture and finalize threads."""

    def __init__(
        self,
        cfg: TelegramConfig,
        outbox: Outbox,
        on_enqueue: Callable[[], None] = lambda: None,
    ) -> None:
        self._cfg = cfg
        self._outbox = outbox
        self._on_enqueue = on_enqueue
        self._lock = threading.Lock()
        self._recent: deque[float] = deque()  # start times of alerted events
        self._alerted: deque[str] = deque(maxlen=500)  # event ids whose clips we send
        self._suppressed = 0
        self._muted_until = 0.0
        self._muted_events = 0

    # -- direct messages (command replies, lifecycle) -------------------------

    def send_text(self, text: str) -> None:
        self._enqueue("text", text)

    def send_photo(self, caption: str, path: Path) -> None:
        self._enqueue("photo", caption, path)

    def send_video(self, caption: str, path: Path) -> None:
        self._enqueue("video", caption, path)

    # -- mute -----------------------------------------------------------------

    @property
    def muted_until(self) -> float:
        """Wall time alerts resume, or 0 when not muted."""
        with self._lock:
            return self._muted_until

    def mute(self, until: float) -> None:
        with self._lock:
            if not self._muted_until:
                self._muted_events = 0
            self._muted_until = until

    def unmute(self) -> int:
        """End the mute now; returns the number of events that were not alerted."""
        with self._lock:
            return self._end_mute()

    def tick(self, now: float) -> None:
        """Announce a mute that has run out. Called periodically."""
        with self._lock:
            if not self._muted_until or now < self._muted_until:
                return
            missed = self._end_mute()
        self.send_text(f"🔔 Mute ended. {missed_text(missed)}")

    def _end_mute(self) -> int:
        missed = self._muted_events
        self._muted_until = 0.0
        self._muted_events = 0
        return missed

    def monitor_started(self, detail: str) -> None:
        self._enqueue("text", f"🟢 Monitor started · {format_time(time.time())}\n{detail}")

    def monitor_stopping(self) -> None:
        self._enqueue("text", f"🔴 Monitor stopping · {format_time(time.time())}")

    def on_event_start(self, event: EventStarted) -> None:
        if event.part != 1:
            return  # one alert per event; later parts arrive as clips
        with self._lock:
            if self._muted_until and event.wall < self._muted_until:
                self._muted_events += 1
                return
            if not self._allow(event.wall):
                return
            self._alerted.append(event.event_id)
        caption = f"🚨 {describe_reasons(event.reasons)} · {format_time(event.wall)}"
        if self._cfg.send_photos and event.snapshot.exists():
            self._enqueue("photo", caption, event.snapshot, created_at=event.wall)
        else:
            self._enqueue("text", caption, created_at=event.wall)

    def on_clip(self, clip: ClipFinished) -> None:
        with self._lock:
            if clip.event_id not in self._alerted:
                return
            # An event alerted before /mute can run on for many parts; mute covers
            # them too. A clip that failed to save is still reported.
            muted = bool(self._muted_until) and clip.ended_wall < self._muted_until
        when = format_time(clip.started_wall)
        if clip.video is None:
            self._enqueue("text", f"⚠️ Clip from {when} could not be saved: {clip.error}")
            return
        if muted or not self._cfg.send_videos:
            return
        parts = [f"🎥 {when}", f"{clip.ended_wall - clip.started_wall:.0f}s"]
        parts.append(describe_reasons(clip.reasons))
        if clip.part > 1:
            parts.append(f"part {clip.part}")
        self._enqueue("video", " · ".join(parts), clip.video, created_at=clip.ended_wall)

    def _allow(self, now: float) -> bool:
        """Rolling-hour alert limit. Caller holds the lock."""
        while self._recent and now - self._recent[0] > 3600:
            self._recent.popleft()
        limit = self._cfg.max_alerts_per_hour
        if len(self._recent) < limit:
            self._recent.append(now)
            if self._suppressed:
                self._enqueue(
                    "text",
                    f"🔔 Alerts resumed. {self._suppressed} event(s) during the limit were "
                    "recorded on the laptop but not sent.",
                )
                self._suppressed = 0
            return True
        if self._suppressed == 0:
            self._enqueue(
                "text",
                f"🔕 More than {limit} alerts in the last hour. Still recording locally; "
                "alerts resume when activity calms down.",
            )
        self._suppressed += 1
        return False

    def _enqueue(self, kind, text, path=None, created_at=None) -> None:
        try:
            self._outbox.enqueue(kind, text, path, created_at=created_at)
        except Exception:
            log.exception("could not enqueue %s message", kind)
            return
        self._on_enqueue()


def missed_text(n: int) -> str:
    if n == 0:
        return "No events while muted."
    return f"{n} event(s) while muted were recorded on the laptop but not sent."


class Sender(Protocol):
    def send_message(self, chat_id, text: str) -> dict: ...
    def send_photo(self, chat_id, path, caption: str = "") -> dict: ...
    def send_video(self, chat_id, path, caption: str = "") -> dict: ...


@dataclass(frozen=True)
class Outcome:
    status: str  # "idle" | "sent" | "retry" | "dead"
    retry_after: float | None = None
    error: str | None = None


class DeliveryWorker:
    def __init__(
        self,
        outbox: Outbox,
        sender: Sender,
        chat_id: int | str,
        cfg: OutboxConfig,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._outbox = outbox
        self._sender = sender
        self._chat_id = chat_id
        self._cfg = cfg
        self._clock = clock
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._deadline = 0.0
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="delivery", daemon=True)
        self._thread.start()

    def notify(self) -> None:
        """Wake the worker: a new message is waiting."""
        self._wake.set()

    def stop(self, drain_s: float = 10.0) -> None:
        """Keep delivering for up to ``drain_s`` (e.g. the "stopping" message), then exit."""
        self._deadline = time.monotonic() + drain_s
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(drain_s + 5)

    def deliver_one(self) -> Outcome:
        msg = self._outbox.next_pending()
        if msg is None:
            return Outcome("idle")
        text = self._caption(msg)
        try:
            if msg.kind == "photo":
                self._sender.send_photo(self._chat_id, msg.path, text)
            elif msg.kind == "video":
                self._sender.send_video(self._chat_id, msg.path, text)
            else:
                self._sender.send_message(self._chat_id, text)
        except RetryableError as exc:
            self._outbox.record_failure(msg.id, str(exc))
            return Outcome("retry", exc.retry_after, str(exc))
        except PermanentError as exc:
            self._give_up(msg, str(exc))
            return Outcome("dead", error=str(exc))
        except Exception as exc:  # a bug; never let one message wedge the queue
            log.exception("unexpected error delivering message %d", msg.id)
            self._give_up(msg, f"{type(exc).__name__}: {exc}")
            return Outcome("dead", error=str(exc))
        self._outbox.mark_sent(msg.id, self._clock())
        return Outcome("sent")

    def _give_up(self, msg: Message, error: str) -> None:
        self._outbox.mark_dead(msg.id, error)
        log.error("dropping %s message %d: %s", msg.kind, msg.id, error)
        if msg.kind != "text":
            # The attachment failed, but the alert itself should still arrive.
            self._outbox.enqueue(
                "text", f"{msg.text}\n(attachment not sent: {error})", created_at=msg.created_at
            )

    def _caption(self, msg: Message) -> str:
        delay = self._clock() - msg.created_at
        if delay > self._cfg.delayed_after_s:
            return f"⏰ Delayed {format_delay(delay)}\n{msg.text}"
        return msg.text

    def _run(self) -> None:
        backoff = self._cfg.retry_min_s
        failures = 0
        outage_since = 0.0
        next_prune = 0.0
        while True:
            stopping = self._stop.is_set()
            if stopping and time.monotonic() >= self._deadline:
                break
            outcome = self.deliver_one()
            if outcome.status == "idle":
                if stopping:
                    break
                if time.monotonic() >= next_prune:
                    self._prune()
                    next_prune = time.monotonic() + 3600
                self._wake.wait(5.0)
                self._wake.clear()
                continue
            if outcome.status == "retry":
                if failures == 0:
                    outage_since = self._clock()
                failures += 1
                delay = outcome.retry_after or backoff
                backoff = min(backoff * 2, self._cfg.retry_max_s)
                if failures == 1 or failures % 10 == 0:
                    log.warning(
                        "delivery failing (%d attempt(s), %d queued): %s; retrying in %.0fs",
                        failures, self._outbox.pending_count(), outcome.error, delay,
                    )  # fmt: skip
                self._sleep(delay)
                continue
            if failures:
                log.info("delivery restored after %d failed attempt(s)", failures)
                self._announce_restored(self._clock() - outage_since)
            failures = 0
            backoff = self._cfg.retry_min_s

    def _announce_restored(self, outage_s: float) -> None:
        """Tell the phone why a burst of late alerts is arriving."""
        if outage_s < self._cfg.delayed_after_s:
            return
        pending = self._outbox.pending_count()
        text = f"🌐 Connection restored after {format_delay(outage_s)}."
        if pending:
            text += f" Catching up on {pending} queued message(s)."
        try:
            # Ahead of the backlog it explains.
            self._outbox.enqueue("text", text, priority=PRIORITY_TEXT + 10)
        except Exception:
            log.exception("could not enqueue the connection-restored message")

    def _sleep(self, seconds: float) -> None:
        if self._stop.is_set():
            time.sleep(max(0.0, min(seconds, self._deadline - time.monotonic())))
        else:
            self._stop.wait(seconds)

    def _prune(self) -> None:
        try:
            removed = self._outbox.prune(self._cfg.keep_sent_days)
            if removed:
                log.info("pruned %d delivered message(s) from the outbox", removed)
        except Exception:
            log.exception("outbox prune failed")

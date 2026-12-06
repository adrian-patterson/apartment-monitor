from __future__ import annotations

import time
from pathlib import Path

from apartment_monitor.config import OutboxConfig, TelegramConfig
from apartment_monitor.notifier import AlertPolicy, DeliveryWorker, format_delay
from apartment_monitor.outbox import Outbox
from apartment_monitor.recorder import ClipFinished, EventStarted
from apartment_monitor.telegram import PermanentError, RetryableError

T0 = 1_764_000_000.0


def event(tmp_path, n=1, part=1, wall=T0):
    snap = tmp_path / f"e{n}.jpg"
    snap.write_bytes(b"jpg")
    return EventStarted(f"e{n}", part, snap, ("motion", "audio"), wall)


def clip(n=1, part=1, video=Path("/r/e.mp4"), error=None):
    return ClipFinished(
        f"e{n}", part, video, Path("s.jpg"), Path("m.json"), ("motion",),
        T0, T0 + 42, True, 0, error,
    )  # fmt: skip


def drain(box):
    out = []
    while (msg := box.next_pending()) is not None:
        out.append(msg)
        box.mark_sent(msg.id)
    return out


class TestAlertPolicy:
    def test_photo_on_start_video_on_clip(self, tmp_path):
        box = Outbox(tmp_path / "o.db")
        wakes = []
        policy = AlertPolicy(TelegramConfig(), box, on_enqueue=lambda: wakes.append(1))
        policy.on_event_start(event(tmp_path))
        policy.on_clip(clip())
        photo, video = drain(box)
        assert photo.kind == "photo" and "Motion + Sound" in photo.text
        assert video.kind == "video" and "42s" in video.text
        assert len(wakes) == 2

    def test_later_parts_do_not_alert_again(self, tmp_path):
        box = Outbox(tmp_path / "o.db")
        policy = AlertPolicy(TelegramConfig(), box)
        policy.on_event_start(event(tmp_path))
        policy.on_event_start(event(tmp_path, part=2))
        policy.on_clip(clip(part=2))
        kinds = [m.kind for m in drain(box)]
        assert kinds == ["photo", "video"]

    def test_text_only_when_photos_and_videos_off(self, tmp_path):
        box = Outbox(tmp_path / "o.db")
        policy = AlertPolicy(TelegramConfig(send_photos=False, send_videos=False), box)
        policy.on_event_start(event(tmp_path))
        policy.on_clip(clip())
        assert [m.kind for m in drain(box)] == ["text"]

    def test_failed_clip_reports_error(self, tmp_path):
        box = Outbox(tmp_path / "o.db")
        policy = AlertPolicy(TelegramConfig(), box)
        policy.on_event_start(event(tmp_path))
        policy.on_clip(clip(video=None, error="ffmpeg failed"))
        texts = [m.text for m in drain(box)]
        assert any("ffmpeg failed" in t for t in texts)

    def test_mute_stops_clips_of_an_event_already_alerted(self, tmp_path):
        box = Outbox(tmp_path / "o.db")
        policy = AlertPolicy(TelegramConfig(), box)
        policy.on_event_start(event(tmp_path))  # alerted, then muted mid-event
        drain(box)
        policy.mute(T0 + 3600)
        policy.on_clip(clip())
        policy.on_clip(clip(part=2))
        assert drain(box) == []
        policy.on_clip(clip(part=3, video=None, error="ffmpeg failed"))
        assert ["ffmpeg failed" in m.text for m in drain(box)] == [True]
        policy.unmute()
        policy.on_clip(clip(part=4))
        assert [m.kind for m in drain(box)] == ["video"]

    def test_hourly_limit_suppresses_then_resumes(self, tmp_path):
        box = Outbox(tmp_path / "o.db")
        policy = AlertPolicy(TelegramConfig(max_alerts_per_hour=2, send_photos=False), box)
        for i in range(5):
            policy.on_event_start(event(tmp_path, n=i, wall=T0 + i))
        policy.on_clip(clip(n=4))  # suppressed event: no clip either
        texts = [m.text for m in drain(box)]
        assert len(texts) == 3 and "🔕" in texts[2]
        policy.on_event_start(event(tmp_path, n=9, wall=T0 + 4000))
        texts = [m.text for m in drain(box)]
        assert any("3 event(s)" in t for t in texts) and any("🚨" in t for t in texts)


class FakeSender:
    def __init__(self, errors=()):
        self.errors = list(errors)
        self.sent = []

    def _send(self, kind, text, path=None):
        if self.errors:
            raise self.errors.pop(0)
        self.sent.append((kind, text, path))
        return {}

    def send_message(self, chat_id, text):
        return self._send("text", text)

    def send_photo(self, chat_id, path, caption=""):
        return self._send("photo", caption, path)

    def send_video(self, chat_id, path, caption=""):
        return self._send("video", caption, path)


class TestDeliveryWorker:
    def make(self, tmp_path, sender, now=T0):
        box = Outbox(tmp_path / "o.db")
        worker = DeliveryWorker(box, sender, 1, OutboxConfig(), clock=lambda: now)
        return box, worker

    def test_idle_when_empty(self, tmp_path):
        _, worker = self.make(tmp_path, FakeSender())
        assert worker.deliver_one().status == "idle"

    def test_retryable_keeps_message(self, tmp_path):
        sender = FakeSender([RetryableError("offline", retry_after=3)])
        box, worker = self.make(tmp_path, sender)
        box.enqueue("text", "hi", created_at=T0)
        outcome = worker.deliver_one()
        assert (outcome.status, outcome.retry_after) == ("retry", 3)
        assert worker.deliver_one().status == "sent"
        assert sender.sent == [("text", "hi", None)]

    def test_permanent_attachment_failure_falls_back_to_text(self, tmp_path):
        sender = FakeSender([PermanentError("too big")])
        box, worker = self.make(tmp_path, sender)
        box.enqueue("video", "🎥 clip", Path("/r/a.mp4"), created_at=T0)
        assert worker.deliver_one().status == "dead"
        assert worker.deliver_one().status == "sent"
        kind, text, _ = sender.sent[0]
        assert kind == "text" and "🎥 clip" in text and "too big" in text

    def test_late_delivery_is_marked_delayed(self, tmp_path):
        sender = FakeSender()
        box, worker = self.make(tmp_path, sender, now=T0 + 3 * 3600 + 120)
        box.enqueue("text", "alert", created_at=T0)
        worker.deliver_one()
        assert sender.sent[0][1].startswith("⏰ Delayed 3h 2m\nalert")

    def test_thread_drains_and_stops(self, tmp_path):
        sender = FakeSender()
        box, worker = self.make(tmp_path, sender)
        worker.start()
        for i in range(3):
            box.enqueue("text", f"m{i}", created_at=T0)
        worker.notify()
        worker.stop(drain_s=5)
        assert [t for _, t, _ in sender.sent] == ["m0", "m1", "m2"]


def test_format_delay():
    assert format_delay(42) == "42s"
    assert format_delay(150) == "2m"
    assert format_delay(3 * 3600 + 60) == "3h 1m"
    assert format_delay(2 * 86400 + 3600) == "2d 1h"

    def test_long_outage_is_announced_when_delivery_resumes(self, tmp_path):
        now = [T0]

        class SlowNetwork(FakeSender):
            def _send(self, kind, text, path=None):
                now[0] += 100  # each attempt takes 100 s of wall time
                return super()._send(kind, text, path)

        sender = SlowNetwork([RetryableError("offline", retry_after=0.01)] * 3)
        box = Outbox(tmp_path / "o.db")
        worker = DeliveryWorker(box, sender, 1, OutboxConfig(), clock=lambda: now[0])
        box.enqueue("text", "first", created_at=T0)
        box.enqueue("text", "second", created_at=T0)
        worker.start()
        deadline = time.monotonic() + 5
        while len(sender.sent) < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
        worker.stop(drain_s=1)
        texts = [t for _, t, _ in sender.sent]
        assert texts[0].endswith("first")
        assert texts[1] == "🌐 Connection restored after 5m. Catching up on 1 queued message(s)."
        assert texts[2].endswith("second")  # the backlog follows the announcement

    def test_short_blip_is_not_announced(self, tmp_path):
        now = [T0]

        class Blip(FakeSender):
            def _send(self, kind, text, path=None):
                now[0] += 1
                return super()._send(kind, text, path)

        sender = Blip([RetryableError("offline", retry_after=0.01)])
        box = Outbox(tmp_path / "o.db")
        worker = DeliveryWorker(box, sender, 1, OutboxConfig(), clock=lambda: now[0])
        box.enqueue("text", "only", created_at=T0)
        worker.start()
        deadline = time.monotonic() + 5
        while not sender.sent and time.monotonic() < deadline:
            time.sleep(0.01)
        worker.stop(drain_s=0.5)
        assert [t for _, t, _ in sender.sent] == ["only"]

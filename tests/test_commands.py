from __future__ import annotations

import os
from pathlib import Path

import pytest

from apartment_monitor.commands import (
    MAX_COMMAND_AGE_S,
    CommandHandler,
    CommandPoller,
    LiveState,
    parse_duration,
)
from apartment_monitor.config import TelegramConfig
from apartment_monitor.health import Power
from apartment_monitor.notifier import AlertPolicy
from apartment_monitor.outbox import Outbox
from apartment_monitor.recorder import EventStarted
from apartment_monitor.telegram import RetryableError

from .conftest import make_frame

T0 = 1_764_000_000.0  # matches make_frame's wall clock base
GB = 10**9


def drain(box):
    out = []
    while (msg := box.next_pending()) is not None:
        out.append(msg)
        box.mark_sent(msg.id)
    return out


@pytest.fixture
def env(tmp_path):
    class Env:
        now = T0 + 100

    e = Env()
    e.box = Outbox(tmp_path / "o.db")
    e.policy = AlertPolicy(TelegramConfig(send_photos=False), e.box)
    e.live = LiveState(audio_enabled=True, clock=lambda: T0)
    e.root = tmp_path / "rec"
    e.root.mkdir()
    e.handler = CommandHandler(
        e.policy, e.live, e.root,
        pending_count=e.box.pending_count,
        clock=lambda: e.now,
        disk_usage=lambda _p: (100 * GB, 40 * GB, 60 * GB),
        power=lambda: e.power,
    )  # fmt: skip
    e.power = None
    return e


def event(n, wall):
    return EventStarted(f"e{n}", 1, Path("/none.jpg"), ("motion",), wall)


@pytest.mark.parametrize(
    "text,seconds",
    [("90", 5400), ("30m", 1800), ("2h", 7200), ("1d", 86400), ("1h30m", 5400), ("2H", 7200)],
)
def test_parse_duration(text, seconds):
    assert parse_duration(text) == seconds


@pytest.mark.parametrize("text", ["", "soon", "h", "2x", "-1h"])
def test_parse_duration_rejects(text):
    assert parse_duration(text) is None


def test_snapshot_saved_to_disk_then_queued(env):
    env.live.on_frame(make_frame(99.5), recording=False)
    env.handler.handle("/snapshot")
    (msg,) = drain(env.box)
    assert msg.kind == "photo" and msg.text.startswith("📷 Live")
    assert msg.path.exists() and msg.path.parent.parent == env.root
    assert msg.path.name.endswith("_live.jpg")


def test_snapshot_without_recent_frame(env):
    env.live.on_frame(make_frame(0), recording=False)  # 100 s old
    env.handler.handle("/snapshot")
    (msg,) = drain(env.box)
    assert msg.kind == "text" and "camera may be down" in msg.text


def test_clip_sends_newest_finished_clip(env):
    day = env.root / "2026-11-28"
    day.mkdir()
    for name, mtime in [("10-00-00.mp4", 1), ("12-00-00.mp4", 3), ("11-00-00_p2.mp4", 2)]:
        (day / name).write_bytes(b"v")
        os.utime(day / name, (mtime, mtime))
    (day / "13-00-00.mp4.partial").write_bytes(b"v")
    env.handler.handle("/clip")
    (msg,) = drain(env.box)
    assert msg.kind == "video" and msg.path.name == "12-00-00.mp4"


def test_clip_when_none(env):
    env.handler.handle("/clip")
    assert "No clips" in drain(env.box)[0].text


def test_status_reports_health(env):
    for t in (99.0, 99.1, 99.2):
        env.live.on_frame(make_frame(t), recording=True)
    env.live.on_audio(T0 + 99, -42.0)
    env.box.enqueue("video", "queued", Path("/x.mp4"))
    env.handler.handle("/status")
    text = next(m.text for m in drain(env.box) if m.kind == "text")
    assert "Camera: ok, 10.0 fps" in text
    assert "Microphone: ok, -42 dBFS" in text
    assert "Recording now" in text
    assert "60.0 GB free (40% used)" in text
    assert "Queued messages: 1" in text
    assert "Power" not in text  # not reported on machines without sysfs power info


def test_status_shows_power(env):
    env.power = Power(False, 31)
    env.handler.handle("/status")
    assert "Power: ⚠️ on battery, 31%" in drain(env.box)[0].text


def test_status_flags_dead_camera_and_mic(env):
    env.handler.handle("/status")
    text = drain(env.box)[0].text
    assert "Camera: ⚠️ no frames (last never)" in text
    assert "Microphone: ⚠️ no audio" in text


def test_mute_suppresses_alerts_and_unmute_reports(env):
    env.handler.handle("/mute 2h")
    assert "muted until" in drain(env.box)[0].text
    env.policy.on_event_start(event(1, env.now + 60))
    env.policy.on_event_start(event(2, env.now + 120))
    assert drain(env.box) == []
    env.handler.handle("/status")
    assert "🔕 Muted until" in drain(env.box)[0].text
    env.handler.handle("/unmute")
    assert "2 event(s) while muted" in drain(env.box)[0].text
    env.policy.on_event_start(event(3, env.now + 180))
    assert "🚨" in drain(env.box)[0].text


def test_mute_expires_with_notice(env):
    env.handler.handle("/mute 30m")
    drain(env.box)
    env.policy.on_event_start(event(1, env.now + 60))
    env.policy.tick(env.now + 600)
    assert drain(env.box) == []
    env.policy.tick(env.now + 1801)
    assert "Mute ended. 1 event(s)" in drain(env.box)[0].text
    assert env.policy.muted_until == 0


def test_bad_mute_and_unknown_command(env):
    env.handler.handle("/mute forever")
    env.handler.handle("/unmute")
    env.handler.handle("/what")
    usage, not_muted, help_ = (m.text for m in drain(env.box))
    assert "Usage" in usage and "not muted" in not_muted and "/snapshot" in help_


def test_bot_suffix_is_stripped(env):
    env.handler.handle("/clip@my_monitor_bot")
    assert "No clips" in drain(env.box)[0].text


class FakeClient:
    def __init__(self, batches):
        self.batches = list(batches)
        self.offsets = []

    def get_updates(self, offset=None, timeout=0, allowed_updates=None):
        self.offsets.append(offset)
        batch = self.batches.pop(0)
        if isinstance(batch, Exception):
            raise batch
        return batch


def update(uid, text, chat=42, date=T0 + 100):
    return {"update_id": uid, "message": {"chat": {"id": chat}, "text": text, "date": date}}


class RecordingHandler:
    def __init__(self):
        self.seen = []

    def handle(self, text):
        self.seen.append(text)


def make_poller(client, handler, env):
    return CommandPoller(client, "42", handler, env.policy, clock=lambda: env.now)


def test_poller_only_obeys_configured_chat(env):
    handler = RecordingHandler()
    client = FakeClient([
        [update(1, "/status"), update(2, "/snapshot", chat=666), update(3, "hello")],
        [],
    ])  # fmt: skip
    poller = make_poller(client, handler, env)
    poller.poll_once()
    poller.poll_once()
    assert handler.seen == ["/status"]
    assert client.offsets == [None, 4]  # confirms everything it has seen


def test_poller_ignores_stale_commands(env):
    handler = RecordingHandler()
    stale = update(1, "/mute 1d", date=env.now - MAX_COMMAND_AGE_S - 1)
    make_poller(FakeClient([[stale]]), handler, env).poll_once()
    assert handler.seen == []


def test_poller_errors_propagate_for_backoff(env):
    poller = make_poller(FakeClient([RetryableError("offline")]), RecordingHandler(), env)
    with pytest.raises(RetryableError):
        poller.poll_once()

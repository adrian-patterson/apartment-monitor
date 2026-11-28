from __future__ import annotations

import pytest

from apartment_monitor.commands import LiveState
from apartment_monitor.config import HealthConfig
from apartment_monitor.health import HealthMonitor, Power, describe_power, read_power

from .conftest import make_frame

T0 = 1_764_000_000.0  # make_frame's wall clock base


class Env:
    def __init__(self, cfg=None, audio=True):
        cfg = cfg or HealthConfig()
        self.now = T0
        self.power = Power(True, 90)
        self.alerts: list[str] = []
        self.pings: list[str] = []
        self.ping_error: Exception | None = None
        self.live = LiveState(audio_enabled=audio, clock=lambda: T0)
        self.monitor = HealthMonitor(
            cfg, self.live, self.alerts.append,
            ping=self._ping, power=lambda: self.power, clock=lambda: self.now,
        )  # fmt: skip

    def _ping(self, url):
        if self.ping_error:
            raise self.ping_error
        self.pings.append(url)

    def tick(self, seconds, frame=True, audio=True):
        """Advance time, feeding frames/audio unless told not to, then check."""
        self.now += seconds
        if frame:
            self.live.on_frame(make_frame(self.now - T0), recording=False)
        if audio:
            self.live.on_audio(self.now, -60.0)
        self.monitor.check_once()


def test_all_healthy_is_silent():
    env = Env()
    for _ in range(5):
        env.tick(30)
    assert env.alerts == []


def test_nothing_reported_during_startup_grace():
    env = Env()
    env.tick(60, frame=False, audio=False)
    assert env.alerts == []
    env.tick(61, frame=False, audio=False)  # 121 s with nothing: past stale_after_s
    assert len(env.alerts) == 2
    assert env.alerts[0].startswith("📷 Camera down")
    assert env.alerts[1].startswith("🎙️ Microphone down")


def test_camera_down_once_then_back_with_duration():
    env = Env()
    env.tick(30)
    for _ in range(10):
        env.tick(30, frame=False)
    downs = [a for a in env.alerts if "Camera down" in a]
    assert len(downs) == 1 and "2m" in downs[0]
    env.tick(30)
    assert env.alerts[-1] == "📷 Camera back after 3m."


def test_mic_not_checked_when_disabled():
    env = Env(audio=False)
    for _ in range(10):
        env.tick(30, audio=False)
    assert env.alerts == []


def test_power_loss_restore_and_low_battery():
    env = Env()
    env.tick(30)
    env.power = Power(False, 64)
    env.tick(30)
    assert env.alerts == ["🔌 Power lost: running on battery (64%)."]
    env.power = Power(False, 19)
    env.tick(30)
    env.tick(30)
    assert env.alerts[-1] == "🪫 Battery at 19%; the monitor will stop soon."
    assert len(env.alerts) == 2
    env.power = Power(True, 20)
    env.tick(30)
    assert env.alerts[-1] == "🔌 Power restored after 1m (battery 20%)."


def test_power_alerts_can_be_turned_off():
    env = Env(HealthConfig(alert_on_power=False))
    env.tick(30)
    env.power = Power(False, 50)
    env.tick(30)
    assert env.alerts == []


def test_heartbeat_only_while_camera_works():
    env = Env(HealthConfig(heartbeat_url="https://hc.example/abc", heartbeat_interval_s=300))
    env.tick(30)
    assert env.pings == ["https://hc.example/abc"]
    for _ in range(9):
        env.tick(30)  # 270 s later: not due yet
    assert len(env.pings) == 1
    env.tick(30)
    assert len(env.pings) == 2
    for _ in range(20):
        env.tick(30, frame=False)  # camera dead: pings stop, the push monitor alerts
    assert len(env.pings) == 2


def test_failed_heartbeat_is_retried_at_next_check():
    env = Env(HealthConfig(heartbeat_url="https://hc.example/abc"))
    env.ping_error = OSError("offline")
    env.tick(30)
    env.ping_error = None
    env.tick(30)
    assert len(env.pings) == 1


def test_read_power_from_sysfs(tmp_path):
    def dev(name, **files):
        d = tmp_path / name
        d.mkdir()
        for k, v in files.items():
            (d / k).write_text(f"{v}\n")

    dev("AC", type="Mains", online=0)
    dev("BAT0", type="Battery", capacity=57)
    dev("hidpp_battery_0", type="Battery", scope="Device", capacity=5)  # a mouse
    assert read_power(tmp_path) == Power(False, 57)
    assert describe_power(Power(False, 57)) == "⚠️ on battery, 57%"
    assert describe_power(Power(True, 100)) == "mains, battery 100%"


@pytest.mark.parametrize("missing", [True, False])
def test_read_power_unavailable(tmp_path, missing):
    root = tmp_path / "none" if missing else tmp_path
    assert read_power(root) is None

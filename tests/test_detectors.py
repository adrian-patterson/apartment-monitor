import numpy as np

from apartment_monitor.config import AudioConfig, LightConfig, MotionConfig
from apartment_monitor.detectors import (
    AudioLevelDetector,
    Detection,
    LightDetector,
    MotionDetector,
    rms_dbfs,
    suppress_triggers,
)

from .conftest import make_image


def _textured(seed=0):
    rng = np.random.default_rng(seed)
    return rng.integers(60, 140, size=(240, 320, 3), dtype=np.uint8)


def test_motion_ignores_static_scene():
    det = MotionDetector(MotionConfig(warmup_frames=20))
    base = _textured()
    results = [det.update(base) for _ in range(60)]
    assert not any(r.triggered for r in results)


def test_motion_triggers_on_object_entering():
    det = MotionDetector(MotionConfig(warmup_frames=20))
    base = _textured()
    for _ in range(60):
        det.update(base)
    moved = base.copy()
    moved[60:180, 100:220] = 255  # ~19% of the frame
    r = det.update(moved)
    assert r.triggered
    assert r.score > 0.1


def test_motion_never_triggers_during_warmup():
    det = MotionDetector(MotionConfig(warmup_frames=50))
    for i in range(50):
        r = det.update(make_image(0 if i % 2 else 255))
        assert not r.triggered


def test_light_triggers_on_sudden_jump():
    det = LightDetector(LightConfig(warmup_frames=10, delta=35))
    for _ in range(20):
        assert not det.update(make_image(40)).triggered
    assert det.update(make_image(160)).triggered


def test_light_ignores_slow_ramp():
    det = LightDetector(LightConfig(warmup_frames=10, delta=35, baseline_alpha=0.01))
    results = [det.update(make_image(int(40 + i * 0.05))) for i in range(2400)]
    assert not any(r.triggered for r in results)


def test_rms_dbfs():
    assert rms_dbfs(np.zeros(100, dtype=np.int16)) < -150
    full = np.full(100, 32767, dtype=np.int16)
    assert abs(rms_dbfs(full)) < 0.01
    half = np.full(100, 16384, dtype=np.int16)
    assert abs(rms_dbfs(half) - (-6.02)) < 0.05


def test_audio_needs_baseline_then_triggers_on_loud_sound():
    cfg = AudioConfig(min_baseline_samples=10, margin_db=15, floor_dbfs=-50)
    det = AudioLevelDetector(cfg)
    for i in range(10):
        assert not det.update(i * 0.1, -60.0).triggered  # warming up
    assert not det.update(1.0, -55.0).triggered  # small bump
    r = det.update(1.1, -30.0)
    assert r.triggered and r.score == 30.0


def test_audio_floor_blocks_quiet_spikes():
    cfg = AudioConfig(min_baseline_samples=5, margin_db=15, floor_dbfs=-50)
    det = AudioLevelDetector(cfg)
    for i in range(10):
        det.update(i * 0.1, -90.0)
    assert not det.update(2.0, -60.0).triggered  # +30 dB but below the floor


def test_audio_baseline_window_slides():
    cfg = AudioConfig(min_baseline_samples=5, margin_db=15, baseline_window_s=1.0)
    det = AudioLevelDetector(cfg)
    for i in range(20):
        det.update(i * 0.1, -70.0)
    for i in range(20):
        det.update(2.0 + i * 0.1, -35.0)  # room got louder for a while
    assert not det.update(4.1, -30.0).triggered  # baseline has adapted


def test_suppress_triggers_keeps_scores_drops_triggers():
    detections = [Detection("light", 50.0, True), Detection("motion", 0.2, False)]
    assert suppress_triggers(detections) == [
        Detection("light", 50.0, False),
        Detection("motion", 0.2, False),
    ]

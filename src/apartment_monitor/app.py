"""Wires capture, detection and recording into the main loop."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from functools import partial

from .audio import AudioMonitor
from .camera import Camera
from .config import Config
from .detectors import AudioLevelDetector, Detection, LightDetector, MotionDetector
from .ffmpeg import FfmpegVideoSink, find_ffmpeg, mux_audio
from .frames import FrameRingBuffer
from .recorder import ClipFinished, EventStarted, Recorder
from .storage import Storage, enforce_retention

log = logging.getLogger(__name__)


class Monitor:
    def __init__(
        self,
        cfg: Config,
        on_event_start: Callable[[EventStarted], None] | None = None,
        on_clip: Callable[[ClipFinished], None] | None = None,
    ) -> None:
        self.cfg = cfg
        self._on_event_start = on_event_start
        self._on_clip = on_clip

    def run(self, stop: threading.Event) -> None:
        cfg = self.cfg
        ffmpeg = find_ffmpeg(cfg.recording.ffmpeg_path)
        log.info("using ffmpeg at %s; recordings in %s", ffmpeg, cfg.recording.directory)
        cfg.recording.directory.mkdir(parents=True, exist_ok=True)

        audio = self._start_audio()
        storage = Storage(cfg.recording.directory)
        recorder = Recorder(
            cfg.recording,
            storage,
            sink_factory=lambda path, size: FfmpegVideoSink(
                ffmpeg, path, size, cfg.camera.fps, cfg.recording.crf, cfg.recording.preset
            ),
            audio=audio,
            mux=partial(mux_audio, ffmpeg),
            on_event_start=self._on_event_start,
            on_clip=self._on_clip,
        )
        camera = Camera(cfg.camera, stop)
        ring = FrameRingBuffer(cfg.recording.pre_roll_s)
        motion = MotionDetector(cfg.motion) if cfg.motion.enabled else None
        light = LightDetector(cfg.light) if cfg.light.enabled else None
        audio_det = AudioLevelDetector(cfg.audio) if audio is not None else None

        stats = _Stats()
        next_stats = time.monotonic() + cfg.stats_interval_s
        next_retention = time.monotonic()
        try:
            while not stop.is_set():
                frame = camera.read()
                if frame is None:
                    continue
                ring.push(frame)
                detections: list[Detection] = []
                if motion is not None:
                    detections.append(motion.update(frame.image))
                if light is not None:
                    detections.append(light.update(frame.image))
                if audio_det is not None:
                    detections.extend(audio_det.update(ts, db) for ts, db in audio.drain_levels())
                recorder.update(
                    frame, detections, ring.snapshot() if not recorder.recording else []
                )
                stats.add(detections)

                now = time.monotonic()
                if now >= next_stats:
                    stats.log(cfg.stats_interval_s, recorder.recording)
                    stats = _Stats()
                    next_stats = now + cfg.stats_interval_s
                if now >= next_retention:
                    self._retention()
                    next_retention = now + cfg.retention.check_interval_s
        finally:
            log.info("shutting down")
            recorder.close()
            if audio is not None:
                audio.stop()
            camera.release()

    def _start_audio(self) -> AudioMonitor | None:
        if not self.cfg.audio.enabled:
            return None
        audio = AudioMonitor(self.cfg.audio, self.cfg.recording.pre_roll_s)
        try:
            audio.start()
        except Exception as exc:
            log.error("audio disabled: %s", exc)
            return None
        return audio

    def _retention(self) -> None:
        r = self.cfg.retention
        try:
            enforce_retention(
                self.cfg.recording.directory, r.max_age_days, r.max_disk_used_fraction
            )
        except Exception:
            log.exception("retention failed")


class _Stats:
    """Per-interval counters, logged for tuning thresholds."""

    def __init__(self) -> None:
        self.frames = 0
        self.max_score: dict[str, float] = {}
        self.triggers: dict[str, int] = {}

    def add(self, detections: list[Detection]) -> None:
        self.frames += 1
        for d in detections:
            self.max_score[d.kind] = max(self.max_score.get(d.kind, d.score), d.score)
            if d.triggered:
                self.triggers[d.kind] = self.triggers.get(d.kind, 0) + 1

    def log(self, interval: float, recording: bool) -> None:
        scores = " ".join(f"{k}={v:.3f}" for k, v in sorted(self.max_score.items()))
        trig = " ".join(f"{k}={v}" for k, v in sorted(self.triggers.items())) or "none"
        log.info(
            "stats: %.1f fps | max scores %s | triggers %s | recording=%s",
            self.frames / interval, scores or "-", trig, recording,
        )  # fmt: skip

"""Change detectors. Each one is fed a sample and returns a Detection.

Detectors are pure (no I/O, no clocks) so they can be tested with synthetic data.
"""

from __future__ import annotations

import statistics
from collections import deque
from dataclasses import dataclass, replace

import cv2
import numpy as np

from .config import AudioConfig, LightConfig, MotionConfig


@dataclass(frozen=True, slots=True)
class Detection:
    kind: str  # "motion" | "light" | "audio"
    score: float
    triggered: bool


def suppress_triggers(detections: list[Detection]) -> list[Detection]:
    """Keep the scores (for stats) but drop every trigger, e.g. during startup."""
    return [replace(d, triggered=False) if d.triggered else d for d in detections]


class MotionDetector:
    """Background subtraction: triggers when enough of the frame changes."""

    kind = "motion"

    def __init__(self, cfg: MotionConfig) -> None:
        self._cfg = cfg
        self._bg = cv2.createBackgroundSubtractorMOG2(
            history=cfg.history, varThreshold=cfg.var_threshold, detectShadows=True
        )
        self._kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
        self._frames_seen = 0

    def update(self, image: np.ndarray) -> Detection:
        gray = _prepare(image, self._cfg.process_width)
        mask = self._bg.apply(gray)
        # MOG2 marks shadows as 127; keep only confident foreground (255).
        _, mask = cv2.threshold(mask, 200, 255, cv2.THRESH_BINARY)
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, self._kernel)
        fraction = cv2.countNonZero(mask) / mask.size
        self._frames_seen += 1
        warmed_up = self._frames_seen > self._cfg.warmup_frames
        triggered = warmed_up and fraction >= self._cfg.min_area_fraction
        return Detection(self.kind, fraction, triggered)


class LightDetector:
    """Triggers on a sudden change in overall brightness (lights on/off)."""

    kind = "light"

    def __init__(self, cfg: LightConfig) -> None:
        self._cfg = cfg
        self._baseline: float | None = None
        self._frames_seen = 0

    def update(self, image: np.ndarray) -> Detection:
        brightness = float(_prepare(image, 160, blur=False).mean())
        self._frames_seen += 1
        if self._baseline is None:
            self._baseline = brightness
        delta = abs(brightness - self._baseline)
        warmed_up = self._frames_seen > self._cfg.warmup_frames
        triggered = warmed_up and delta >= self._cfg.delta
        alpha = self._cfg.baseline_alpha
        self._baseline += alpha * (brightness - self._baseline)
        return Detection(self.kind, delta, triggered)


class AudioLevelDetector:
    """Triggers when loudness rises well above the rolling median baseline."""

    kind = "audio"

    def __init__(self, cfg: AudioConfig) -> None:
        self._cfg = cfg
        self._levels: deque[tuple[float, float]] = deque()

    def update(self, ts: float, level_dbfs: float) -> Detection:
        cfg = self._cfg
        baseline = None
        if len(self._levels) >= cfg.min_baseline_samples:
            baseline = statistics.median(level for _, level in self._levels)
        excess = level_dbfs - baseline if baseline is not None else 0.0
        triggered = (
            baseline is not None and level_dbfs >= cfg.floor_dbfs and excess >= cfg.margin_db
        )
        self._levels.append((ts, level_dbfs))
        while self._levels and ts - self._levels[0][0] > cfg.baseline_window_s:
            self._levels.popleft()
        return Detection(self.kind, excess, triggered)


def rms_dbfs(samples: np.ndarray) -> float:
    """Loudness of int16 PCM samples in dB relative to full scale (0 = max)."""
    if samples.size == 0:
        return -200.0
    x = samples.astype(np.float32) / 32768.0
    rms = float(np.sqrt(np.mean(x * x)))
    return 20.0 * np.log10(max(rms, 1e-10))


def _prepare(image: np.ndarray, width: int, blur: bool = True) -> np.ndarray:
    h, w = image.shape[:2]
    if w > width:
        image = cv2.resize(
            image, (width, max(1, round(h * width / w))), interpolation=cv2.INTER_AREA
        )
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY) if image.ndim == 3 else image
    return cv2.GaussianBlur(gray, (5, 5), 0) if blur else gray

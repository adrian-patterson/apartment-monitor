"""Microphone capture: loudness levels for detection, plus WAV segments for clips.

PortAudio delivers blocks on its own thread. The callback only timestamps and
queues them; a worker thread computes levels, keeps the pre-roll, and writes the
active segment. If the device disappears, the stream is reopened with backoff.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
import wave
from collections import deque
from pathlib import Path

import numpy as np

from .config import AudioConfig
from .detectors import rms_dbfs

log = logging.getLogger(__name__)


class AudioMonitor:
    def __init__(self, cfg: AudioConfig, pre_roll_s: float) -> None:
        self._cfg = cfg
        self._pre_roll_s = pre_roll_s
        self._blocks: queue.Queue[tuple[float, np.ndarray]] = queue.Queue(maxsize=1000)
        self._levels: deque[tuple[float, float]] = deque(maxlen=10_000)
        self._ring: deque[tuple[float, np.ndarray]] = deque()
        self._lock = threading.Lock()
        self._segment: wave.Wave_write | None = None
        self._segment_path: Path | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.dropped_blocks = 0

    def start(self) -> None:
        import sounddevice  # noqa: F401  (fail fast here if PortAudio is missing)

        self._thread = threading.Thread(target=self._run, name="audio", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
        self.end_segment()

    def drain_levels(self) -> list[tuple[float, float]]:
        """Return (monotonic time, dBFS) pairs measured since the last call."""
        with self._lock:
            levels = list(self._levels)
            self._levels.clear()
        return levels

    def begin_segment(self, path: Path, since_mono: float) -> None:
        with self._lock:
            self._close_segment_locked()
            path.parent.mkdir(parents=True, exist_ok=True)
            seg = wave.open(str(path), "wb")
            seg.setnchannels(1)
            seg.setsampwidth(2)
            seg.setframerate(self._cfg.samplerate)
            for ts, block in self._ring:
                if ts >= since_mono:
                    seg.writeframes(block.tobytes())
            self._segment, self._segment_path = seg, path

    def end_segment(self) -> Path | None:
        with self._lock:
            return self._close_segment_locked()

    def _close_segment_locked(self) -> Path | None:
        path = self._segment_path
        if self._segment is not None:
            self._segment.close()
        self._segment, self._segment_path = None, None
        return path

    def _callback(self, indata, frames, time_info, status) -> None:
        if status:
            log.debug("audio status: %s", status)
        try:
            self._blocks.put_nowait((time.monotonic(), indata[:, 0].copy()))
        except queue.Full:
            self.dropped_blocks += 1

    def _run(self) -> None:
        import sounddevice as sd

        delay = 1.0
        while not self._stop.is_set():
            try:
                with sd.InputStream(
                    samplerate=self._cfg.samplerate,
                    channels=1,
                    dtype="int16",
                    blocksize=int(self._cfg.samplerate * self._cfg.block_s),
                    device=self._cfg.device,
                    callback=self._callback,
                ) as stream:
                    log.info("audio input open: %s", stream.device)
                    delay = 1.0
                    self._pump(stream)
            except Exception as exc:
                log.warning("audio input failed (%s); retrying in %.0fs", exc, delay)
            if self._stop.wait(delay):
                return
            delay = min(delay * 2, 60.0)

    def _pump(self, stream) -> None:
        last_block = time.monotonic()
        while not self._stop.is_set():
            try:
                ts, block = self._blocks.get(timeout=1.0)
            except queue.Empty:
                if not stream.active or time.monotonic() - last_block > 10:
                    raise RuntimeError("no audio blocks received") from None
                continue
            last_block = ts
            level = rms_dbfs(block)
            with self._lock:
                self._levels.append((ts, level))
                self._ring.append((ts, block))
                while self._ring and ts - self._ring[0][0] > self._pre_roll_s:
                    self._ring.popleft()
                if self._segment is not None:
                    self._segment.writeframes(block.tobytes())

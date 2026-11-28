"""Captured frames and the in-memory pre-roll buffer."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True, slots=True)
class Frame:
    image: np.ndarray  # BGR, as returned by OpenCV
    mono: float  # time.monotonic() at capture; use for durations
    wall: float  # time.time() at capture; use for timestamps shown to people


class FrameRingBuffer:
    """Keeps the most recent ``seconds`` of frames (the pre-roll).

    Memory is bounded: at 1280x720 and 10 fps, 10 s of pre-roll is ~280 MB.
    """

    def __init__(self, seconds: float) -> None:
        self._seconds = seconds
        self._frames: deque[Frame] = deque()

    def push(self, frame: Frame) -> None:
        self._frames.append(frame)
        while self._frames and frame.mono - self._frames[0].mono > self._seconds:
            self._frames.popleft()

    def snapshot(self) -> list[Frame]:
        return list(self._frames)

    def clear(self) -> None:
        self._frames.clear()

    def __len__(self) -> int:
        return len(self._frames)

from __future__ import annotations

import threading
import time

import numpy as np

from apartment_monitor import camera as camera_mod
from apartment_monitor.camera import Camera
from apartment_monitor.config import CameraConfig


class FakeCapture:
    def __init__(self, opened):
        self._opened = opened

    def isOpened(self):
        return self._opened

    def set(self, *_):
        return True

    def get(self, *_):
        return 640

    def read(self):
        return True, np.zeros((4, 4, 3), np.uint8)

    def release(self):
        pass


def test_unavailable_camera_never_blocks_the_loop(monkeypatch):
    attempts = []

    def fake_capture(device, backend):
        attempts.append(time.monotonic())
        return FakeCapture(opened=len(attempts) >= 3)

    monkeypatch.setattr(camera_mod.cv2, "VideoCapture", fake_capture)
    cam = Camera(CameraConfig(reconnect_delay_s=0.2, fps=1000), threading.Event())

    start = time.monotonic()
    frame = None
    calls = []
    while frame is None and time.monotonic() - start < 5:
        t = time.monotonic()
        frame = cam.read()
        calls.append(time.monotonic() - t)

    assert frame is not None
    assert len(attempts) == 3
    assert max(calls) < 1.2  # each read returns promptly, even while waiting to retry
    # Backoff doubles: retry after 0.2 s, then 0.4 s.
    assert attempts[1] - attempts[0] >= 0.19
    assert attempts[2] - attempts[1] >= 0.39

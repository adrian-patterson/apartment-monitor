"""Webcam capture with frame-rate limiting and automatic reconnect."""

from __future__ import annotations

import logging
import sys
import threading
import time

import cv2

from .config import CameraConfig
from .frames import Frame

log = logging.getLogger(__name__)

MAX_RETRY_S = 300.0


class Camera:
    """Reads frames at the camera's own pace and hands out ``fps`` of them.

    Reading every frame (rather than sleeping between reads) keeps the driver's
    buffer drained, so the frames handed out are current, not seconds old.
    """

    def __init__(self, cfg: CameraConfig, stop: threading.Event) -> None:
        self._cfg = cfg
        self._stop = stop
        self._cap: cv2.VideoCapture | None = None
        self._period = 1.0 / cfg.fps
        self._last_emit = 0.0
        self._failures = 0
        self._next_open = 0.0
        self._retry_delay = cfg.reconnect_delay_s

    def open(self) -> bool:
        """Try once to open the camera. On failure the next attempt is scheduled
        with exponential backoff, and ``read`` keeps returning None until then."""
        backend = cv2.CAP_V4L2 if sys.platform.startswith("linux") else cv2.CAP_ANY
        cap = cv2.VideoCapture(self._cfg.device, backend)
        if cap.isOpened():
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, self._cfg.width)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self._cfg.height)
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            self._cap = cap
            self._failures = 0
            self._retry_delay = self._cfg.reconnect_delay_s
            log.info(
                "camera %s open at %dx%d",
                self._cfg.device,
                int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)),
                int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)),
            )
            return True
        cap.release()
        log.warning("camera %s unavailable; retrying in %.0fs", self._cfg.device, self._retry_delay)
        self._next_open = time.monotonic() + self._retry_delay
        self._retry_delay = min(self._retry_delay * 2, MAX_RETRY_S)
        return False

    def read(self) -> Frame | None:
        """Return the next frame due for processing, or None (dropped, failed,
        or the camera is closed and waiting to retry).

        Never waits more than about a second, so the caller's loop keeps running
        (and keeps telling systemd it is alive) while the camera is unavailable.
        """
        if self._cap is None:
            wait = self._next_open - time.monotonic()
            if wait > 0:
                self._stop.wait(min(wait, 1.0))
                return None
            if not self.open():
                return None
        ok, image = self._cap.read()
        if not ok or image is None:
            self._failures += 1
            if self._failures >= self._cfg.max_read_failures:
                log.warning("camera stopped delivering frames; reopening")
                self.release()
                self._next_open = time.monotonic() + self._cfg.reconnect_delay_s
            else:
                time.sleep(0.05)
            return None
        self._failures = 0
        now = time.monotonic()
        if now - self._last_emit < self._period * 0.95:
            return None
        self._last_emit = now
        return Frame(image=image, mono=now, wall=time.time())

    def release(self) -> None:
        if self._cap is not None:
            self._cap.release()
            self._cap = None

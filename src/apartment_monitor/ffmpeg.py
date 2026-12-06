"""Video encoding through an ffmpeg subprocess."""

from __future__ import annotations

import logging
import queue
import shutil
import subprocess
import threading
from pathlib import Path

import cv2
import numpy as np

log = logging.getLogger(__name__)

_STOP = object()

# ffmpeg runs in its own session so that Ctrl+C in a terminal (SIGINT to the whole
# foreground process group) reaches only the monitor, which then closes ffmpeg's
# input and the clip is finalized. Signalled directly, ffmpeg exits 255 and the
# clip being recorded is lost.
_OWN_SESSION = True


def find_ffmpeg(explicit: str | None = None) -> str:
    """Configured path, else ffmpeg on PATH, else the binary bundled by imageio-ffmpeg."""
    if explicit:
        return explicit
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception as exc:  # pragma: no cover - depends on the machine
        raise RuntimeError("ffmpeg not found: install it or set recording.ffmpeg_path") from exc


def frames_to_emit(t0: float, fps: float, written: int, mono: float, max_repeat: int) -> int:
    """How many copies of a frame captured at ``mono`` keep the output in real time.

    The encoder runs at a constant frame rate but capture timing jitters, so a
    frame may be dropped (0), written once, or repeated to fill a gap. Repeats
    are capped so a long camera stall cannot flood the encoder.
    """
    target = round((mono - t0) * fps)
    return max(0, min(target - written + 1, max_repeat))


class FfmpegVideoSink:
    """Streams BGR frames into an H.264 MP4. ``write`` never blocks the caller.

    Frames are queued for a writer thread. If the encoder falls behind and the
    queue is full, frames are dropped (and counted) rather than stalling capture.
    """

    def __init__(
        self,
        ffmpeg: str,
        path: Path,
        size: tuple[int, int],
        fps: float,
        crf: int,
        preset: str,
        queue_frames: int = 600,
    ) -> None:
        self.path = path
        self._size = size
        self._fps = fps
        self._queue: queue.Queue = queue.Queue(maxsize=queue_frames)
        self.dropped = 0
        self._t0: float | None = None
        self._written = 0
        self._error: str | None = None
        w, h = size
        cmd = [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
            "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{w}x{h}", "-r", f"{fps:g}",
            "-i", "-",
            "-an", "-c:v", "libx264", "-preset", preset, "-crf", str(crf),
            "-pix_fmt", "yuv420p", "-movflags", "+faststart",
            "-f", "mp4", str(path),
        ]  # fmt: skip
        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            start_new_session=_OWN_SESSION,
        )
        self._thread = threading.Thread(target=self._run, name="video-sink", daemon=True)
        self._thread.start()

    def write(self, image: np.ndarray, mono: float) -> None:
        try:
            self._queue.put_nowait((image, mono))
        except queue.Full:
            self.dropped += 1
            if self.dropped == 1 or self.dropped % 100 == 0:
                log.warning("encoder behind; dropped %d frame(s) for %s", self.dropped, self.path)

    def close(self, timeout: float = 120.0) -> None:
        """Flush, wait for ffmpeg, and raise if encoding failed."""
        self._queue.put(_STOP)
        self._thread.join(timeout)
        try:
            # communicate() closes stdin (signalling end of stream) and reaps ffmpeg.
            _, stderr = self._proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            self._proc.kill()
            _, stderr = self._proc.communicate()
            raise RuntimeError(f"ffmpeg timed out writing {self.path}") from None
        if self._error or self._proc.returncode != 0:
            detail = self._error or stderr.decode(errors="replace").strip()
            raise RuntimeError(f"ffmpeg failed ({self._proc.returncode}) for {self.path}: {detail}")

    def _run(self) -> None:
        w, h = self._size
        max_repeat = max(1, int(self._fps * 10))
        while True:
            item = self._queue.get()
            if item is _STOP:
                return
            if self._error:
                continue  # drain so close() can finish
            image, mono = item
            if self._t0 is None:
                self._t0 = mono
            n = frames_to_emit(self._t0, self._fps, self._written, mono, max_repeat)
            if n == 0:
                continue
            if image.shape[1] != w or image.shape[0] != h:
                image = cv2.resize(image, (w, h))
            data = np.ascontiguousarray(image).tobytes()
            try:
                for _ in range(n):
                    self._proc.stdin.write(data)
                self._written += n
            except (BrokenPipeError, OSError) as exc:
                self._error = f"pipe closed: {exc}"


def mux_audio(ffmpeg: str, video: Path, audio: Path, out: Path, timeout: float = 120.0) -> None:
    """Combine a video-only MP4 and a WAV into ``out`` (video stream copied, audio AAC)."""
    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(video), "-i", str(audio),
        "-map", "0:v:0", "-map", "1:a:0",
        "-c:v", "copy", "-c:a", "aac", "-b:a", "64k", "-shortest",
        "-movflags", "+faststart", "-f", "mp4", str(out),
    ]  # fmt: skip
    result = subprocess.run(
        cmd, capture_output=True, timeout=timeout, start_new_session=_OWN_SESSION
    )
    if result.returncode != 0:
        raise RuntimeError(f"audio mux failed: {result.stderr.decode(errors='replace').strip()}")

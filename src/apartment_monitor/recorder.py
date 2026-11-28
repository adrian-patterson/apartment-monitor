"""Turns detections into clips: pre-roll, post-roll, splitting, finalizing.

State machine::

    idle --trigger--> recording --(post_roll_s without a trigger)--> idle
                         |
                         +--(max_clip_s reached)--> next part of the same event

The capture loop calls ``update`` once per frame and must never wait on disk or
ffmpeg, so encoding happens in the sink's thread and finalizing (closing the
encoder, muxing audio, writing metadata) runs on a background executor.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Iterable
from concurrent.futures import Executor, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Protocol

import cv2
import numpy as np

from .config import RecordingConfig
from .detectors import Detection
from .frames import Frame
from .storage import PARTIAL, ClipPaths, Storage, write_bytes_atomic, write_json_atomic

log = logging.getLogger(__name__)


class VideoSink(Protocol):
    dropped: int

    def write(self, image: np.ndarray, mono: float) -> None: ...
    def close(self) -> None: ...


class AudioSegmenter(Protocol):
    def begin_segment(self, path: Path, since_mono: float) -> None: ...
    def end_segment(self) -> Path | None: ...


SinkFactory = Callable[[Path, tuple[int, int]], VideoSink]
Muxer = Callable[[Path, Path, Path], None]


@dataclass(frozen=True)
class EventStarted:
    """Emitted as soon as a clip starts; the snapshot is already on disk."""

    event_id: str
    part: int
    snapshot: Path
    reasons: tuple[str, ...]
    wall: float


@dataclass(frozen=True)
class ClipFinished:
    """Emitted when a clip is complete on disk (or failed to encode)."""

    event_id: str
    part: int
    video: Path | None
    snapshot: Path
    metadata: Path
    reasons: tuple[str, ...]
    started_wall: float
    ended_wall: float
    has_audio: bool
    dropped_frames: int
    error: str | None = None


@dataclass
class _Active:
    event_id: str
    part: int
    paths: ClipPaths
    sink: VideoSink
    started_mono: float
    started_wall: float
    last_trigger_mono: float
    reasons: set[str] = field(default_factory=set)
    recording_audio: bool = False


class Recorder:
    def __init__(
        self,
        cfg: RecordingConfig,
        storage: Storage,
        sink_factory: SinkFactory,
        audio: AudioSegmenter | None = None,
        mux: Muxer | None = None,
        executor: Executor | None = None,
        on_event_start: Callable[[EventStarted], None] | None = None,
        on_clip: Callable[[ClipFinished], None] | None = None,
    ) -> None:
        self._cfg = cfg
        self._storage = storage
        self._sink_factory = sink_factory
        self._audio = audio
        self._mux = mux
        self._owns_executor = executor is None
        self._executor = executor or ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="finalize"
        )
        self._on_event_start = on_event_start
        self._on_clip = on_clip
        self._active: _Active | None = None

    @property
    def recording(self) -> bool:
        return self._active is not None

    def update(self, frame: Frame, detections: Iterable[Detection], pre_roll: list[Frame]) -> None:
        """Feed one frame. ``pre_roll`` must already include ``frame`` as its last item."""
        reasons = {d.kind for d in detections if d.triggered}
        act = self._active
        if act is None:
            if reasons:
                self._start(frame, reasons, pre_roll or [frame])
            return

        act.sink.write(frame.image, frame.mono)
        if reasons:
            act.last_trigger_mono = frame.mono
            act.reasons |= reasons

        if frame.mono - act.last_trigger_mono >= self._cfg.post_roll_s:
            self._finish(frame.wall)
        elif frame.mono - act.started_mono >= self._cfg.max_clip_s:
            self._finish(frame.wall)
            self._start(
                frame,
                set(act.reasons),
                [],
                event_id=act.event_id,
                part=act.part + 1,
                last_trigger_mono=act.last_trigger_mono,
            )

    def close(self) -> None:
        """Finish any clip in progress and wait for finalizing to complete."""
        if self._active is not None:
            self._finish(datetime.now().timestamp())
        if self._owns_executor:
            self._executor.shutdown(wait=True)

    def _start(
        self,
        frame: Frame,
        reasons: set[str],
        pre_roll: list[Frame],
        event_id: str | None = None,
        part: int = 1,
        last_trigger_mono: float | None = None,
    ) -> None:
        event_id = event_id or self._storage.new_event_id(frame.wall)
        paths = self._storage.paths(event_id, part)
        paths.video.parent.mkdir(parents=True, exist_ok=True)

        ok, jpeg = cv2.imencode(".jpg", frame.image, [cv2.IMWRITE_JPEG_QUALITY, 85])
        if ok:
            write_bytes_atomic(paths.snapshot, jpeg.tobytes())

        h, w = frame.image.shape[:2]
        sink = self._sink_factory(paths.video_partial, (w, h))
        for f in pre_roll:
            sink.write(f.image, f.mono)

        first = pre_roll[0] if pre_roll else frame
        act = _Active(
            event_id=event_id,
            part=part,
            paths=paths,
            sink=sink,
            started_mono=first.mono,
            started_wall=first.wall,
            last_trigger_mono=frame.mono if last_trigger_mono is None else last_trigger_mono,
            reasons=set(reasons),
        )
        if self._audio is not None:
            try:
                self._audio.begin_segment(paths.audio_partial, first.mono)
                act.recording_audio = True
            except Exception:
                log.exception("could not start audio segment for %s", event_id)
        self._active = act
        log.info("event %s part %d started (%s)", event_id, part, ", ".join(sorted(reasons)))
        self._emit(
            self._on_event_start,
            EventStarted(event_id, part, paths.snapshot, tuple(sorted(reasons)), frame.wall),
        )

    def _finish(self, ended_wall: float) -> None:
        act, self._active = self._active, None
        assert act is not None
        audio_path = None
        if act.recording_audio and self._audio is not None:
            try:
                audio_path = self._audio.end_segment()
            except Exception:
                log.exception("could not end audio segment for %s", act.event_id)
        self._executor.submit(self._finalize, act, audio_path, ended_wall)

    def _finalize(self, act: _Active, audio_path: Path | None, ended_wall: float) -> None:
        paths = act.paths
        error = None
        video: Path | None = None
        has_audio = False
        try:
            act.sink.close()
        except Exception as exc:
            error = str(exc)
            log.error("encoding failed for %s part %d: %s", act.event_id, act.part, exc)

        if error is None:
            video = paths.video
            usable_audio = audio_path is not None and audio_path.exists()
            if usable_audio and audio_path.stat().st_size > 44 and self._mux is not None:
                muxed = paths.video.with_name(paths.video.name + ".mux" + PARTIAL)
                try:
                    self._mux(paths.video_partial, audio_path, muxed)
                    os.replace(muxed, paths.video)
                    paths.video_partial.unlink()
                    audio_path.unlink()
                    has_audio = True
                except Exception as exc:
                    log.warning("keeping video without audio for %s: %s", act.event_id, exc)
                    muxed.unlink(missing_ok=True)
                    os.replace(paths.video_partial, paths.video)
                    os.replace(audio_path, paths.video.with_suffix(".wav"))
            else:
                os.replace(paths.video_partial, paths.video)
                if usable_audio:
                    audio_path.unlink()

        result = ClipFinished(
            event_id=act.event_id,
            part=act.part,
            video=video,
            snapshot=paths.snapshot,
            metadata=paths.metadata,
            reasons=tuple(sorted(act.reasons)),
            started_wall=act.started_wall,
            ended_wall=ended_wall,
            has_audio=has_audio,
            dropped_frames=act.sink.dropped,
            error=error,
        )
        try:
            write_json_atomic(
                paths.metadata,
                {
                    "event_id": result.event_id,
                    "part": result.part,
                    "video": result.video.name if result.video else None,
                    "snapshot": result.snapshot.name,
                    "reasons": list(result.reasons),
                    "started_at": _iso(result.started_wall),
                    "ended_at": _iso(result.ended_wall),
                    "duration_s": round(result.ended_wall - result.started_wall, 1),
                    "has_audio": result.has_audio,
                    "dropped_frames": result.dropped_frames,
                    "error": result.error,
                },
            )
        except Exception:
            log.exception("could not write metadata for %s", act.event_id)
        log.info(
            "event %s part %d saved: %s (%.0fs)",
            act.event_id, act.part, video or "FAILED", ended_wall - act.started_wall,
        )  # fmt: skip
        self._emit(self._on_clip, result)

    @staticmethod
    def _emit(callback, payload) -> None:
        if callback is None:
            return
        try:
            callback(payload)
        except Exception:
            log.exception("event callback failed")


def _iso(wall: float) -> str:
    return datetime.fromtimestamp(wall).astimezone().isoformat(timespec="seconds")

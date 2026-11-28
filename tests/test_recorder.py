import json
from pathlib import Path

import pytest

from apartment_monitor.config import RecordingConfig
from apartment_monitor.detectors import Detection
from apartment_monitor.frames import FrameRingBuffer
from apartment_monitor.recorder import Recorder
from apartment_monitor.storage import Storage

from .conftest import make_frame

FPS = 10
MOTION = [Detection("motion", 0.2, True)]
QUIET = [Detection("motion", 0.0, False)]


class FakeSink:
    def __init__(self, path: Path, size):
        self.path, self.size = path, size
        self.frames: list[float] = []
        self.dropped = 0
        self.closed = False
        path.write_bytes(b"")  # ffmpeg would create the file

    def write(self, image, mono):
        self.frames.append(mono)

    def close(self):
        self.closed = True
        self.path.write_bytes(b"video")


class FakeAudio:
    def __init__(self):
        self.active: Path | None = None
        self.calls = []

    def begin_segment(self, path, since_mono):
        self.active = path
        self.calls.append(("begin", since_mono))
        path.write_bytes(b"R" * 100)

    def end_segment(self):
        path, self.active = self.active, None
        self.calls.append(("end",))
        return path


class Harness:
    def __init__(self, tmp_path, executor, audio=None, mux=None, **cfg):
        self.sinks: list[FakeSink] = []
        self.started, self.finished = [], []
        self.cfg = RecordingConfig(directory=tmp_path, **cfg)
        self.ring = FrameRingBuffer(self.cfg.pre_roll_s)
        self.rec = Recorder(
            self.cfg,
            Storage(tmp_path),
            sink_factory=self._sink,
            audio=audio,
            mux=mux,
            executor=executor,
            on_event_start=self.started.append,
            on_clip=self.finished.append,
        )
        self.t = 0.0

    def _sink(self, path, size):
        s = FakeSink(path, size)
        self.sinks.append(s)
        return s

    def step(self, detections, seconds=1.0):
        for _ in range(int(seconds * FPS)):
            frame = make_frame(self.t)
            self.ring.push(frame)
            self.rec.update(frame, detections, self.ring.snapshot())
            self.t += 1 / FPS


@pytest.fixture
def h(tmp_path, inline_executor):
    return Harness(tmp_path, inline_executor, pre_roll_s=2, post_roll_s=3, max_clip_s=60)


def test_no_trigger_no_clip(h):
    h.step(QUIET, 10)
    assert not h.sinks and not h.started and not h.finished


def test_clip_includes_pre_roll_and_ends_after_post_roll(h):
    h.step(QUIET, 5)
    h.step(MOTION, 0.1)  # single triggering frame at t=5.0
    assert len(h.started) == 1 and h.rec.recording
    sink = h.sinks[0]
    assert sink.frames[0] == pytest.approx(3.0, abs=0.11)  # 2 s of pre-roll
    h.step(QUIET, 2.9)
    assert h.rec.recording
    h.step(QUIET, 0.2)
    assert not h.rec.recording
    assert len(h.finished) == 1


def test_finished_clip_files_on_disk(h, tmp_path):
    h.step(QUIET, 3)
    h.step(MOTION, 1)
    h.step(QUIET, 4)
    clip = h.finished[0]
    assert clip.error is None
    assert clip.video.exists() and clip.video.suffix == ".mp4"
    assert clip.snapshot.exists() and clip.snapshot.stat().st_size > 0
    meta = json.loads(clip.metadata.read_text())
    assert meta["reasons"] == ["motion"]
    assert meta["part"] == 1
    assert not list(tmp_path.rglob("*.partial"))


def test_retrigger_extends_clip_and_merges_reasons(h):
    h.step(MOTION, 0.1)
    h.step(QUIET, 2)
    h.step([Detection("audio", 20, True)], 0.1)
    h.step(QUIET, 2)
    assert h.rec.recording  # second trigger reset post-roll
    h.step(QUIET, 2)
    assert len(h.finished) == 1
    assert h.finished[0].reasons == ("audio", "motion")


def test_long_event_splits_into_parts(tmp_path, inline_executor):
    h = Harness(tmp_path, inline_executor, pre_roll_s=1, post_roll_s=3, max_clip_s=10)
    h.step(MOTION, 25)
    h.step(QUIET, 4)
    parts = [c.part for c in h.finished]
    assert parts == [1, 2, 3]
    assert len({c.event_id for c in h.finished}) == 1
    assert h.finished[1].video.name.endswith("_p2.mp4")


def test_audio_is_muxed_when_available(tmp_path, inline_executor):
    audio = FakeAudio()
    muxed = []

    def mux(video, wav, out):
        muxed.append((video.name, wav.name))
        out.write_bytes(b"muxed")

    h = Harness(tmp_path, inline_executor, audio=audio, mux=mux, pre_roll_s=1, post_roll_s=1)
    h.step(QUIET, 2)
    h.step(MOTION, 0.1)
    h.step(QUIET, 2)
    clip = h.finished[0]
    assert clip.has_audio
    assert clip.video.read_bytes() == b"muxed"
    assert audio.calls[0] == ("begin", pytest.approx(1.0, abs=0.11))
    assert not list(tmp_path.rglob("*.wav*"))


def test_mux_failure_keeps_video_and_wav(tmp_path, inline_executor):
    def mux(video, wav, out):
        raise RuntimeError("boom")

    h = Harness(tmp_path, inline_executor, audio=FakeAudio(), mux=mux, post_roll_s=1)
    h.step(MOTION, 0.1)
    h.step(QUIET, 2)
    clip = h.finished[0]
    assert not clip.has_audio
    assert clip.video.read_bytes() == b"video"
    assert clip.video.with_suffix(".wav").exists()


def test_encoder_failure_reported_not_raised(tmp_path, inline_executor):
    h = Harness(tmp_path, inline_executor, post_roll_s=1)

    def broken(path, size):
        s = FakeSink(path, size)

        def fail():
            raise RuntimeError("encoder died")

        s.close = fail
        return s

    h.rec._sink_factory = broken
    h.step(MOTION, 0.1)
    h.step(QUIET, 2)
    clip = h.finished[0]
    assert clip.video is None and "encoder died" in clip.error
    assert clip.metadata.exists()


def test_close_finalizes_active_clip(h):
    h.step(MOTION, 1)
    assert h.rec.recording
    h.rec.close()
    assert not h.rec.recording
    assert len(h.finished) == 1


def test_callback_errors_do_not_break_recording(tmp_path, inline_executor):
    h = Harness(tmp_path, inline_executor, post_roll_s=1)

    def bad(_):
        raise ValueError("listener bug")

    h.rec._on_event_start = bad
    h.step(MOTION, 0.1)
    h.step(QUIET, 2)
    assert len(h.finished) == 1

"""Integration tests that run the real ffmpeg binary."""

import os
import signal
import subprocess
import sys
import time
import wave

import numpy as np
import pytest

from apartment_monitor.ffmpeg import FfmpegVideoSink, find_ffmpeg, frames_to_emit, mux_audio


def test_frames_to_emit_keeps_real_time():
    assert frames_to_emit(0.0, 10, 0, 0.0, 100) == 1  # first frame
    assert frames_to_emit(0.0, 10, 1, 0.1, 100) == 1  # on time
    assert frames_to_emit(0.0, 10, 2, 0.12, 100) == 0  # early: drop
    assert frames_to_emit(0.0, 10, 2, 0.5, 100) == 4  # late: fill the gap
    assert frames_to_emit(0.0, 10, 2, 999.0, 100) == 100  # long stall: capped


@pytest.fixture(scope="module")
def ffmpeg():
    try:
        return find_ffmpeg()
    except RuntimeError:
        pytest.skip("ffmpeg unavailable")


def _duration(ffmpeg, path):
    out = subprocess.run([ffmpeg, "-i", str(path)], capture_output=True, text=True).stderr
    line = next(ln for ln in out.splitlines() if "Duration:" in ln)
    h, m, s = line.split("Duration:")[1].split(",")[0].strip().split(":")
    return int(h) * 3600 + int(m) * 60 + float(s), out


def test_sink_encodes_real_time_mp4(ffmpeg, tmp_path):
    out = tmp_path / "clip.mp4.partial"
    sink = FfmpegVideoSink(ffmpeg, out, (320, 240), fps=10, crf=30, preset="ultrafast")
    rng = np.random.default_rng(0)
    for i in range(20):  # 2 s of frames at 10 fps, with a 1 s capture stall in the middle
        t = i * 0.1 + (1.0 if i >= 10 else 0.0)
        sink.write(rng.integers(0, 255, (240, 320, 3), dtype=np.uint8), t)
    sink.close()
    assert out.stat().st_size > 0
    duration, info = _duration(ffmpeg, out)
    assert duration == pytest.approx(3.0, abs=0.25)
    assert "h264" in info


def test_mux_audio(ffmpeg, tmp_path):
    video = tmp_path / "v.mp4"
    sink = FfmpegVideoSink(ffmpeg, video, (160, 120), fps=10, crf=30, preset="ultrafast")
    for i in range(20):
        sink.write(np.zeros((120, 160, 3), dtype=np.uint8), i * 0.1)
    sink.close()
    wav = tmp_path / "a.wav"
    with wave.open(str(wav), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        tone = (np.sin(np.arange(32000) * 2 * np.pi * 440 / 16000) * 8000).astype(np.int16)
        w.writeframes(tone.tobytes())
    out = tmp_path / "out.mp4"
    mux_audio(ffmpeg, video, wav, out)
    _, info = _duration(ffmpeg, out)
    assert "Audio: aac" in info and "Video: h264" in info


def test_sink_reports_ffmpeg_failure(tmp_path):
    out = tmp_path / "missing-dir" / "clip.mp4"
    sink = FfmpegVideoSink(find_ffmpeg(), out, (160, 120), fps=10, crf=30, preset="ultrafast")
    sink.write(np.zeros((120, 160, 3), dtype=np.uint8), 0.0)
    with pytest.raises(RuntimeError, match="ffmpeg failed"):
        sink.close()


_CTRL_C_CHILD = """
import sys, time
from pathlib import Path
import numpy as np
from apartment_monitor.ffmpeg import FfmpegVideoSink

sink = FfmpegVideoSink(sys.argv[1], Path(sys.argv[2]), (160, 120), 10, 30, "ultrafast")
for i in range(10):
    sink.write(np.zeros((120, 160, 3), dtype=np.uint8), i * 0.1)
print("ready", flush=True)
try:
    time.sleep(30)
except KeyboardInterrupt:
    sink.close()  # raises if ffmpeg was interrupted too
    print("saved", flush=True)
"""


@pytest.mark.skipif(not hasattr(os, "killpg"), reason="POSIX process groups")
def test_sink_survives_ctrl_c_to_the_process_group(ffmpeg, tmp_path):
    """Ctrl+C signals the whole foreground group; only the monitor should get it."""
    out = tmp_path / "clip.mp4.partial"
    child = subprocess.Popen(
        [sys.executable, "-c", _CTRL_C_CHILD, ffmpeg, str(out)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,  # its own group, standing in for the terminal's
    )
    assert child.stdout.readline().strip() == "ready"
    time.sleep(0.5)  # let ffmpeg start reading
    os.killpg(child.pid, signal.SIGINT)
    stdout, stderr = child.communicate(timeout=30)
    assert child.returncode == 0, stderr
    assert "saved" in stdout
    duration, _ = _duration(ffmpeg, out)
    assert duration == pytest.approx(1.0, abs=0.25)


def test_mux_runs_ffmpeg_in_its_own_session(monkeypatch, tmp_path):
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(kwargs)
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    monkeypatch.setattr(subprocess, "run", fake_run)
    mux_audio("ffmpeg", tmp_path / "v.mp4", tmp_path / "a.wav", tmp_path / "out.mp4")
    assert calls[0]["start_new_session"] is True

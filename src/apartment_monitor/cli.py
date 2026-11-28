"""Command-line entry point: ``apartment-monitor run`` and ``apartment-monitor check``."""

from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
import time
from pathlib import Path

from .config import ConfigError, load_config

log = logging.getLogger("apartment_monitor")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="apartment-monitor")
    parser.add_argument("-c", "--config", type=Path, help="TOML config file (default: built-in)")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("run", help="monitor until stopped (SIGINT/SIGTERM)")
    sub.add_parser("check", help="verify ffmpeg, camera and microphone, then exit")
    args = parser.parse_args(argv)

    try:
        cfg = load_config(args.config)
    except (ConfigError, OSError) as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    logging.basicConfig(
        level=cfg.log_level.upper(),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    if args.command == "run":
        return _run(cfg)
    return _check(cfg)


def _run(cfg) -> int:
    from .app import Monitor

    stop = threading.Event()

    def handle(signum, _frame):
        log.info("received %s", signal.Signals(signum).name)
        stop.set()

    signal.signal(signal.SIGTERM, handle)
    signal.signal(signal.SIGINT, handle)
    Monitor(cfg).run(stop)
    return 0


def _check(cfg) -> int:
    import cv2

    from .camera import Camera
    from .ffmpeg import find_ffmpeg

    ok = True
    try:
        print(f"ffmpeg:  {find_ffmpeg(cfg.recording.ffmpeg_path)}")
    except RuntimeError as exc:
        print(f"ffmpeg:  FAIL {exc}")
        ok = False

    stop = threading.Event()
    threading.Timer(15, stop.set).start()  # give up on the camera after 15 s
    camera = Camera(cfg.camera, stop)
    frame = None
    deadline = time.monotonic() + 15
    while frame is None and time.monotonic() < deadline and not stop.is_set():
        frame = camera.read()
    camera.release()
    stop.set()
    if frame is None:
        print(f"camera:  FAIL no frame from device {cfg.camera.device!r}")
        ok = False
    else:
        out = cfg.recording.directory / "check.jpg"
        out.parent.mkdir(parents=True, exist_ok=True)
        cv2.imwrite(str(out), frame.image)
        h, w = frame.image.shape[:2]
        print(f"camera:  ok {w}x{h}, test frame saved to {out}")

    if cfg.audio.enabled:
        try:
            import sounddevice as sd

            dev = sd.query_devices(cfg.audio.device, kind="input")
            print(f"audio:   ok input device {dev['name']!r}")
        except Exception as exc:
            print(f"audio:   FAIL {exc}")
            ok = False
    else:
        print("audio:   disabled in config")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

"""Command-line entry point: ``apartment-monitor run|check|telegram``."""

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
    sub.add_parser("telegram", help="find your chat id, or send a test message if chat_id is set")
    args = parser.parse_args(argv)

    try:
        # `telegram` is the setup step that discovers chat_id, so it must run
        # before the config is complete.
        cfg = load_config(args.config, strict=args.command != "telegram")
    except (ConfigError, OSError) as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    configure_logging(cfg.log_level)
    if args.command == "run":
        return _run(cfg)
    if args.command == "telegram":
        return _telegram(cfg)
    return _check(cfg)


def configure_logging(level: str) -> None:
    logging.basicConfig(
        level=level.upper(),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    # httpx logs every request URL at INFO (httpcore adds more at DEBUG), and the
    # Telegram bot token is part of that URL. Our own client logs scrubbed errors.
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)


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

    if cfg.health.heartbeat_url:
        from .health import http_ping

        try:
            http_ping(cfg.health.heartbeat_url)
            print("heartbeat: ok, ping sent")
        except Exception as exc:
            print(f"heartbeat: FAIL {exc}")
            ok = False
    else:
        print("heartbeat: not configured")

    from .health import describe_power, read_power

    power = read_power()
    print(f"power:   {describe_power(power) if power else 'not reported (no laptop battery?)'}")
    return 0 if ok else 1


def _telegram(cfg) -> int:
    import os

    from .telegram import TelegramClient, TelegramError

    token = cfg.telegram.bot_token or os.environ.get("TELEGRAM_BOT_TOKEN", "")
    if not token:
        print("set telegram.bot_token (or TELEGRAM_BOT_TOKEN); create a bot with @BotFather")
        return 2
    client = TelegramClient(token)
    try:
        me = client.get_me()
        print(f"bot:     ok @{me.get('username')}")
        if cfg.telegram.chat_id != "":
            client.send_message(cfg.telegram.chat_id, "✅ apartment-monitor test message")
            print(f"chat:    ok test message sent to {cfg.telegram.chat_id}")
            return 0
        chats = {}
        for update in client.get_updates():
            msg = update.get("message") or update.get("edited_message") or {}
            chat = msg.get("chat")
            if chat:
                name = chat.get("username") or chat.get("title") or chat.get("first_name")
                chats[chat["id"]] = name
        if not chats:
            print(f"chat:    none yet. Send any message to @{me.get('username')}, then rerun.")
            return 1
        for chat_id, name in chats.items():
            print(f"chat:    {chat_id}  ({name})")
        print("put the right one in [telegram] chat_id, then rerun to send a test message")
        return 0
    except TelegramError as exc:
        print(f"telegram: FAIL {exc}")
        return 1
    finally:
        client.close()


if __name__ == "__main__":
    sys.exit(main())

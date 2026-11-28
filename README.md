# apartment-monitor

A homemade, Ring-style monitor for an empty home. It runs on an always-on Linux machine
(e.g. an old laptop) for weeks unattended, watches the webcam and microphone for changes, and records clips locally.

## Status

Stages 1 and 2 of 4 are in place: capture, detection (motion, light, audio), local
recording with pre-roll, and Telegram alerts (a photo when an event starts, the clip when
it ends) delivered through a durable outbox, so alerts raised while offline arrive once
the network is back. Remote commands, health checks, a network watchdog, and systemd setup
come next.

### Telegram setup

1. Create a bot with @BotFather and put its token in `[telegram] bot_token` (or the
   `TELEGRAM_BOT_TOKEN` environment variable).
2. Send the bot any message, then run `uv run apartment-monitor -c config.toml telegram`
   to print your chat id. Put it in `[telegram] chat_id` and set `enabled = true`.
3. Run the same command again to send a test message.

## Quick start

```bash
uv sync
cp config.example.toml config.toml
uv run apartment-monitor -c config.toml check   # verify ffmpeg, camera, microphone
uv run apartment-monitor -c config.toml run     # monitor until Ctrl-C
```

Clips land in `recordings/<date>/<time>.mp4` with a `.jpg` snapshot and `.json` metadata.

## Development

```bash
uv run pytest
uv run ruff check .
uv run ruff format .
```

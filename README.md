# apartment-monitor

A homemade, Ring-style monitor for an empty home. It runs on an always-on Linux machine
(e.g. an old laptop) for weeks unattended, watches the webcam and microphone for changes, and records clips locally.

## Status

Stages 1 to 3 of 4 are in place: capture, detection (motion, light, audio), local
recording with pre-roll, Telegram alerts (a photo when an event starts, the clip when it
ends) delivered through a durable outbox so alerts raised while offline arrive once the
network is back, and remote commands. Health checks, a network watchdog, and systemd setup
come next.

### Telegram setup

1. Create a bot with @BotFather and put its token in `[telegram] bot_token` (or the
   `TELEGRAM_BOT_TOKEN` environment variable).
2. Send the bot any message, then run `uv run apartment-monitor -c config.toml telegram`
   to print your chat id. Put it in `[telegram] chat_id` and set `enabled = true`.
3. Run the same command again to send a test message.

Commands (only accepted from your `chat_id`):

| Command | What it does |
| --- | --- |
| `/snapshot` | Photo from the camera now (also saved to disk) |
| `/clip` | Send the most recent recording |
| `/status` | Camera, microphone, disk space, clips today, queued messages |
| `/mute 2h` | Pause alerts (default 1h; `30m`, `1d`, ...). Recording continues |
| `/unmute` | Resume alerts and report how many events were not sent |

Commands that reach the monitor more than 10 minutes after they were sent are ignored.
A mute does not survive a restart.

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

# apartment-monitor

A homemade, Ring-style monitor for an empty home. It runs on an always-on Linux machine
(e.g. an old laptop running Pop!_OS) for weeks unattended, watches the webcam and microphone for changes, and records clips locally.

## Status

All four stages are in place:

1. Capture, detection (motion, light, audio) and local recording with pre-roll.
2. Telegram alerts (a photo when an event starts, the clip when it ends), delivered
   through a durable outbox so alerts raised while offline arrive once the network is back.
3. Remote commands over Telegram.
4. Running unattended: a systemd service with a watchdog, a heartbeat for an external
   push monitor, camera/microphone/power alerts, and a network watchdog.

Camera and microphone thresholds still need tuning on the machine that will run it.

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
| `/status` | Camera, microphone, power, disk space, clips today, queued messages |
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

## Running unattended

On the target machine (Pop!_OS; other Ubuntu/Debian-based distros should work), after
creating `config.toml`:

```bash
deploy/install.sh
```

It installs a systemd user service with a watchdog, stops the machine from sleeping
(including on lid close), bounds the journal, and installs a network watchdog that
restarts the network and, after a long outage, reboots. See [docs/DEPLOY.md](docs/DEPLOY.md)
for what it changes and the manual steps (BIOS, disk encryption, auto-login, updates) it
cannot do for you.

What tells you something is wrong:

| Failure | How you hear about it |
| --- | --- |
| Camera or microphone stops | Telegram alert, and another when it is back |
| Mains power lost | Telegram alert; another at 20% battery and when power returns |
| Network down | Alerts queue on disk and arrive late, marked "Delayed", after a "connection restored" message |
| Process hangs or crashes | systemd restarts it (watchdog), plus a "Monitor started" message |
| Machine off, frozen, or offline for good | The heartbeat stops and your push monitor alerts you |

## Development

```bash
uv run pytest
uv run ruff check .
uv run ruff format .
```

# apartment-monitor

A homemade, Ring-style monitor for an empty apartment. It runs on a laptop for weeks
unattended, watches the webcam and microphone for changes, and records clips locally.

## Status

Stage 1 of 4 is in place: capture, detection (motion, light, audio), and local recording
with pre-roll. Telegram alerts, remote commands, and the health checks, network watchdog,
and systemd setup come next.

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

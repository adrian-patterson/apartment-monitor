# AGENTS.md

Unattended camera + microphone monitor for an empty home. It runs for weeks on an
always-on Linux machine (typically a laptop with its built-in webcam), with nobody there
to fix it.

## Commands

- `uv sync`: install dependencies (uv only; do not use pip)
- `uv run pytest`: tests
- `uv run ruff check .` and `uv run ruff format .`: lint and format
- `uv run apartment-monitor -c config.toml check`: verify ffmpeg, camera, microphone
- `uv run apartment-monitor -c config.toml run`: monitor until SIGINT/SIGTERM

## Invariants

- The capture loop never blocks on disk, ffmpeg, or the network. Encoding runs in the
  sink's thread; finalizing runs on the recorder's executor.
- Local disk is the source of truth. Every clip and snapshot is written to disk before
  anything is sent anywhere. Network delivery (Telegram) is a copy, never the only copy.
- Files being written end in `.partial` and are renamed atomically when complete.
  Never read, upload, or delete a `.partial` file.
- Failures recover rather than exit: camera and microphone reopen with backoff, and
  an encoder failure is recorded in the clip's metadata instead of being raised.
- Memory and disk stay bounded over weeks of uptime: pre-roll is a fixed-length buffer and
  retention deletes the oldest recordings.
- Detectors are pure (no I/O, no clocks) so they can be tested with synthetic frames.

## Development machine vs target

Development may happen on macOS; the target is Linux (V4L2 camera, PipeWire/ALSA audio,
systemd). Camera and microphone tuning only means something on the target machine.
On macOS, ffmpeg comes from the `imageio-ffmpeg` package when it is not on PATH.

`config.toml` is git-ignored because it will hold secrets; `config.example.toml` documents
every option.

"""Configuration: typed dataclasses loaded from a TOML file.

Every field has a default, so an empty file is a valid config. Unknown keys are
rejected so a typo in the config fails loudly at startup instead of silently
falling back to a default for weeks.
"""

from __future__ import annotations

import dataclasses
import os
import tomllib
import types
import typing
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class CameraConfig:
    # Integer index (0 = first camera) or a device path such as "/dev/video0".
    device: int | str = 0
    width: int = 1280
    height: int = 720
    # Frames per second handed to detection and recording. The camera may run
    # faster; extra frames are dropped.
    fps: float = 10.0
    # Consecutive failed reads before the camera is closed and reopened.
    max_read_failures: int = 30
    reconnect_delay_s: float = 5.0


@dataclass(frozen=True)
class MotionConfig:
    enabled: bool = True
    # Frames are downscaled to this width before analysis (cheaper, less noisy).
    process_width: int = 320
    # Fraction of the frame that must change to count as motion (0.01 = 1%).
    min_area_fraction: float = 0.01
    # Frames used to learn the background before motion can trigger.
    warmup_frames: int = 50
    history: int = 500
    var_threshold: float = 25.0


@dataclass(frozen=True)
class LightConfig:
    enabled: bool = True
    # Jump in mean brightness (0-255 scale) away from the baseline that counts
    # as a light change, e.g. a lamp switched on.
    delta: float = 35.0
    # How quickly the baseline follows brightness. Small values ignore slow
    # changes like sunrise but catch sudden ones.
    baseline_alpha: float = 0.01
    warmup_frames: int = 30


@dataclass(frozen=True)
class AudioConfig:
    enabled: bool = True
    # None = system default input. Otherwise a sounddevice index or name.
    device: int | str | None = None
    samplerate: int = 16000
    block_s: float = 0.1
    # Loudness above the rolling baseline (median) that counts as a sound event.
    margin_db: float = 15.0
    # Sounds quieter than this never trigger, whatever the baseline.
    floor_dbfs: float = -50.0
    baseline_window_s: float = 60.0
    # Blocks needed before the baseline is trusted (warmup).
    min_baseline_samples: int = 50


@dataclass(frozen=True)
class RecordingConfig:
    # Relative paths resolve against the config file's directory.
    directory: Path = Path("recordings")
    pre_roll_s: float = 10.0
    # A clip ends after this long without any trigger.
    post_roll_s: float = 30.0
    # Long events are split into parts of at most this length. Keeps each clip
    # well under Telegram's 50 MB bot upload limit.
    max_clip_s: float = 120.0
    crf: int = 26
    preset: str = "veryfast"
    # None = look for ffmpeg on PATH, then fall back to the bundled binary.
    ffmpeg_path: str | None = None


@dataclass(frozen=True)
class RetentionConfig:
    max_age_days: float = 45.0
    # Delete oldest recordings while the disk is fuller than this fraction.
    max_disk_used_fraction: float = 0.85
    check_interval_s: float = 600.0


@dataclass(frozen=True)
class TelegramConfig:
    enabled: bool = False
    # From @BotFather. If empty, the TELEGRAM_BOT_TOKEN environment variable is used.
    bot_token: str = ""
    # Your chat with the bot. `apartment-monitor telegram` prints it once you
    # have sent the bot any message.
    chat_id: int | str = ""
    send_photos: bool = True
    send_videos: bool = True
    # Accept /snapshot, /clip, /status, /mute and /unmute from chat_id.
    commands: bool = True
    # Events beyond this many per rolling hour are still recorded locally but
    # not sent, so a misfiring detector cannot flood your phone.
    max_alerts_per_hour: int = 20


@dataclass(frozen=True)
class OutboxConfig:
    # SQLite queue of messages waiting to be delivered. Relative paths resolve
    # against the config file's directory.
    path: Path = Path("state/outbox.db")
    keep_sent_days: float = 14.0
    # Delivery retries back off exponentially between these bounds while the
    # network (or Telegram) is unreachable.
    retry_min_s: float = 5.0
    retry_max_s: float = 60.0
    # Messages delivered later than this after the event are marked as delayed.
    delayed_after_s: float = 120.0


@dataclass(frozen=True)
class HealthConfig:
    # Push-monitor URL pinged while the camera is delivering frames (e.g. a
    # healthchecks.io check URL). The service alerts you when pings stop: the
    # machine is off, crashed, offline, or the camera is dead. Empty = off.
    heartbeat_url: str = ""
    heartbeat_interval_s: float = 300.0
    check_interval_s: float = 30.0
    # Camera or microphone silent this long counts as down (alerted over Telegram).
    stale_after_s: float = 120.0
    # Alert when mains power is lost and restored (laptops; read from sysfs).
    alert_on_power: bool = True


@dataclass(frozen=True)
class Config:
    camera: CameraConfig = field(default_factory=CameraConfig)
    motion: MotionConfig = field(default_factory=MotionConfig)
    light: LightConfig = field(default_factory=LightConfig)
    audio: AudioConfig = field(default_factory=AudioConfig)
    recording: RecordingConfig = field(default_factory=RecordingConfig)
    retention: RetentionConfig = field(default_factory=RetentionConfig)
    telegram: TelegramConfig = field(default_factory=TelegramConfig)
    outbox: OutboxConfig = field(default_factory=OutboxConfig)
    health: HealthConfig = field(default_factory=HealthConfig)
    log_level: str = "INFO"
    # Log detector scores and capture rate this often (seconds). Useful for tuning.
    stats_interval_s: float = 60.0
    # After starting, detectors learn their baselines but trigger nothing for this
    # long (seconds), while the camera's auto-exposure and the room settle.
    startup_grace_s: float = 60.0


class ConfigError(ValueError):
    pass


def load_config(path: Path | None, strict: bool = True) -> Config:
    """Load a config file. ``None`` returns the defaults (relative to the cwd).

    ``strict=False`` skips the cross-field checks in ``validate`` (used by setup
    commands that run before the config is complete).
    """
    if path is None:
        return Config()
    path = Path(path)
    with path.open("rb") as fh:
        data = tomllib.load(fh)
    config = _build(Config, data, "")
    base = path.parent
    rec, box = config.recording, config.outbox
    if not rec.directory.is_absolute():
        rec = dataclasses.replace(rec, directory=(base / rec.directory).resolve())
    if not box.path.is_absolute():
        box = dataclasses.replace(box, path=(base / box.path).resolve())
    config = dataclasses.replace(config, recording=rec, outbox=box)
    return validate(config) if strict else config


def validate(config: Config) -> Config:
    """Check settings that only make sense together. Returns the config (with
    the bot token filled in from the environment when not set in the file)."""
    tg = config.telegram
    if tg.enabled:
        token = tg.bot_token or os.environ.get("TELEGRAM_BOT_TOKEN", "")
        if not token:
            raise ConfigError("telegram.enabled needs telegram.bot_token or TELEGRAM_BOT_TOKEN")
        if tg.chat_id == "":
            raise ConfigError(
                "telegram.enabled needs telegram.chat_id (run `apartment-monitor telegram`)"
            )
        config = dataclasses.replace(config, telegram=dataclasses.replace(tg, bot_token=token))
    url = config.health.heartbeat_url
    if url and not url.startswith(("http://", "https://")):
        raise ConfigError(f"health.heartbeat_url must be an http(s) URL, got {url!r}")
    return config


def _build(cls: type, data: dict, prefix: str):
    if not isinstance(data, dict):
        raise ConfigError(f"[{prefix.rstrip('.')}] must be a table")
    hints = typing.get_type_hints(cls)
    known = {f.name for f in dataclasses.fields(cls)}
    unknown = set(data) - known
    if unknown:
        keys = ", ".join(prefix + k for k in sorted(unknown))
        raise ConfigError(f"unknown config key(s): {keys}")
    kwargs = {}
    for name, value in data.items():
        hint = hints[name]
        if dataclasses.is_dataclass(hint):
            kwargs[name] = _build(hint, value, f"{prefix}{name}.")
        else:
            kwargs[name] = _coerce(hint, value, prefix + name)
    return cls(**kwargs)


def _coerce(hint, value, key: str):
    allowed = typing.get_args(hint) if isinstance(hint, types.UnionType) else (hint,)
    if value is None and type(None) in allowed:
        return None
    if Path in allowed and isinstance(value, str):
        return Path(value).expanduser()
    if float in allowed and isinstance(value, int) and not isinstance(value, bool):
        return float(value)
    for t in allowed:
        if t is type(None) or not isinstance(value, t):
            continue
        if isinstance(value, bool) and t is not bool:
            continue
        return value
    names = " | ".join(getattr(t, "__name__", str(t)) for t in allowed)
    raise ConfigError(f"{key}: expected {names}, got {type(value).__name__} ({value!r})")

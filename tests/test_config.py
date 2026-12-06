from pathlib import Path

import pytest

from apartment_monitor.config import Config, ConfigError, load_config


def test_defaults_when_no_file():
    assert load_config(None) == Config()


def test_empty_file_is_valid(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text("")
    cfg = load_config(p)
    assert cfg.camera == Config().camera
    assert cfg.recording.directory == (tmp_path / "recordings").resolve()


def test_values_and_type_coercion(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text(
        '[camera]\ndevice = "/dev/video2"\nfps = 15\n'
        "[audio]\ndevice = 3\n"
        '[recording]\ndirectory = "/var/lib/am"\n'
    )
    cfg = load_config(p)
    assert cfg.camera.device == "/dev/video2"
    assert cfg.camera.fps == 15.0 and isinstance(cfg.camera.fps, float)
    assert cfg.audio.device == 3
    assert cfg.recording.directory == Path("/var/lib/am")


def test_unknown_key_rejected(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text("[motion]\nmin_area = 0.5\n")
    with pytest.raises(ConfigError, match="motion.min_area"):
        load_config(p)


def test_wrong_type_rejected(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text('[camera]\nfps = "fast"\n')
    with pytest.raises(ConfigError, match="camera.fps"):
        load_config(p)


def test_bool_is_not_a_number(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text("[camera]\nwidth = true\n")
    with pytest.raises(ConfigError):
        load_config(p)


def test_telegram_enabled_needs_token_and_chat(tmp_path, monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    path = tmp_path / "c.toml"
    path.write_text("[telegram]\nenabled = true\nchat_id = 5\n")
    with pytest.raises(ConfigError, match="bot_token"):
        load_config(path)
    assert load_config(path, strict=False).telegram.chat_id == 5
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "1:abc")
    assert load_config(path).telegram.bot_token == "1:abc"
    path.write_text('[telegram]\nenabled = true\nbot_token = "1:x"\n')
    with pytest.raises(ConfigError, match="chat_id"):
        load_config(path)


def test_outbox_path_relative_to_config(tmp_path):
    path = tmp_path / "c.toml"
    path.write_text("")
    assert load_config(path).outbox.path == (tmp_path / "state" / "outbox.db").resolve()


def test_heartbeat_url_must_be_http(tmp_path):
    path = tmp_path / "c.toml"
    path.write_text('[health]\nheartbeat_url = "hc-ping.com/abc"\n')
    with pytest.raises(ConfigError, match="heartbeat_url"):
        load_config(path)
    path.write_text('[health]\nheartbeat_url = "https://hc-ping.com/abc"\n')
    assert load_config(path).health.heartbeat_url == "https://hc-ping.com/abc"


def test_example_config_matches_defaults():
    """config.example.toml documents every option with its default value."""
    example = Path(__file__).parent.parent / "config.example.toml"
    assert load_config(example, strict=False).health == Config().health


def test_startup_grace_default_and_override(tmp_path):
    assert Config().startup_grace_s == 60.0
    path = tmp_path / "c.toml"
    path.write_text("startup_grace_s = 0\n")
    assert load_config(path).startup_grace_s == 0.0

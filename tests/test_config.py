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

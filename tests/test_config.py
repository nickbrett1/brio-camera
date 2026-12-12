"""Config parsing: defaults, the ustreamer command line, and the two traps."""

from __future__ import annotations

from pathlib import Path

import pytest

from brio_camera.config import Config, split_resolution


def test_defaults_match_the_contract(monkeypatch):
    for name in ("CAMERA_DEVICE", "STREAM_PORT", "HEALTH_PORT", "STREAM_RESOLUTION", "STREAM_FPS", "BRIO_FOCUS"):
        monkeypatch.delenv(name, raising=False)
    cfg = Config.from_env()
    assert cfg.device == "/dev/video0"
    assert cfg.stream_port == 8080
    assert cfg.health_port == 8081
    assert cfg.resolution == "1920x1080"
    assert cfg.fps == 15
    assert cfg.focus is None


def test_env_overrides(monkeypatch):
    monkeypatch.setenv("CAMERA_DEVICE", "/dev/video1")
    monkeypatch.setenv("STREAM_PORT", "9090")
    monkeypatch.setenv("STREAM_RESOLUTION", "1280x720")
    monkeypatch.setenv("BRIO_FOCUS", "35")
    cfg = Config.from_env()
    assert (cfg.device, cfg.stream_port, cfg.resolution, cfg.focus) == ("/dev/video1", 9090, "1280x720", 35)


def test_zero_focus_is_a_value_not_unset(monkeypatch):
    """`BRIO_FOCUS=0` is the closest focus on this lens, so falsiness is wrong."""
    monkeypatch.setenv("BRIO_FOCUS", "0")
    assert Config.from_env().focus == 0


def test_garbage_env_falls_back(monkeypatch):
    monkeypatch.setenv("STREAM_PORT", "http")
    monkeypatch.setenv("BRIO_FOCUS", "tight")
    cfg = Config.from_env()
    assert cfg.stream_port == 8080
    assert cfg.focus is None


def test_bad_resolution_is_loud():
    with pytest.raises(ValueError):
        split_resolution("1080p")


def test_ustreamer_argv_names_the_device_and_keeps_every_frame():
    argv = Config(device="/dev/video2", stream_port=8080, resolution="1920x1080", fps=15, data_dir=Path("/data")).ustreamer_argv()
    assert argv[:3] == ["ustreamer", "--device", "/dev/video2"]
    # video2 is the 340x340 IR node, which is exactly why --device is explicit.
    assert "--drop-same-frames" in argv
    assert argv[argv.index("--drop-same-frames") + 1] == "0"
    # `--static` with an empty directory is what made `/` a 404 page; the
    # embedded index is the honest default.
    assert "--static" not in argv
    assert "--format" in argv and argv[argv.index("--format") + 1] == "MJPEG"


def test_derived_directories():
    cfg = Config(data_dir=Path("/data"))
    assert cfg.viewtest_dir == Path("/data/viewtest")
    assert cfg.shots_dir == Path("/data/shots")

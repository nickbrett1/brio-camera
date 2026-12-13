"""Environment-driven configuration for the brio-camera container.

Every value has a default that matches the contract in the design note
(`projects/highway-traffic/camera-viewer-app.md` §5), so the container starts
correctly with no environment at all. The compose file sets the same names to
make them visible rather than to change them.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_RESOLUTION = "1920x1080"
VIEWTEST_RESOLUTION = "3840x2160"


def _text(name: str, default: str) -> str:
    raw = os.environ.get(name, "").strip()
    return raw or default


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    try:
        return int(raw)
    except ValueError:
        return default


def _optional_int(name: str) -> int | None:
    """Return an int only when the variable is set to a number.

    `0` is a legitimate focus/exposure value, so emptiness and "not a number"
    are the only cases that read as "unset" - never falsiness.
    """
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def split_resolution(resolution: str) -> tuple[int, int]:
    """Parse `1920x1080` into `(1920, 1080)`, raising ValueError otherwise."""
    width, _, height = resolution.lower().partition("x")
    return int(width), int(height)


@dataclass(frozen=True)
class Config:
    """Everything the supervisor, the health JSON and the tune step need."""

    device: str = "/dev/video0"
    stream_port: int = 8080
    health_port: int = 8081
    health_host: str = "0.0.0.0"
    resolution: str = DEFAULT_RESOLUTION
    fps: int = 15
    quality: int = 80
    data_dir: Path = Path("/data")
    # The one thing that must survive a reboot: a few bytes naming the
    # resolution. `/data` is a tmpfs, so this is a separate host mount.
    state_dir: Path = Path("/state")
    # The focus/exposure lock is a measured pair, not a guess: both stay unset
    # until the view test records them, and an unset value means "leave the
    # camera alone" rather than "write a default that happens to look right".
    focus: int | None = None
    exposure: str = "aperture"
    restart_delay_s: float = 3.0
    device_wait_s: int = 30
    health_timeout_s: float = 10.0

    @classmethod
    def from_env(cls) -> Config:
        return cls(
            device=_text("CAMERA_DEVICE", "/dev/video0"),
            stream_port=_int("STREAM_PORT", 8080),
            health_port=_int("HEALTH_PORT", 8081),
            health_host=_text("HEALTH_HOST", "0.0.0.0"),
            resolution=_text("STREAM_RESOLUTION", DEFAULT_RESOLUTION),
            fps=_int("STREAM_FPS", 15),
            quality=_int("STREAM_QUALITY", 80),
            data_dir=Path(_text("DATA_DIR", "/data")),
            state_dir=Path(_text("STATE_DIR", "/state")),
            focus=_optional_int("BRIO_FOCUS"),
            exposure=_text("BRIO_EXPOSURE", "aperture"),
            restart_delay_s=float(_int("RESTART_DELAY_S", 3)),
            device_wait_s=_int("DEVICE_WAIT_S", 30),
        )

    @property
    def viewtest_dir(self) -> Path:
        return self.data_dir / "viewtest"

    @property
    def resolution_file(self) -> Path:
        return self.state_dir / "resolution.json"

    def ustreamer_argv(self, resolution: str | None = None) -> list[str]:
        """The ustreamer command line, with every load-bearing flag named.

        `--device` is explicit because `video0` and `video2` are both capture
        nodes and `video2` is the 340x340 IR stream: an auto-picked device can
        land on the grey square. `--drop-same-frames 0` keeps identical frames
        because on a still road deduplication looks exactly like a hang.

        No `--static`: it makes ustreamer serve the root page *only* from that
        directory, and an empty directory means `/` answers "404 Not Found" -
        which is what a homepage tile pointing at :8080/ then shows. Without the
        flag, ustreamer serves its own embedded page, which is the "raw view when
        the app is suspect" the design note asks for. The offline-fallback page
        that `--static` was reserved for was never written; it belongs with the
        viewer, which is the thing that can say *why* the camera is offline.
        """
        return [
            "ustreamer",
            "--device",
            self.device,
            "--host",
            "0.0.0.0",
            "--port",
            str(self.stream_port),
            "--format",
            "MJPEG",
            "--resolution",
            resolution or self.resolution,
            "--desired-fps",
            str(self.fps),
            "--quality",
            str(self.quality),
            "--drop-same-frames",
            "0",
        ]

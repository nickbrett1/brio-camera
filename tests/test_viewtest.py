"""The 4K capture: argv, the file it leaves, and the restore in `finally`.

`v4l2-ctl` is a fake here - a callable that records what it was asked to do and
writes bytes when it sees `--stream-to`. That is what lets CI prove the sequence
without a camera, a device node, or a USB bus.
"""

from __future__ import annotations

import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from brio_camera.config import Config
from brio_camera.viewtest import ViewTestError, capture_once, latest


class FakeV4L2:
    def __init__(self, *, fail_on: str | None = None, write_file: bool = True) -> None:
        self.calls: list[list[str]] = []
        self.fail_on = fail_on
        self.write_file = write_file

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        joined = " ".join(argv)
        if self.fail_on and self.fail_on in joined:
            return subprocess.CompletedProcess(argv, 1, "", "VIDIOC_STREAMON: Device or resource busy")
        for arg in argv:
            if arg.startswith("--stream-to=") and self.write_file:
                Path(arg.split("=", 1)[1]).write_bytes(b"\xff\xd8\xff\xe0fake-jpeg")
        return subprocess.CompletedProcess(argv, 0, "", "")

    @property
    def formats(self) -> list[str]:
        return [arg for call in self.calls for arg in call if arg.startswith("--set-fmt-video")]


def test_capture_sets_4k_streams_one_frame_and_restores_1080p(tmp_path):
    run = FakeV4L2()
    cfg = Config(data_dir=tmp_path, resolution="1920x1080", fps=15)

    result = capture_once(cfg, run=run)

    assert result["width"] == 3840
    assert result["height"] == 2160
    assert result["bytes"] > 0
    assert Path(result["path"]).exists()
    assert run.formats[0] == "--set-fmt-video=width=3840,height=2160,pixelformat=MJPG"
    assert run.formats[-1] == "--set-fmt-video=width=1920,height=1080,pixelformat=MJPG"
    assert any("--stream-count=1" in call for call in run.calls)


def test_a_busy_device_is_reported_with_v4l2s_own_words(tmp_path):
    run = FakeV4L2(fail_on="--stream-mmap")
    cfg = Config(data_dir=tmp_path)
    with pytest.raises(ViewTestError) as exc:
        capture_once(cfg, run=run)
    assert "busy" in str(exc.value).lower()


def test_the_format_is_restored_even_when_the_capture_fails(tmp_path):
    run = FakeV4L2(fail_on="--stream-mmap")
    cfg = Config(data_dir=tmp_path, resolution="1920x1080")
    with pytest.raises(ViewTestError):
        capture_once(cfg, run=run)
    assert run.formats[-1] == "--set-fmt-video=width=1920,height=1080,pixelformat=MJPG"


def test_success_without_bytes_is_a_failure(tmp_path):
    run = FakeV4L2(write_file=False)
    with pytest.raises(ViewTestError):
        capture_once(Config(data_dir=tmp_path), run=run)


def test_filename_is_utc_and_sorts(tmp_path):
    cfg = Config(data_dir=tmp_path)
    first = capture_once(cfg, run=FakeV4L2(), now=lambda: datetime(2026, 12, 12, 13, 0, tzinfo=UTC))
    second = capture_once(cfg, run=FakeV4L2(), now=lambda: datetime(2026, 12, 12, 14, 0, tzinfo=UTC))
    assert first["name"] == "viewtest-20261212T130000Z.jpg"
    assert latest(cfg) == Path(second["path"])


def test_latest_is_none_before_the_first_capture(tmp_path):
    assert latest(Config(data_dir=tmp_path)) is None


def test_only_the_newest_captures_survive(tmp_path):
    # /data is a 64 MB tmpfs and the frame is copied to the viewer right after,
    # so five captures must not leave five files behind.
    cfg = Config(data_dir=tmp_path)
    stamps = [datetime(2026, 12, 12, 13, minute, tzinfo=UTC) for minute in range(5)]
    for stamp in stamps:
        capture_once(cfg, run=FakeV4L2(), now=lambda stamp=stamp: stamp)

    files = sorted(cfg.viewtest_dir.glob("viewtest-*.jpg"))
    assert [path.name for path in files] == [
        "viewtest-20261212T130200Z.jpg",
        "viewtest-20261212T130300Z.jpg",
        "viewtest-20261212T130400Z.jpg",
    ]
    assert latest(cfg) == files[-1]


def test_pruning_failure_does_not_fail_the_capture(tmp_path, monkeypatch):
    # A frame that is already written and about to be fetched is worth more than
    # a tidy directory: an unlink that raises must not turn into a 500.
    cfg = Config(data_dir=tmp_path)
    for minute in range(4):
        stamp = datetime(2026, 12, 12, 13, minute, tzinfo=UTC)
        capture_once(cfg, run=FakeV4L2(), now=lambda stamp=stamp: stamp)

    def refuse(self, *args, **kwargs):
        raise PermissionError("read-only")

    monkeypatch.setattr(Path, "unlink", refuse)
    result = capture_once(cfg, run=FakeV4L2(), now=lambda: datetime(2026, 12, 12, 14, 0, tzinfo=UTC))
    assert result["name"] == "viewtest-20261212T140000Z.jpg"

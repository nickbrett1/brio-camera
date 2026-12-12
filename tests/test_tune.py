"""The focus/exposure lock: order, the step-5 snap, and never being fatal."""

from __future__ import annotations

import subprocess

from brio_camera.config import Config
from brio_camera.tune import apply, read_control, wait_for_device


class FakeV4L2:
    def __init__(self, *, focus: int | None = 22, fail: bool = False) -> None:
        self.calls: list[list[str]] = []
        self.focus = focus
        self.fail = fail

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        if self.fail:
            return subprocess.CompletedProcess(argv, 1, "", "unknown control")
        joined = " ".join(argv)
        if "--get-ctrl=focus_absolute" in joined:
            if self.focus is None:
                return subprocess.CompletedProcess(argv, 1, "", "control not found")
            return subprocess.CompletedProcess(argv, 0, f"focus_absolute: {self.focus}\n", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    def sets(self) -> list[str]:
        return [arg.split("=", 1)[1] for call in self.calls for arg in call if arg.startswith("--set-ctrl=")]


def test_wait_for_device_returns_immediately_when_present():
    assert wait_for_device("/dev/video0", 30, exists=lambda _: True, sleep=lambda _: None) is True


def test_wait_for_device_is_bounded():
    ticks = iter([0.0, 0.5, 1.5, 2.5, 40.0])
    sleeps: list[float] = []
    result = wait_for_device(
        "/dev/video0",
        5,
        exists=lambda _: False,
        sleep=sleeps.append,
        clock=lambda: next(ticks),
    )
    assert result is False
    assert len(sleeps) <= 4, "must stop once the deadline passes, not loop forever"


def test_a_pinned_focus_is_written_after_autofocus_is_disabled():
    run = FakeV4L2()
    cfg = Config(focus=25)
    report = apply(cfg, run=run, exists=lambda _: True, sleep=lambda _: None)
    assert report == {"applied": True, "reason": "ok", "focus": 25}
    sets = run.sets()
    # `focus_absolute` is inactive while AF runs, so the write must come second.
    assert sets.index("focus_automatic_continuous=0") < sets.index("focus_absolute=25")
    assert "exposure_dynamic_framerate=0" in sets, "15 fps is otherwise only a hope"


def test_unpinned_focus_settles_reads_and_snaps_to_the_step():
    run = FakeV4L2(focus=22)
    report = apply(Config(), run=run, exists=lambda _: True, sleep=lambda _: None)
    assert report["focus"] == 20, "focus_absolute moves in steps of 5; 22 is not writable"
    sets = run.sets()
    assert "focus_automatic_continuous=1" in sets
    # Read while AF runs, write only after it is off - the order that works.
    assert sets.index("focus_automatic_continuous=1") < sets.index("focus_automatic_continuous=0")
    assert sets.index("focus_automatic_continuous=0") < sets.index("focus_absolute=20")


def test_missing_device_is_reported_not_raised():
    report = apply(Config(device_wait_s=0), run=FakeV4L2(), exists=lambda _: False, sleep=lambda _: None)
    assert report["applied"] is False
    assert report["reason"] == "device-missing"


def test_a_control_the_firmware_lacks_is_a_warning_not_a_crash():
    report = apply(Config(focus=25), run=FakeV4L2(fail=True), exists=lambda _: True, sleep=lambda _: None)
    assert report["applied"] is True


def test_numeric_exposure_switches_to_manual():
    run = FakeV4L2()
    apply(Config(exposure="312"), run=run, exists=lambda _: True, sleep=lambda _: None)
    sets = run.sets()
    assert "auto_exposure=1" in sets
    assert "exposure_time_absolute=312" in sets


def test_default_exposure_leaves_the_camera_alone():
    """A value chosen at noon is wrong at 5pm; Aperture Priority stays."""
    run = FakeV4L2()
    apply(Config(), run=run, exists=lambda _: True, sleep=lambda _: None)
    assert not any(s.startswith("auto_exposure") for s in run.sets())


def test_read_control_parses_the_value():
    assert read_control(FakeV4L2(focus=35), "/dev/video0", "focus_absolute") == 35
    assert read_control(FakeV4L2(focus=None), "/dev/video0", "focus_absolute") is None

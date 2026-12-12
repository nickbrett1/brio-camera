"""Focus and exposure lock, applied at container start.

These settings do not survive a replug or a power cycle, and `tiny` is a small
box on a window sill that will lose power eventually - so they are applied by
the process that also owns the device, on every start, rather than by hand once.

Order matters and is the whole reason this is code rather than a list of
commands: `focus_absolute` is **inactive while autofocus is on**, so the value
must be read while AF is running and written only after AF is off. Getting that
backwards is silent - the write succeeds and does nothing.

Two modes:

* `BRIO_FOCUS=<n>` set - write that value. This is the recorded state: a number
  measured once, paired with this mount at this aim.
* `BRIO_FOCUS` unset - let AF settle, read where it landed, lock it, and *log*
  the value as `BRIO_FOCUS=<n>` so the next deploy can pin it.

Nothing here is fatal. A camera that is absent is reported through the health
JSON (`camera_present: false`) and picked up when it appears; a control the
firmware does not expose is a warning, because a missing `power_line_frequency`
must not stop the stream.
"""

from __future__ import annotations

import logging
import os
import subprocess
import time
from collections.abc import Callable

from .config import Config

LOG = logging.getLogger(__name__)

CONTROL_TIMEOUT_S = 10
SETTLE_S = 3.0


def wait_for_device(
    device: str,
    timeout_s: int,
    *,
    exists: Callable[[str], bool] = os.path.exists,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> bool:
    """Wait up to `timeout_s` for the device node, checking once immediately.

    Bounded, not forever: a container that waits indefinitely for a camera that
    will never be plugged in is indistinguishable from one that has hung.
    """
    deadline = clock() + max(timeout_s, 0)
    while True:
        if exists(device):
            return True
        if clock() >= deadline:
            return False
        sleep(1.0)


def _set(run: Callable[..., subprocess.CompletedProcess], device: str, name: str, value: object) -> bool:
    argv = ["v4l2-ctl", "-d", device, f"--set-ctrl={name}={value}"]
    try:
        result = run(argv, capture_output=True, text=True, timeout=CONTROL_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as exc:
        LOG.warning("could not set %s=%s: %s", name, value, exc)
        return False
    if result.returncode != 0:
        LOG.warning("could not set %s=%s: %s", name, value, (result.stderr or "").strip() or result.returncode)
        return False
    return True


def read_control(run: Callable[..., subprocess.CompletedProcess], device: str, name: str) -> int | None:
    """Read an integer control, e.g. `focus_absolute: 20`."""
    argv = ["v4l2-ctl", "-d", device, f"--get-ctrl={name}"]
    try:
        result = run(argv, capture_output=True, text=True, timeout=CONTROL_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as exc:
        LOG.warning("could not read %s: %s", name, exc)
        return None
    if result.returncode != 0:
        return None
    _, _, raw = (result.stdout or "").partition(":")
    digits = "".join(ch for ch in raw.strip() if ch.isdigit() or ch == "-")
    try:
        return int(digits)
    except ValueError:
        return None


def _snap_to_step(value: int, step: int) -> int:
    """`focus_absolute` moves in steps of 5 on this camera; 21 is not writable."""
    return value - (value % step) if step > 1 else value


def apply(
    cfg: Config,
    *,
    run: Callable[..., subprocess.CompletedProcess] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    exists: Callable[[str], bool] = os.path.exists,
    clock: Callable[[], float] = time.monotonic,
    settle_s: float = SETTLE_S,
) -> dict[str, object]:
    """Apply the lock. Returns a small report that `__main__` logs."""
    run = run or subprocess.run
    if not wait_for_device(cfg.device, cfg.device_wait_s, exists=exists, sleep=sleep, clock=clock):
        LOG.error("%s did not appear within %ss; the stream will start without a tuned camera", cfg.device, cfg.device_wait_s)
        return {"applied": False, "reason": "device-missing", "focus": None}

    # Pin the frame rate first: `exposure_dynamic_framerate` silently reduces
    # fps in low light, which makes "15 fps" a hope rather than a setting.
    _set(run, cfg.device, "exposure_dynamic_framerate", 0)

    focus = cfg.focus
    if focus is None:
        _set(run, cfg.device, "focus_automatic_continuous", 1)
        sleep(settle_s)
        measured = read_control(run, cfg.device, "focus_absolute")
        if measured is not None:
            focus = _snap_to_step(measured, 5)
            LOG.info("autofocus settled at %s; pin it with BRIO_FOCUS=%s", measured, focus)
        else:
            LOG.warning("could not read focus_absolute; leaving autofocus on")
    if focus is not None:
        _set(run, cfg.device, "focus_automatic_continuous", 0)
        _set(run, cfg.device, "focus_absolute", focus)

    if cfg.exposure.strip().isdigit():
        # Manual exposure unlocks exposure_time_absolute; anything else (the
        # default `aperture`) leaves both alone, because the road has bright sky
        # and headlights in one frame and a value chosen at noon is wrong at 5pm.
        _set(run, cfg.device, "auto_exposure", 1)
        _set(run, cfg.device, "exposure_time_absolute", int(cfg.exposure.strip()))

    return {"applied": True, "reason": "ok", "focus": focus}


def main() -> int:
    """`python -m brio_camera.tune` - the same code the entrypoint runs."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    report = apply(Config.from_env())
    return 0 if report["applied"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

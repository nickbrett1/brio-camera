"""The one-shot 4K view-test capture.

`v4l2-ctl` alone, no ffmpeg: reopen the device at 3840x2160 MJPEG, stream
exactly one frame to a file, restore the streaming format and get out of the
way. The saved bytes are a complete JPEG - the `.mjpeg` extension in the note
was cosmetic, and the file here is written as `.jpg` so it opens anywhere.

The restore is in a `finally`. Leaving the device at 4K after a failed capture
would mean the stream comes back at 4K and 5 fps with no obvious cause, which
is a much worse failure than the capture itself.
"""

from __future__ import annotations

import logging
import subprocess
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path

from .config import VIEWTEST_RESOLUTION, Config, split_resolution

LOG = logging.getLogger(__name__)

CAPTURE_TIMEOUT_S = 60
SETTLE_TIMEOUT_S = 20
# The capture lives on a 64 MB tmpfs and is copied to the viewer immediately, so
# only the newest few are worth keeping: enough for `/viewtest/latest.jpg` and a
# second look, not enough to fill the mount on a box that is never backed up.
KEEP_VIEWTESTS = 3


class ViewTestError(RuntimeError):
    """A capture that did not produce a frame, with the stderr that says why."""

    def __init__(self, message: str, *, detail: str = "") -> None:
        super().__init__(message)
        self.detail = detail


Runner = Callable[..., "subprocess.CompletedProcess[str]"]


def _v4l2(
    run: Runner,
    device: str,
    args: Sequence[str],
    *,
    timeout: float = SETTLE_TIMEOUT_S,
) -> subprocess.CompletedProcess[str]:
    argv = ["v4l2-ctl", "-d", device, *args]
    LOG.debug("running %s", " ".join(argv))
    try:
        return run(argv, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        # A missing binary is an image problem, not a camera problem, and the
        # caller's 500 should say so rather than surface a bare errno.
        raise ViewTestError(f"cannot run v4l2-ctl: {exc}") from exc


def _check(result: subprocess.CompletedProcess[str], what: str) -> None:
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise ViewTestError(f"{what} failed: {detail or 'v4l2-ctl returned ' + str(result.returncode)}", detail=detail)


def capture_once(
    cfg: Config,
    *,
    run: Runner | None = None,
    now: Callable[[], datetime] | None = None,
) -> dict[str, object]:
    """Take one 3840x2160 frame and return its metadata.

    EBUSY is the expected failure when the caller forgot the exclusive section;
    it is reported as-is because "device or resource busy" tells an operator
    that someone is watching, which is the fix.
    """
    run = run or subprocess.run
    now = now or (lambda: datetime.now(UTC))
    width, height = split_resolution(VIEWTEST_RESOLUTION)
    out_dir = cfg.viewtest_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = now().strftime("%Y%m%dT%H%M%SZ")
    target = out_dir / f"viewtest-{stamp}.jpg"

    try:
        _check(
            _v4l2(
                run,
                cfg.device,
                [
                    f"--set-fmt-video=width={width},height={height},pixelformat=MJPG",
                    "--set-parm=5",
                ],
            ),
            "setting the 4K capture format",
        )
        _check(
            _v4l2(
                run,
                cfg.device,
                ["--stream-mmap", "--stream-count=1", f"--stream-to={target}"],
                timeout=CAPTURE_TIMEOUT_S,
            ),
            "capturing the 4K frame",
        )
    finally:
        # Restore before anyone can look at the device again, whether the
        # capture worked or not.
        _restore(run, cfg)

    if not target.exists() or target.stat().st_size == 0:
        raise ViewTestError("v4l2-ctl reported success but wrote no frame")
    _prune(out_dir)
    LOG.info("view test captured %s (%s bytes)", target, target.stat().st_size)
    return {
        "width": width,
        "height": height,
        "bytes": target.stat().st_size,
        "path": str(target),
        "name": target.name,
        "taken_at": now().isoformat(),
        "url": "/viewtest/latest.jpg",
    }


def _prune(out_dir: Path, keep: int = KEEP_VIEWTESTS) -> list[Path]:
    """Delete all but the newest `keep` captures. Never fatal.

    A read-only or full mount must not turn a successful capture into an error:
    the frame is already written and the caller is about to fetch it.
    """
    try:
        files = sorted(out_dir.glob("viewtest-*.jpg"))
    except OSError as exc:
        LOG.warning("cannot list %s: %s", out_dir, exc)
        return []
    removed = []
    for stale in files[:-keep] if keep > 0 else files:
        try:
            stale.unlink()
            removed.append(stale)
        except OSError as exc:
            LOG.warning("cannot remove %s: %s", stale, exc)
    if removed:
        LOG.info("pruned %s old view test(s), keeping the newest %s", len(removed), keep)
    return removed


def _restore(run: Runner, cfg: Config) -> None:
    width, height = split_resolution(cfg.resolution)
    try:
        _check(
            _v4l2(
                run,
                cfg.device,
                [f"--set-fmt-video=width={width},height={height},pixelformat=MJPG", f"--set-parm={cfg.fps}"],
            ),
            "restoring the streaming format",
        )
    except ViewTestError as exc:
        # Loud, but not fatal: the supervisor restarts ustreamer either way and
        # ustreamer re-initialises the device at its own configured format.
        LOG.error("could not restore %s after the view test: %s", cfg.resolution, exc)


def latest(cfg: Config) -> Path | None:
    """The newest captured frame, or None when the view test has never run."""
    try:
        files = sorted(cfg.viewtest_dir.glob("viewtest-*.jpg"))
    except OSError:
        return None
    return files[-1] if files else None

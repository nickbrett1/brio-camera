"""The HD/4K switch, and the tiny file that makes it stick.

`ustreamer` only reads `--resolution` at startup, so a resolution change is
necessarily stop/start. That is the same mechanism `Supervisor.exclusive()`
already uses for the 4K view test, and it is deliberately not a second way to
control the process: `Supervisor.restart()` is the one implementation.

The choice lives in `STATE_DIR/resolution.json` (a few bytes on a host mount,
because `/data` is a tmpfs). Two rules keep the endpoint honest:

* the POST writes the file, restarts ustreamer, and polls ustreamer's own
  `/state` until the resolution it reports is the one requested - it does not
  answer 200 on the strength of a successful `Popen`;
* a file that cannot be written is reported as `persisted: false`, not hidden
  behind a 200 that claims the choice stuck.

GET always reports what ustreamer is *actually* doing. `mode` is `hd` or `4k`
only when the reported size matches one of them; anything else is `custom`.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .config import DEFAULT_RESOLUTION, Config, split_resolution
from .supervisor import Supervisor

LOG = logging.getLogger(__name__)

# The contract's two modes. Order matters only for error messages.
MODES: dict[str, tuple[int, int]] = {
    "hd": (1920, 1080),
    "4k": (3840, 2160),
}
DEFAULT_MODE = "hd"
STATE_FILENAME = "resolution.json"
VERIFY_TIMEOUT_S = 20.0
POLL_INTERVAL_S = 0.25
STATE_TIMEOUT_S = 2.0


class UnknownMode(ValueError):
    """The POST named a mode that is not `hd` or `4k`."""


class ResolutionSwitchError(RuntimeError):
    """ustreamer did not come back at the requested resolution.

    Carries the payload the endpoint should return, so a 503 can say what
    ustreamer is doing now instead of only that the switch failed.
    """

    def __init__(self, message: str, *, payload: dict[str, object]) -> None:
        super().__init__(message)
        self.payload = payload


def mode_for_size(width: int, height: int) -> str | None:
    """`hd`/`4k` for a matching size, else None (the caller says `custom`)."""
    for name, size in MODES.items():
        if (width, height) == size:
            return name
    return None


def size_for_mode(mode: str) -> tuple[int, int]:
    try:
        return MODES[mode]
    except KeyError as exc:
        raise UnknownMode(f"unknown mode {mode!r}; expected one of: {', '.join(MODES)}") from exc


def state_resolution(state: dict[str, Any] | None) -> tuple[int, int] | None:
    """Pull `result.source.resolution` out of ustreamer's `/state` JSON.

    Tolerant on purpose: `/state` is another process's output, and a field
    that moved must make the endpoint say `custom`/unknown, not crash it.
    """
    if not isinstance(state, dict):
        return None
    try:
        resolution = state["result"]["source"]["resolution"]
        return int(resolution["width"]), int(resolution["height"])
    except (KeyError, TypeError, ValueError):
        return None


def state_online(state: dict[str, Any] | None) -> bool | None:
    if not isinstance(state, dict):
        return None
    try:
        return bool(state["result"]["source"]["online"])
    except (KeyError, TypeError):
        return None


def read_state_file(cfg: Config) -> dict[str, Any] | None:
    """The persisted record, or None when absent/unreadable/not a mode.

    An unreadable file is treated exactly like an absent one: the box must
    still boot, at the default resolution, rather than refuse to start.
    """
    try:
        payload = json.loads(cfg.resolution_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict) or payload.get("mode") not in MODES:
        return None
    return payload


def persisted_mode(cfg: Config) -> str | None:
    payload = read_state_file(cfg)
    return str(payload["mode"]) if payload else None


def write_state_file(cfg: Config, mode: str) -> bool:
    """Write the choice atomically. False means it did not stick."""
    size_for_mode(mode)  # validate before touching the disk
    target = cfg.resolution_file
    tmp = target.with_name(target.name + ".tmp")
    payload = {"mode": mode, "width": MODES[mode][0], "height": MODES[mode][1]}
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(payload) + "\n", encoding="utf-8")
        os.replace(tmp, target)
    except OSError as exc:
        LOG.warning("cannot persist resolution %s to %s: %s", mode, target, exc)
        try:
            tmp.unlink()
        except OSError:
            pass
        return False
    return True


def load_resolution(cfg: Config) -> str:
    """The resolution ustreamer should start at.

    A readable state file wins over everything: that is what "it sticks"
    means across a reboot. With no file (or a bad one) the configured
    resolution is used, which defaults to 1920x1080.
    """
    mode = persisted_mode(cfg)
    if mode is not None:
        width, height = MODES[mode]
        return f"{width}x{height}"
    return cfg.resolution or DEFAULT_RESOLUTION


def _http_state_reader(port: int) -> Callable[[], dict[str, Any]]:
    url = f"http://127.0.0.1:{port}/state"

    def read() -> dict[str, Any]:
        with urllib.request.urlopen(url, timeout=STATE_TIMEOUT_S) as response:  # noqa: S310 - fixed localhost URL
            return json.loads(response.read())

    return read


class ResolutionController:
    """GET/POST behaviour for `/resolution`, with the switch serialised."""

    def __init__(
        self,
        cfg: Config,
        supervisor: Supervisor,
        *,
        state_reader: Callable[[], dict[str, Any]] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        verify_timeout_s: float = VERIFY_TIMEOUT_S,
        poll_interval_s: float = POLL_INTERVAL_S,
    ) -> None:
        self.cfg = cfg
        self.supervisor = supervisor
        self._state_reader = state_reader or _http_state_reader(cfg.stream_port)
        self._sleep = sleep
        self._clock = clock
        self._verify_timeout_s = verify_timeout_s
        self._poll_interval_s = poll_interval_s
        # One request at a time: two POSTs must not interleave a stop, a start
        # and a poll, or the loser could report the winner's resolution.
        self._lock = threading.Lock()

    # -- observation -------------------------------------------------------

    def read_state(self) -> dict[str, Any] | None:
        try:
            return self._state_reader()
        except Exception as exc:  # noqa: BLE001 - ustreamer down is an expected answer
            LOG.debug("ustreamer /state unavailable: %s", exc)
            return None

    def describe(self) -> dict[str, object]:
        """The GET payload: observed where possible, configured where not."""
        state = self.read_state()
        observed = state_resolution(state)
        persisted = persisted_mode(self.cfg)
        status = self.supervisor.status()

        if observed is not None:
            width, height = observed
            mode = mode_for_size(width, height) or "custom"
            source = "ustreamer"
        else:
            # No /state: report the resolution this process would run at, and
            # say so rather than implying ustreamer confirmed anything.
            resolution = load_resolution(self.cfg)
            try:
                width, height = split_resolution(resolution)
            except ValueError:
                width, height = MODES[DEFAULT_MODE]
            mode = mode_for_size(width, height) or "custom"
            source = "configured"

        return {
            "mode": mode,
            "width": width,
            "height": height,
            "persisted": persisted is not None,
            "requested": persisted,
            "source": source,
            "online": state_online(state),
            "ustreamer": status,
        }

    # -- switching ---------------------------------------------------------

    def _wait_for(self, target: tuple[int, int]) -> dict[str, Any] | None:
        """Poll `/state` until it reports `target`.

        Returns the last state read even on timeout, so a 503 can say what
        ustreamer actually reports rather than only that it did not match.
        """
        deadline = self._clock() + self._verify_timeout_s
        while True:
            state = self.read_state()
            if state_resolution(state) == target:
                return state
            if self._clock() >= deadline:
                return state
            self._sleep(self._poll_interval_s)

    def apply(self, mode: str) -> dict[str, object]:
        """Persist, restart, verify. Returns the 200 body or raises."""
        width, height = size_for_mode(mode)  # UnknownMode before any side effect
        target = (width, height)

        with self._lock:
            before_state = self.read_state()
            before = state_resolution(before_state)
            persisted = write_state_file(self.cfg, mode)

            running = bool(self.supervisor.status().get("running"))
            changed = before != target
            restarted = False
            started = True
            if changed or not running:
                argv = self.cfg.ustreamer_argv(f"{width}x{height}")
                LOG.info("switching ustreamer to %sx%s (mode=%s)", width, height, mode)
                started = self.supervisor.restart(argv)
                restarted = True

            observed = self._wait_for(target) if started else self.read_state()
            payload: dict[str, object] = {
                "mode": mode,
                "width": width,
                "height": height,
                "persisted": persisted,
                "changed": changed,
                "restarted": restarted,
                "observed": state_resolution(observed) == target,
                "online": state_online(observed),
                "ustreamer": self.supervisor.status(),
            }

            if not started:
                raise ResolutionSwitchError(
                    "ustreamer did not start after the resolution change", payload=payload
                )
            if state_resolution(observed) != target:
                detail = "ustreamer did not report the requested resolution"
                if observed is None:
                    detail += " (its /state is not answering)"
                else:
                    size = state_resolution(observed)
                    detail += f" (it reports {size[0]}x{size[1]})" if size else " (no resolution in /state)"
                raise ResolutionSwitchError(detail, payload=payload)

            return payload


def state_path(cfg: Config) -> Path:
    """Where the choice lives, for the report and for operators."""
    return cfg.resolution_file

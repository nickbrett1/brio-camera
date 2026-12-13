"""Supervision of the ustreamer child process.

This is the piece systemd's `Restart=always` used to provide, and the reason
ustreamer lives inside this container instead of beside it: the 4K view test
needs the device *exclusively*, so the only safe way to take it is to stop the
process that holds it, from the same process tree.

Two rules the implementation exists to enforce:

* A dead child is restarted after a delay, not immediately - a camera in a bad
  state fails instantly and a hot restart loop fills the log and the CPU.
* While an exclusive section runs, `tick()` must not restart anything
  underneath it. That is a lock, not a flag, because the alternative races.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field

LOG = logging.getLogger(__name__)

DEFAULT_GRACE_S = 8.0


class SupervisorBusy(RuntimeError):
    """Raised when an exclusive section could not be taken in time."""


@dataclass
class Supervisor:
    """Runs one command, keeps it running, and steps aside on request.

    Two counters, never one, because the events they describe are opposites:

    * `recoveries` - ustreamer died on its own and was brought back. This is a
      fault (or the tail of one) and the only thing worth alarming on.
    * `switches` - someone asked for a resolution change and the supervisor
      deliberately stopped/started the child to honour it. Normal, requested
      work that says nothing about the camera's health.

    A counter that merges "you asked for this" with "this broke" cannot be
    alarmed on: it rises steadily during perfectly healthy operation, so the
    alarm is either noise or must be ignored. `exclusive()` (the view test's
    stop/start) is a third deliberate kind and increments neither.
    """

    argv: list[str]
    restart_delay_s: float = 3.0
    grace_s: float = DEFAULT_GRACE_S
    popen: object = None
    clock: object = None
    process: object = None
    recoveries: int = field(default=0, init=False)
    switches: int = field(default=0, init=False)
    _pending_recovery: bool = field(default=False, init=False, repr=False)
    started_at: float | None = field(default=None, init=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _next_start_at: float = field(default=0.0, init=False)

    def __post_init__(self) -> None:
        if self.popen is None:
            import subprocess

            self.popen = subprocess.Popen
        if self.clock is None:
            import time

            self.clock = time.monotonic

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> bool:
        """Start the child if it is not running. Returns True if started."""
        with self._lock:
            return self._start_locked()

    def _start_locked(self) -> bool:
        if self.process is not None and self.process.poll() is None:
            return False
        LOG.info("starting: %s", " ".join(self.argv))
        try:
            self.process = self.popen(self.argv)  # type: ignore[operator]
        except OSError as exc:
            # A missing binary is the one failure worth retrying slowly: the
            # image is supposed to contain ustreamer, and a tight loop here
            # would hide the message under thousands of copies of itself.
            LOG.error("cannot start %s: %s", self.argv[0], exc)
            self._next_start_at = self.clock() + max(self.restart_delay_s, 30.0)  # type: ignore[operator]
            return False
        self.started_at = self.clock()  # type: ignore[operator]
        return True

    def restart(self, argv: list[str] | None = None) -> bool:
        """Stop, optionally replace the command, and start again.

        This is the resolution switch's mechanism, deliberately the same
        stop/start the `exclusive()` section uses: ustreamer only reads
        `--resolution` at startup, so a stop/start is the only honest way to
        change it. Returns True when the new child was spawned.

        A successful call counts as a `switch`, never a `recovery`: the child
        did not die, it was replaced on request. The caller asked for this, so
        it must not raise the crash-shaped alarm.
        """
        with self._lock:
            self._stop_locked()
            if argv is not None:
                self.argv = list(argv)
            # An intentional restart is not a death to back off from.
            self._next_start_at = 0.0
            started = self._start_locked()
            if started:
                # A deliberate restart supersedes any death still waiting out
                # its backoff: the child is up again, so there is nothing left
                # for `reconcile()` to recover.
                self._pending_recovery = False
                self.switches += 1
            return started

    def stop(self) -> None:
        """Terminate the child, escalating to SIGKILL after the grace period."""
        with self._lock:
            self._stop_locked()

    def _stop_locked(self) -> None:
        process = self.process
        if process is None:
            return
        if process.poll() is None:
            LOG.info("stopping pid %s", getattr(process, "pid", "?"))
            process.terminate()
            try:
                process.wait(timeout=self.grace_s)
            except Exception:  # noqa: BLE001 - TimeoutExpired, or no wait()
                LOG.warning("child ignored SIGTERM for %ss, killing", self.grace_s)
                process.kill()
                try:
                    process.wait(timeout=5)
                except Exception:  # noqa: BLE001
                    pass
        self.process = None
        self.started_at = None

    def reconcile(self) -> bool:
        """One supervision step. Returns True if the child was (re)started.

        Notice a death and respect the backoff in the same pass: a child that
        exited 200ms ago is marked down and scheduled, and the next pass after
        the delay starts it. Doing both here keeps the loop in `__main__` down
        to one call per second, and keeps the test suite to one method to drive.

        A death is remembered across the backoff (`_pending_recovery`) so the
        start that eventually follows it is counted exactly once, as a
        `recovery`. The normal first start is not a recovery: nothing died.
        """
        if not self._lock.acquire(blocking=False):
            # An exclusive section owns the device; leave it alone.
            return False
        try:
            if self.process is not None and self.process.poll() is not None:
                code = getattr(self.process, "returncode", None)
                LOG.warning("ustreamer exited with %s, restarting in %ss", code, self.restart_delay_s)
                self.process = None
                self.started_at = None
                self._next_start_at = self.clock() + self.restart_delay_s  # type: ignore[operator]
                self._pending_recovery = True
            if self.process is not None and self.process.poll() is None:
                return False
            if self.clock() < self._next_start_at:  # type: ignore[operator]
                return False
            if not self._start_locked():
                return False
            if self._pending_recovery:
                self.recoveries += 1
                self._pending_recovery = False
            return True
        finally:
            self._lock.release()

    # -- exclusive access --------------------------------------------------

    @contextmanager
    def exclusive(self, timeout_s: float = 20.0) -> Iterator[None]:
        """Hold the device: stop the child, yield, then start it again.

        The lock is a plain `threading.Lock` acquired with a timeout so a stuck
        caller produces a 409 rather than a hung request, and the restart lives
        in the `finally` so a failed capture still gives the stream back.
        """
        if not self._lock.acquire(timeout=timeout_s):
            raise SupervisorBusy("another operation is holding the camera")
        try:
            self._stop_locked()
            yield
        finally:
            try:
                # Respect a pending backoff: a child that cannot start at all
                # (missing binary) must not be retried once per view test.
                if self.clock() >= self._next_start_at:  # type: ignore[operator]
                    self._start_locked()
            finally:
                self._lock.release()

    def status(self) -> dict[str, object]:
        process = self.process
        running = process is not None and process.poll() is None
        uptime = None
        if running and self.started_at is not None:
            uptime = round(self.clock() - self.started_at, 1)  # type: ignore[operator]
        return {
            "running": running,
            "pid": getattr(process, "pid", None) if running else None,
            "uptime_s": uptime,
            # `restarts` is kept as the payload's name for the alarm-shaped
            # number, now meaning unexpected recoveries only. Deliberate
            # resolution switches ride beside it, so a consumer can show
            # activity without mistaking it for a fault.
            "restarts": self.recoveries,
            "switches": self.switches,
        }

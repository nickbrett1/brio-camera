"""Supervision: restart after a death, back off, and step aside for the device."""

from __future__ import annotations

import pytest

from brio_camera.supervisor import Supervisor, SupervisorBusy


class FakeProcess:
    def __init__(self, code: int | None = None, pid: int = 4242) -> None:
        self.pid = pid
        self._code = code
        self.terminated = False
        self.killed = False

    def poll(self) -> int | None:
        return self._code

    def terminate(self) -> None:
        self.terminated = True
        self._code = -15

    def kill(self) -> None:
        self.killed = True
        self._code = -9

    def wait(self, timeout: float | None = None) -> int | None:
        return self._code


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def make_supervisor(tmp_path, *, clock=None, processes=None):
    started: list[FakeProcess] = []

    def popen(argv):
        process = FakeProcess()
        if processes is not None:
            processes.append(process)
        started.append(process)
        return process

    sup = Supervisor(["ustreamer"], restart_delay_s=3.0, popen=popen, clock=clock or Clock())
    return sup, started


def test_starts_once_and_keeps_running(tmp_path):
    sup, started = make_supervisor(tmp_path)
    assert sup.reconcile() is True
    assert sup.reconcile() is False
    assert len(started) == 1
    assert sup.status()["running"] is True


def test_a_death_is_restarted_only_after_the_delay(tmp_path):
    clock = Clock()
    sup, started = make_supervisor(tmp_path, clock=clock)
    sup.reconcile()
    started[0]._code = 1

    assert sup.reconcile() is False, "must not restart the instant the child dies"
    clock.now += 2.0
    assert sup.reconcile() is False, "still inside the backoff"
    clock.now += 1.5
    assert sup.reconcile() is True
    assert len(started) == 2
    assert sup.recoveries == 1, "the death is a recovery"
    assert sup.switches == 0, "nothing was asked for"


def test_the_first_start_is_not_a_recovery(tmp_path):
    sup, _ = make_supervisor(tmp_path)
    sup.reconcile()
    assert (sup.recoveries, sup.switches) == (0, 0)


def test_a_deliberate_restart_is_a_switch_not_a_recovery(tmp_path):
    sup, started = make_supervisor(tmp_path)
    sup.reconcile()
    assert sup.restart(["ustreamer", "--resolution", "3840x2160"]) is True
    assert len(started) == 2
    assert sup.switches == 1
    assert sup.recoveries == 0, "a requested switch is not a death"
    assert sup.status()["restarts"] == 0
    assert sup.status()["switches"] == 1


def test_a_failed_deliberate_restart_is_not_counted(tmp_path):
    attempts: list[str] = []

    def popen(argv):
        attempts.append(argv[0])
        if len(attempts) > 1:
            raise FileNotFoundError("ustreamer")

        return FakeProcess()

    sup = Supervisor(["ustreamer"], popen=popen, clock=Clock())
    sup.reconcile()
    assert sup.restart(["ustreamer"]) is False
    assert (sup.recoveries, sup.switches) == (0, 0)


def test_exclusive_counts_neither_restarts_nor_switches(tmp_path):
    sup, _ = make_supervisor(tmp_path)
    sup.reconcile()
    with sup.exclusive():
        pass
    assert (sup.recoveries, sup.switches) == (0, 0)


def test_missing_binary_backs_off_instead_of_spinning(tmp_path):
    attempts: list[str] = []

    def popen(argv):
        attempts.append(argv[0])
        raise FileNotFoundError("ustreamer")

    clock = Clock()
    sup = Supervisor(["ustreamer"], restart_delay_s=3.0, popen=popen, clock=clock)
    assert sup.reconcile() is False
    clock.now += 10
    assert sup.reconcile() is False, "a missing binary waits far longer than the restart delay"
    assert len(attempts) == 1


def test_exclusive_stops_the_child_and_gives_it_back(tmp_path):
    sup, started = make_supervisor(tmp_path)
    sup.reconcile()
    with sup.exclusive():
        assert started[0].terminated is True
        assert sup.reconcile() is False, "the supervisor must not restart under an exclusive section"
        assert len(started) == 1
    assert len(started) == 2
    assert sup.status()["running"] is True


def test_exclusive_restarts_even_when_the_body_raises(tmp_path):
    sup, started = make_supervisor(tmp_path)
    sup.reconcile()
    with pytest.raises(RuntimeError):
        with sup.exclusive():
            raise RuntimeError("capture blew up")
    assert len(started) == 2


def test_exclusive_times_out_rather_than_hanging(tmp_path):
    sup, _ = make_supervisor(tmp_path)
    sup._lock.acquire()
    try:
        with pytest.raises(SupervisorBusy):
            with sup.exclusive(timeout_s=0.05):
                pass
    finally:
        sup._lock.release()


def test_status_reports_uptime_and_pid(tmp_path):
    clock = Clock()
    sup, _ = make_supervisor(tmp_path, clock=clock)
    sup.reconcile()
    clock.now += 12.5
    status = sup.status()
    assert status == {"running": True, "pid": 4242, "uptime_s": 12.5, "restarts": 0, "switches": 0}


def test_status_carries_both_counters_as_ints(tmp_path):
    clock = Clock()
    sup, started = make_supervisor(tmp_path, clock=clock)
    sup.reconcile()
    sup.restart(["ustreamer", "--resolution", "3840x2160"])
    started[1]._code = 1
    sup.reconcile()
    clock.now += 3.0
    sup.reconcile()

    status = sup.status()
    assert status["restarts"] == 1
    assert status["switches"] == 1
    for key in ("restarts", "switches"):
        assert type(status[key]) is int, f"{key} must be an int, never null"


def test_stop_escalates_when_the_child_ignores_sigterm(tmp_path):
    class Stubborn(FakeProcess):
        def wait(self, timeout=None):
            if not self.killed:
                raise TimeoutError
            return self._code

    sup = Supervisor(["ustreamer"], popen=lambda argv: Stubborn(), clock=Clock(), grace_s=0.01)
    sup.reconcile()
    sup.stop()
    assert sup.process is None
    assert sup.status()["running"] is False

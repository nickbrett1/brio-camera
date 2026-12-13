"""Container entry point: `python -m brio_camera`.

Order is the design:

1. create the volume directories the view test writes into, so a fresh named
   volume is never a crash;
2. apply the focus/exposure lock (bounded wait for the device - see `tune`);
3. start ustreamer as a child and supervise it;
4. serve the health JSON and `/viewtest` on `:8081`.

The process does not exit when the camera is absent. `tune` logs the failure and
`/healthz` answers 503, which makes the container *unhealthy* without making it
a crash loop - a container that cannot start is a container whose logs nobody
reads, and the whole point of the health JSON is to say what is wrong.
"""

from __future__ import annotations

import logging
import signal
import threading
import time
from dataclasses import replace

from . import resolution, server, tune
from .config import Config
from .supervisor import Supervisor

LOG = logging.getLogger("brio_camera")

SUPERVISE_INTERVAL_S = 1.0


def _ensure_dirs(cfg: Config) -> None:
    # Two directories, and both are transient: `/data` is a tmpfs, and the view
    # test's JPEG exists only long enough to be served once and copied to the
    # viewer. Nothing else on this box writes a file.
    for directory in (cfg.data_dir, cfg.viewtest_dir, cfg.state_dir):
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            LOG.warning("cannot create %s: %s", directory, exc)


def _supervise(supervisor: Supervisor, stop: threading.Event) -> None:
    while not stop.wait(SUPERVISE_INTERVAL_S):
        try:
            supervisor.reconcile()
        except Exception:  # noqa: BLE001 - the loop must outlive any single step
            LOG.exception("supervision step failed")


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    cfg = Config.from_env()
    # The persisted choice wins over the environment: that is what "it sticks"
    # means across a reboot. With no readable file the configured resolution
    # (1920x1080 by default) is used.
    cfg = replace(cfg, resolution=resolution.load_resolution(cfg))
    LOG.info("streaming resolution: %s", cfg.resolution)
    _ensure_dirs(cfg)

    report = tune.apply(cfg)
    if report["applied"]:
        LOG.info("camera tuned (focus=%s)", report["focus"])

    supervisor = Supervisor(cfg.ustreamer_argv(), restart_delay_s=cfg.restart_delay_s)
    supervisor.start()

    stop = threading.Event()
    worker = threading.Thread(target=_supervise, args=(supervisor, stop), name="supervisor", daemon=True)
    worker.start()

    def _shutdown(signum: int, _frame: object) -> None:
        LOG.info("signal %s: stopping", signum)
        stop.set()
        supervisor.stop()
        # The HTTP loop is a daemon thread; returning from main is the exit.
        raise SystemExit(0)

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, _shutdown)

    try:
        server.serve_forever(cfg, supervisor)
    finally:
        stop.set()
        supervisor.stop()
        time.sleep(0)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

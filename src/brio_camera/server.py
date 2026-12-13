"""The stdlib HTTP face of brio-camera on :8081.

Four endpoints, matching the contract in the design note §5 and the consumer
in `camera-viewer/tiny.py`:

| Route                   | Returns                                        |
|-------------------------|------------------------------------------------|
| `GET /`                 | the health JSON                                |
| `GET /healthz`          | `ok`, or 503 when the camera is absent         |
| `POST /viewtest`        | `{width, height, …}` after the one-shot capture |
| `GET /viewtest/latest.jpg` | the most recent 4K frame                    |
| `GET /resolution`       | what ustreamer is running at, plus `persisted` |
| `POST /resolution`      | `{"mode": "hd" or "4k"}`: persist, restart, verify |

`GET /` deliberately answers 200 even with no camera: it is the diagnostics
surface, and a 5xx there would hide the very fields that say why. `/healthz` is
the Docker HEALTHCHECK and *does* fail without a camera, so `docker ps` shows
`unhealthy` instead of a container that looks fine and serves nothing.
"""

from __future__ import annotations

import json
import logging
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from . import health, resolution, viewtest
from .config import Config
from .supervisor import Supervisor, SupervisorBusy

LOG = logging.getLogger(__name__)

ALLOWED_METHODS = ("GET", "POST")


class Deps:
    """What the handler needs, injected so tests need no camera or child."""

    def __init__(
        self,
        cfg: Config,
        supervisor: Supervisor,
        *,
        root: Path = Path("/"),
        health_snapshot: Any = None,
        resolution_controller: Any = None,
    ) -> None:
        self.cfg = cfg
        self.supervisor = supervisor
        self.root = root
        self.health_snapshot = health_snapshot or (lambda: health.snapshot(root, cfg.device))
        self.resolution = resolution_controller or resolution.ResolutionController(cfg, supervisor)


def make_handler(deps: Deps) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "brio-health/1.0"
        protocol_version = "HTTP/1.1"

        # -- plumbing ------------------------------------------------------

        def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
            LOG.debug("%s - %s", self.address_string(), fmt % args)

        def _send(self, status: int, body: bytes, content_type: str, extra: dict[str, str] | None = None) -> None:
            self.send_response(status)
            self.send_header("content-type", content_type)
            self.send_header("content-length", str(len(body)))
            self.send_header("cache-control", "no-store")
            for key, value in (extra or {}).items():
                self.send_header(key, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, status: int, payload: object) -> None:
            self._send(status, json.dumps(payload).encode("utf-8"), "application/json")

        def _error(self, status: int, message: str, **extra: object) -> None:
            self._json(status, {"error": message, **extra})

        def _caller(self) -> str:
            """Who is asking, for the log: peer, proxy chain and client name.

            A resolution switch used to log only `mode=4k`, which made a
            mystery switch unattributable after the fact. These values are
            caller-controlled, so CR/LF are folded and each is length-capped
            before it reaches a log line - otherwise a `User-Agent` could forge
            entries.
            """

            def clean(value: object, limit: int) -> str:
                text = str(value or "").replace("\r", " ").replace("\n", " ").strip()
                return text[:limit] or "-"

            peer = clean(self.client_address[0] if self.client_address else None, 64)
            forwarded = clean(self.headers.get("x-forwarded-for"), 200)
            agent = clean(self.headers.get("user-agent"), 200)
            return f"peer={peer} xff={forwarded} ua={agent}"

        # -- routes --------------------------------------------------------

        def do_GET(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if path == "/":
                return self._health()
            if path == "/healthz":
                return self._healthz()
            if path == "/resolution":
                return self._resolution_get()
            if path in ("/viewtest/latest.jpg", "/viewtest/latest"):
                return self._latest()
            return self._error(HTTPStatus.NOT_FOUND, f"no such route: {path}")

        def do_POST(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if path == "/resolution":
                return self._resolution_post()
            if path == "/viewtest":
                return self._viewtest()
            return self._error(HTTPStatus.NOT_FOUND, f"no such route: {path}")

        # -- handlers ------------------------------------------------------

        def _health(self) -> None:
            try:
                payload = deps.health_snapshot()
            except Exception as exc:  # noqa: BLE001 - a broken sensor is not a dead server
                LOG.exception("health snapshot failed")
                return self._error(HTTPStatus.INTERNAL_SERVER_ERROR, f"health snapshot failed: {exc}")
            payload = dict(payload)
            payload.setdefault("cpu_temp_c", None)
            # Extra keys are additive: the viewer reads the ones it knows and
            # ignores the rest, and the process state is what tells an operator
            # whether a missing stream is the camera or the streamer.
            payload["ustreamer"] = deps.supervisor.status()
            self._json(HTTPStatus.OK, payload)

        def _healthz(self) -> None:
            payload = deps.health_snapshot()
            if payload.get("camera_present"):
                self._send(HTTPStatus.OK, b"ok\n", "text/plain; charset=utf-8")
            else:
                self._send(HTTPStatus.SERVICE_UNAVAILABLE, b"camera absent\n", "text/plain; charset=utf-8")

        def _read_json(self) -> object:
            try:
                length = int(self.headers.get("content-length") or 0)
            except ValueError as exc:
                raise ValueError("content-length is not a number") from exc
            if length <= 0:
                raise ValueError("an empty body is not valid JSON")
            if length > 64 * 1024:
                raise ValueError("body too large")
            raw = self.rfile.read(length)
            try:
                return json.loads(raw)
            except ValueError as exc:
                raise ValueError(f"body is not JSON: {exc}") from exc

        def _resolution_get(self) -> None:
            try:
                payload = deps.resolution.describe()
            except Exception as exc:  # noqa: BLE001
                LOG.exception("resolution read failed")
                return self._json(
                    HTTPStatus.INTERNAL_SERVER_ERROR, {"detail": f"resolution read failed: {exc}"}
                )
            self._json(HTTPStatus.OK, payload)

        def _resolution_post(self) -> None:
            caller = self._caller()
            try:
                body = self._read_json()
            except ValueError as exc:
                LOG.warning("resolution request refused: mode=<unparsed> %s: %s", caller, exc)
                return self._json(HTTPStatus.BAD_REQUEST, {"detail": str(exc)})
            if not isinstance(body, dict) or not isinstance(body.get("mode"), str):
                LOG.warning("resolution request refused: mode=<missing> %s", caller)
                return self._json(
                    HTTPStatus.BAD_REQUEST, {"detail": 'expected a JSON object with {"mode": "hd"|"4k"}'}
                )
            # Only the mode is ever logged: the body may carry anything else,
            # and none of it belongs in a log line.
            mode = body["mode"].strip().lower()
            LOG.info("resolution request: mode=%s %s", mode, caller)
            try:
                payload = deps.resolution.apply(mode)
            except resolution.UnknownMode as exc:
                LOG.warning("resolution request refused: mode=%s %s: %s", mode, caller, exc)
                return self._json(HTTPStatus.BAD_REQUEST, {"detail": str(exc)})
            except resolution.ResolutionSwitchError as exc:
                LOG.warning("resolution switch failed: mode=%s %s: %s", mode, caller, exc)
                return self._json(HTTPStatus.SERVICE_UNAVAILABLE, {"detail": str(exc), **exc.payload})
            except Exception as exc:  # noqa: BLE001
                LOG.exception("resolution switch crashed: mode=%s %s", mode, caller)
                return self._json(
                    HTTPStatus.SERVICE_UNAVAILABLE, {"detail": f"resolution switch crashed: {exc}"}
                )
            LOG.info(
                "resolution switch applied: mode=%s %s changed=%s restarted=%s",
                mode,
                caller,
                payload.get("changed"),
                payload.get("restarted"),
            )
            self._json(HTTPStatus.OK, payload)

        def _latest(self) -> None:
            path = viewtest.latest(deps.cfg)
            if path is None:
                return self._error(HTTPStatus.NOT_FOUND, "no view-test frame has been captured yet")
            self._send(HTTPStatus.OK, path.read_bytes(), "image/jpeg")

        def _viewtest(self) -> None:
            try:
                with deps.supervisor.exclusive():
                    result = viewtest.capture_once(deps.cfg)
            except SupervisorBusy as exc:
                return self._error(HTTPStatus.CONFLICT, str(exc))
            except viewtest.ViewTestError as exc:
                LOG.warning("view test failed: %s", exc)
                return self._error(HTTPStatus.INTERNAL_SERVER_ERROR, str(exc), detail=exc.detail or None)
            except Exception as exc:  # noqa: BLE001
                LOG.exception("view test crashed")
                return self._error(HTTPStatus.INTERNAL_SERVER_ERROR, f"view test crashed: {exc}")
            self._json(HTTPStatus.OK, result)

    return Handler


def serve_forever(cfg: Config, supervisor: Supervisor, *, root: Path = Path("/")) -> None:
    httpd = ThreadingHTTPServer((cfg.health_host, cfg.health_port), make_handler(Deps(cfg, supervisor, root=root)))
    LOG.info("health server listening on %s:%s", cfg.health_host, cfg.health_port)
    httpd.serve_forever()

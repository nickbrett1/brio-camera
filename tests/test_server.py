"""The HTTP face, driven over a real socket on an ephemeral port.

Nothing here needs a camera: the health snapshot is injected and the supervisor
is a stub, which is the same seam the viewer's fake-tiny tests use on the other
side of the contract.
"""

from __future__ import annotations

import json
import logging
import threading
import urllib.error
import urllib.request
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from brio_camera.config import Config
from brio_camera.server import Deps, make_handler
from brio_camera.supervisor import SupervisorBusy


class StubSupervisor:
    def __init__(self, *, busy: bool = False) -> None:
        self.busy = busy
        self.exclusive_calls = 0

    @contextmanager
    def exclusive(self, timeout_s: float = 20.0):
        if self.busy:
            raise SupervisorBusy("another operation is holding the camera")
        self.exclusive_calls += 1
        yield

    def status(self) -> dict:
        return {"running": True, "pid": 11, "uptime_s": 4.0, "restarts": 1, "switches": 2}


class StubResolution:
    """A `/resolution` controller that records calls and can refuse."""

    def __init__(self, *, error: Exception | None = None) -> None:
        self.error = error
        self.modes: list[str] = []

    def apply(self, mode: str) -> dict:
        from brio_camera import resolution

        if self.error is not None:
            raise self.error
        if mode not in resolution.MODES:
            raise resolution.UnknownMode(f"unknown mode {mode!r}; expected one of: hd, 4k")
        self.modes.append(mode)
        return {"mode": mode, "width": 3840, "height": 2160, "changed": True, "restarted": True}


@pytest.fixture
def serve(tmp_path):
    servers: list[ThreadingHTTPServer] = []

    def start(
        cfg: Config,
        supervisor: StubSupervisor,
        payload: dict | None = None,
        resolution_controller: object | None = None,
    ):
        data = payload if payload is not None else {"cpu_temp_c": 39.1, "camera_present": True}
        deps = Deps(
            cfg,
            supervisor,
            health_snapshot=lambda: dict(data),
            resolution_controller=resolution_controller,
        )
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(deps))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        servers.append(httpd)
        return f"http://127.0.0.1:{httpd.server_address[1]}"

    yield start
    for httpd in servers:
        httpd.shutdown()
        httpd.server_close()


def get(url: str):
    with urllib.request.urlopen(url, timeout=5) as response:
        return response.status, response.headers.get("content-type"), response.read()


def post(url: str, body: object | None = None, headers: dict[str, str] | None = None):
    data = None if body is None else json.dumps(body).encode("utf-8")
    request = urllib.request.Request(url, data=data, method="POST", headers=headers or {})
    with urllib.request.urlopen(request, timeout=5) as response:
        return response.status, json.loads(response.read())


def test_root_is_the_health_json_plus_process_state(serve, tmp_path):
    base = serve(Config(data_dir=tmp_path), StubSupervisor(), {"cpu_temp_c": 39.1, "camera_present": True})
    status, _, body = get(base + "/")
    payload = json.loads(body)
    assert status == 200
    assert payload["cpu_temp_c"] == 39.1
    assert payload["ustreamer"] == {
        "running": True,
        "pid": 11,
        "uptime_s": 4.0,
        "restarts": 1,
        "switches": 2,
    }


def test_root_stays_200_without_a_camera_so_the_diagnostics_survive(serve, tmp_path):
    base = serve(Config(data_dir=tmp_path), StubSupervisor(), {"camera_present": False})
    status, _, body = get(base + "/")
    assert status == 200
    assert json.loads(body)["camera_present"] is False


def test_healthz_is_503_when_the_camera_is_absent(serve, tmp_path):
    base = serve(Config(data_dir=tmp_path), StubSupervisor(), {"camera_present": False})
    with pytest.raises(urllib.error.HTTPError) as exc:
        get(base + "/healthz")
    assert exc.value.code == 503


def test_healthz_is_ok_with_the_camera(serve, tmp_path):
    base = serve(Config(data_dir=tmp_path), StubSupervisor(), {"camera_present": True})
    status, _, body = get(base + "/healthz")
    assert (status, body.strip()) == (200, b"ok")


def test_viewtest_holds_the_device_exclusively_and_returns_metadata(serve, tmp_path, monkeypatch):
    from brio_camera import viewtest

    monkeypatch.setattr(viewtest, "capture_once", lambda cfg: {"width": 3840, "height": 2160, "bytes": 10})
    supervisor = StubSupervisor()
    base = serve(Config(data_dir=tmp_path), supervisor)
    status, payload = post(base + "/viewtest")
    assert status == 200
    assert payload["width"] == 3840
    assert supervisor.exclusive_calls == 1, "the capture must not run beside the streamer"


def test_viewtest_409_when_something_else_holds_the_camera(serve, tmp_path):
    base = serve(Config(data_dir=tmp_path), StubSupervisor(busy=True))
    with pytest.raises(urllib.error.HTTPError) as exc:
        post(base + "/viewtest")
    assert exc.value.code == 409
    assert "holding the camera" in json.loads(exc.value.read())["error"]


def test_viewtest_failure_names_the_cause(serve, tmp_path, monkeypatch):
    from brio_camera import viewtest

    def boom(cfg):
        raise viewtest.ViewTestError("capturing the 4K frame failed: Device or resource busy", detail="EBUSY")

    monkeypatch.setattr(viewtest, "capture_once", boom)
    base = serve(Config(data_dir=tmp_path), StubSupervisor())
    with pytest.raises(urllib.error.HTTPError) as exc:
        post(base + "/viewtest")
    assert exc.value.code == 500
    body = json.loads(exc.value.read())
    assert "busy" in body["error"]
    assert body["detail"] == "EBUSY"


def test_latest_jpg_404s_before_the_first_capture(serve, tmp_path):
    base = serve(Config(data_dir=tmp_path), StubSupervisor())
    with pytest.raises(urllib.error.HTTPError) as exc:
        get(base + "/viewtest/latest.jpg")
    assert exc.value.code == 404


def test_latest_jpg_serves_the_newest_frame(serve, tmp_path):
    cfg = Config(data_dir=tmp_path)
    cfg.viewtest_dir.mkdir(parents=True)
    (cfg.viewtest_dir / "viewtest-20261212T130000Z.jpg").write_bytes(b"older")
    (cfg.viewtest_dir / "viewtest-20261212T140000Z.jpg").write_bytes(b"\xff\xd8newer")
    base = serve(cfg, StubSupervisor())
    status, content_type, body = get(base + "/viewtest/latest.jpg")
    assert (status, content_type, body) == (200, "image/jpeg", b"\xff\xd8newer")


def _log_text(caplog) -> str:
    return "\n".join(record.getMessage() for record in caplog.records)


def test_resolution_post_logs_the_caller_on_accept(serve, tmp_path, caplog):
    controller = StubResolution()
    base = serve(Config(data_dir=tmp_path), StubSupervisor(), resolution_controller=controller)
    headers = {"User-Agent": "camera-viewer/1.2", "X-Forwarded-For": "203.0.113.7"}
    with caplog.at_level(logging.INFO, logger="brio_camera.server"):
        status, payload = post(base + "/resolution", {"mode": "4k"}, headers=headers)
    assert status == 200
    assert controller.modes == ["4k"]
    text = _log_text(caplog)
    assert "mode=4k" in text
    assert "peer=127.0.0.1" in text, "the requesting peer must be attributable"
    assert "203.0.113.7" in text, "a proxy chain must survive into the log"
    assert "camera-viewer/1.2" in text, "the client name is the useful half"


def test_resolution_post_logs_the_caller_on_refusal(serve, tmp_path, caplog):
    controller = StubResolution()
    base = serve(Config(data_dir=tmp_path), StubSupervisor(), resolution_controller=controller)
    headers = {"User-Agent": "mystery-client/0.1", "X-Forwarded-For": "198.51.100.9"}
    with caplog.at_level(logging.INFO, logger="brio_camera.server"):
        with pytest.raises(urllib.error.HTTPError) as exc:
            post(base + "/resolution", {"mode": "8k", "token": "do-not-log-me"}, headers=headers)
    assert exc.value.code == 400
    text = _log_text(caplog)
    assert "mode=8k" in text
    assert "peer=127.0.0.1" in text
    assert "198.51.100.9" in text
    assert "mystery-client/0.1" in text
    assert "do-not-log-me" not in text, "nothing beyond the mode is logged"


def test_resolution_post_logs_the_caller_when_the_switch_fails(serve, tmp_path, caplog):
    from brio_camera import resolution

    error = resolution.ResolutionSwitchError(
        "ustreamer did not start after the resolution change", payload={"observed": False}
    )
    controller = StubResolution(error=error)
    base = serve(Config(data_dir=tmp_path), StubSupervisor(), resolution_controller=controller)
    with caplog.at_level(logging.INFO, logger="brio_camera.server"):
        with pytest.raises(urllib.error.HTTPError) as exc:
            post(base + "/resolution", {"mode": "4k"}, headers={"User-Agent": "viewer/9"})
    assert exc.value.code == 503
    text = _log_text(caplog)
    assert "peer=127.0.0.1" in text and "viewer/9" in text
    assert "mode=4k" in text


def test_unknown_routes_are_404(serve, tmp_path):
    base = serve(Config(data_dir=tmp_path), StubSupervisor())
    with pytest.raises(urllib.error.HTTPError) as exc:
        get(base + "/nope")
    assert exc.value.code == 404


def test_get_on_viewtest_is_not_a_capture(serve, tmp_path):
    base = serve(Config(data_dir=tmp_path), StubSupervisor())
    with pytest.raises(urllib.error.HTTPError) as exc:
        get(base + "/viewtest")
    assert exc.value.code == 404, "the capture is a POST; a GET must not take the device"


def test_a_broken_sensor_does_not_take_the_endpoint_down(tmp_path):
    def explode():
        raise OSError("hwmon vanished")

    deps = Deps(Config(data_dir=tmp_path), StubSupervisor(), health_snapshot=explode)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(deps))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        with pytest.raises(urllib.error.HTTPError) as exc:
            get(f"http://127.0.0.1:{httpd.server_address[1]}/")
        assert exc.value.code == 500
        assert "health snapshot failed" in json.loads(exc.value.read())["error"]
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_latest_route_ignores_a_directory_that_does_not_exist(tmp_path):
    from brio_camera.viewtest import latest

    assert latest(Config(data_dir=Path("/nonexistent-root"))) is None

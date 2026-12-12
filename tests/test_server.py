"""The HTTP face, driven over a real socket on an ephemeral port.

Nothing here needs a camera: the health snapshot is injected and the supervisor
is a stub, which is the same seam the viewer's fake-tiny tests use on the other
side of the contract.
"""

from __future__ import annotations

import json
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
        return {"running": True, "pid": 11, "uptime_s": 4.0, "restarts": 1}


@pytest.fixture
def serve(tmp_path):
    servers: list[ThreadingHTTPServer] = []

    def start(cfg: Config, supervisor: StubSupervisor, payload: dict | None = None):
        data = payload if payload is not None else {"cpu_temp_c": 39.1, "camera_present": True}
        deps = Deps(cfg, supervisor, health_snapshot=lambda: dict(data))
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


def post(url: str):
    request = urllib.request.Request(url, method="POST")
    with urllib.request.urlopen(request, timeout=5) as response:
        return response.status, json.loads(response.read())


def test_root_is_the_health_json_plus_process_state(serve, tmp_path):
    base = serve(Config(data_dir=tmp_path), StubSupervisor(), {"cpu_temp_c": 39.1, "camera_present": True})
    status, _, body = get(base + "/")
    payload = json.loads(body)
    assert status == 200
    assert payload["cpu_temp_c"] == 39.1
    assert payload["ustreamer"] == {"running": True, "pid": 11, "uptime_s": 4.0, "restarts": 1}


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

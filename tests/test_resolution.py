"""The resolution switch: what GET reports, and what POST makes stick.

No camera and no ustreamer process: `/state` is a fake callable and the
supervisor is a stub, which is the same seam the view-test tests use. The three
things these tests exist to pin down are:

* GET reports what ustreamer *actually* reports, with `custom` when it matches
  neither mode;
* POST writes the file before it restarts, and only answers 200 once the new
  `/state` agrees;
* a failed switch is a 503 that says what ustreamer is doing now, and a file
  that cannot be written is `persisted: false` rather than a quiet lie.
"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from brio_camera import resolution
from brio_camera.config import Config
from brio_camera.server import Deps, make_handler


class FakeUstreamer:
    """A `/state` that changes when the supervisor restarts it."""

    def __init__(self, width: int = 1920, height: int = 1080, *, online: bool = True) -> None:
        self.width = width
        self.height = height
        self.online = online
        self.reads = 0

    def state(self) -> dict:
        self.reads += 1
        return {
            "ok": True,
            "result": {
                "source": {
                    "resolution": {"width": self.width, "height": self.height},
                    "online": self.online,
                }
            },
        }


class StubSupervisor:
    def __init__(self, ustreamer: FakeUstreamer, *, start_ok: bool = True) -> None:
        self.ustreamer = ustreamer
        self.start_ok = start_ok
        self.running = True
        self.restart_calls = 0
        self.argv: list[str] | None = None
        self.on_restart = None

    def status(self) -> dict:
        return {"running": self.running, "pid": 11 if self.running else None, "uptime_s": 1.0, "restarts": 0, "switches": 0}

    def restart(self, argv: list[str]) -> bool:
        self.restart_calls += 1
        self.argv = list(argv)
        if self.on_restart is not None:
            self.on_restart()
        self.running = self.start_ok
        return self.start_ok


def controller(tmp_path, *, start_ok=True, width=1920, height=1080, **kwargs):
    cfg = Config(data_dir=tmp_path, state_dir=tmp_path / "state")
    ustreamer = FakeUstreamer(width, height)
    supervisor = StubSupervisor(ustreamer, start_ok=start_ok)
    kwargs.setdefault("verify_timeout_s", 0.0)
    return (
        resolution.ResolutionController(cfg, supervisor, state_reader=ustreamer.state, **kwargs),
        cfg,
        supervisor,
        ustreamer,
    )


# -- GET -------------------------------------------------------------------


def test_get_reports_what_ustreamer_reports(tmp_path):
    ctl, _, _, _ = controller(tmp_path, width=1920, height=1080)
    payload = ctl.describe()
    assert (payload["mode"], payload["width"], payload["height"]) == ("hd", 1920, 1080)
    assert payload["persisted"] is False, "nothing has been written yet"
    assert payload["source"] == "ustreamer"


def test_get_calls_a_non_hd_4k_size_custom(tmp_path):
    ctl, _, _, _ = controller(tmp_path, width=1280, height=720)
    payload = ctl.describe()
    assert (payload["mode"], payload["width"], payload["height"]) == ("custom", 1280, 720)


def test_get_falls_back_to_the_configured_resolution_when_state_is_down(tmp_path):
    cfg = Config(data_dir=tmp_path, state_dir=tmp_path / "state")
    supervisor = StubSupervisor(FakeUstreamer())

    def refuse():
        raise OSError("connection refused")

    ctl = resolution.ResolutionController(cfg, supervisor, state_reader=refuse)
    payload = ctl.describe()
    assert (payload["mode"], payload["width"], payload["height"]) == ("hd", 1920, 1080)
    assert payload["source"] == "configured"
    assert payload["online"] is None


def test_get_says_persisted_once_a_choice_has_been_written(tmp_path):
    ctl, cfg, _, _ = controller(tmp_path)
    assert resolution.write_state_file(cfg, "4k") is True
    payload = ctl.describe()
    assert payload["persisted"] is True
    assert payload["requested"] == "4k"


# -- POST ------------------------------------------------------------------


def test_post_4k_persists_restarts_and_returns_the_new_state(tmp_path):
    ctl, cfg, supervisor, ustreamer = controller(tmp_path)

    def switched():
        ustreamer.width, ustreamer.height = 3840, 2160

    supervisor.on_restart = switched
    payload = ctl.apply("4k")

    assert (payload["mode"], payload["width"], payload["height"]) == ("4k", 3840, 2160)
    assert payload["persisted"] is True
    assert payload["changed"] is True
    assert payload["restarted"] is True
    assert payload["observed"] is True
    assert supervisor.argv is not None
    assert supervisor.argv[supervisor.argv.index("--resolution") + 1] == "3840x2160"
    assert json.loads(cfg.resolution_file.read_text())["mode"] == "4k"


def test_post_at_the_current_mode_does_not_restart(tmp_path):
    ctl, _, supervisor, _ = controller(tmp_path, width=1920, height=1080)
    payload = ctl.apply("hd")
    assert payload["changed"] is False
    assert payload["restarted"] is False
    assert supervisor.restart_calls == 0


def test_post_unknown_mode_fails_before_any_side_effect(tmp_path):
    ctl, cfg, supervisor, _ = controller(tmp_path)
    with pytest.raises(resolution.UnknownMode) as exc:
        ctl.apply("8k")
    assert "hd" in str(exc.value) and "4k" in str(exc.value)
    assert supervisor.restart_calls == 0
    assert not cfg.resolution_file.exists()


def test_post_reports_persisted_false_when_the_file_cannot_be_written(tmp_path):
    # A state_dir that is actually a file: mkdir fails, the switch still runs.
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("")
    cfg = Config(data_dir=tmp_path, state_dir=blocker)
    ustreamer = FakeUstreamer()

    def switched():
        ustreamer.width, ustreamer.height = 3840, 2160

    supervisor = StubSupervisor(ustreamer)
    supervisor.on_restart = switched
    ctl = resolution.ResolutionController(
        cfg, supervisor, state_reader=ustreamer.state, verify_timeout_s=0.0
    )
    payload = ctl.apply("4k")
    assert payload["persisted"] is False
    assert payload["observed"] is True, "the live switch worked even though it will not stick"


def test_post_raises_when_ustreamer_does_not_start(tmp_path):
    ctl, cfg, supervisor, _ = controller(tmp_path, start_ok=False)
    with pytest.raises(resolution.ResolutionSwitchError) as exc:
        ctl.apply("4k")
    assert exc.value.payload["observed"] is False
    assert exc.value.payload["restarted"] is True
    assert json.loads(cfg.resolution_file.read_text())["mode"] == "4k", "the choice was still recorded"


def test_post_raises_when_ustreamer_comes_back_at_the_wrong_size(tmp_path):
    ctl, _, _, _ = controller(tmp_path)  # restart leaves the fake at 1080p
    with pytest.raises(resolution.ResolutionSwitchError) as exc:
        ctl.apply("4k")
    assert "1920x1080" in str(exc.value)
    assert exc.value.payload["observed"] is False
    assert exc.value.payload["online"] is True


def test_concurrent_switches_do_not_interleave(tmp_path):
    ctl, _, supervisor, ustreamer = controller(tmp_path, verify_timeout_s=5.0)
    active = 0
    peak = 0
    guard = threading.Lock()

    def switched():
        nonlocal active, peak
        with guard:
            active += 1
            peak = max(peak, active)
        with guard:
            ustreamer.width, ustreamer.height = 3840, 2160
            active -= 1

    supervisor.on_restart = switched
    errors: list[Exception] = []

    def run(mode):
        try:
            ctl.apply(mode)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(mode,)) for mode in ("4k", "4k")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors
    assert peak == 1, "a second POST must wait for the first switch to finish"


# -- startup ---------------------------------------------------------------


def test_load_resolution_prefers_the_persisted_choice(tmp_path):
    cfg = Config(data_dir=tmp_path, state_dir=tmp_path / "state")
    assert resolution.load_resolution(cfg) == "1920x1080"
    resolution.write_state_file(cfg, "4k")
    assert resolution.load_resolution(cfg) == "3840x2160"


def test_load_resolution_ignores_an_unreadable_file(tmp_path):
    cfg = Config(data_dir=tmp_path, state_dir=tmp_path / "state")
    cfg.resolution_file.parent.mkdir(parents=True)
    cfg.resolution_file.write_text("{not json")
    assert resolution.load_resolution(cfg) == "1920x1080"


def test_state_file_rejects_an_unknown_mode(tmp_path):
    cfg = Config(data_dir=tmp_path, state_dir=tmp_path / "state")
    cfg.resolution_file.parent.mkdir(parents=True)
    cfg.resolution_file.write_text('{"mode": "8k"}')
    assert resolution.persisted_mode(cfg) is None
    assert resolution.load_resolution(cfg) == "1920x1080"


# -- HTTP shape ------------------------------------------------------------


@pytest.fixture
def serve(tmp_path):
    servers: list[ThreadingHTTPServer] = []

    def start(controller):
        deps = Deps(
            Config(data_dir=tmp_path, state_dir=tmp_path / "state"),
            StubSupervisor(FakeUstreamer()),
            health_snapshot=lambda: {"camera_present": True},
            resolution_controller=controller,
        )
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(deps))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        servers.append(httpd)
        return f"http://127.0.0.1:{httpd.server_address[1]}"

    yield start
    for httpd in servers:
        httpd.shutdown()
        httpd.server_close()


def _get(url: str):
    with urllib.request.urlopen(url, timeout=5) as response:
        return response.status, json.loads(response.read())


def _post(url: str, payload: object):
    request = urllib.request.Request(
        url, method="POST", data=json.dumps(payload).encode(), headers={"content-type": "application/json"}
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        return response.status, json.loads(response.read())


def test_http_get_resolution_has_the_contract_keys(serve, tmp_path):
    ctl, _, _, _ = controller(tmp_path)
    base = serve(ctl)
    status, payload = _get(base + "/resolution")
    assert status == 200
    assert {"mode", "width", "height", "persisted"} <= payload.keys()


def test_http_post_resolution_returns_the_switch_result(serve, tmp_path):
    ctl, _, supervisor, ustreamer = controller(tmp_path)

    def switched():
        ustreamer.width, ustreamer.height = 3840, 2160

    supervisor.on_restart = switched
    base = serve(ctl)
    status, payload = _post(base + "/resolution", {"mode": "4k"})
    assert status == 200
    assert (payload["mode"], payload["width"], payload["height"]) == ("4k", 3840, 2160)
    assert payload["changed"] is True and payload["restarted"] is True


def test_http_post_unknown_mode_is_400_detail(serve, tmp_path):
    ctl, _, _, _ = controller(tmp_path)
    base = serve(ctl)
    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(base + "/resolution", {"mode": "8k"})
    assert exc.value.code == 400
    assert "detail" in json.loads(exc.value.read())


def test_http_post_without_a_mode_is_400_detail(serve, tmp_path):
    ctl, _, _, _ = controller(tmp_path)
    base = serve(ctl)
    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(base + "/resolution", {"resolution": "4k"})
    assert exc.value.code == 400
    assert "detail" in json.loads(exc.value.read())


def test_http_post_failed_switch_is_503_and_says_what_ustreamer_is_doing(serve, tmp_path):
    ctl, _, _, _ = controller(tmp_path)
    base = serve(ctl)
    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(base + "/resolution", {"mode": "4k"})
    assert exc.value.code == 503
    body = json.loads(exc.value.read())
    assert "detail" in body
    assert body["ustreamer"]["running"] is True
    assert body["observed"] is False

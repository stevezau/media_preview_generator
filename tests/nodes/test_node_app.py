"""The node's Flask app: auth, the protocol header, the node routes, roles and the Plex database hook."""

from __future__ import annotations

import errno
import json
import os
import subprocess
import sys
import threading
import time
import types
from datetime import datetime
from unittest.mock import ANY

import pytest

import media_preview_generator.nodes.server as server_package
from media_preview_generator import __version__
from media_preview_generator.nodes import protocol
from media_preview_generator.nodes.server import app as node_app
from tests.helpers.waiting import wait_for

KEY = "test-key-0123456789abcdef0123456789"  # as long as the keys a node makes
HEADERS = {"Authorization": f"Bearer {KEY}", protocol.PROTOCOL_HEADER: "1"}


pytestmark = pytest.mark.usefixtures("clean_node_env")


@pytest.fixture
def make_app():
    made = []

    def make(**kwargs):
        kwargs.setdefault("key", KEY)
        kwargs.setdefault("ops", {})
        app = node_app.create_node_app(**kwargs)
        made.append(app)
        return app

    yield make
    for app in made:
        app.extensions[node_app.EXTENSION].close()


@pytest.fixture
def media(tmp_path):
    root = tmp_path / "media"
    root.mkdir()
    (root / "a.mkv").write_bytes(b"x" * 10)
    return root


def _wait_done(client, task_id: str) -> dict:
    def finished() -> dict | None:
        body = client.get(f"/v1/tasks/{task_id}", headers=HEADERS).get_json()
        return body if body["status"] != protocol.STATUS_RUNNING else None

    return wait_for(finished, what="the task to finish")


def _fake_plex_db(
    monkeypatch, *, calls: list | None = None, agent_block: dict | None = None, info_block: dict | None = None
) -> None:
    """Stand a fake Plex database role in for the real module. ``calls`` collects what it was registered with."""
    fake = types.ModuleType("media_preview_generator.nodes.server.plex_db")
    role = types.SimpleNamespace(agent_block=lambda: agent_block or {}, info_block=lambda: info_block)

    def register_plex_db(app, **kwargs):
        if calls is not None:
            calls.append(kwargs)
        return role

    fake.register_plex_db = register_plex_db
    monkeypatch.setitem(sys.modules, fake.__name__, fake)
    # `from . import plex_db` reads the package attribute first once the real module has been imported.
    monkeypatch.setattr(server_package, "plex_db", fake, raising=False)
    monkeypatch.setenv("PLEX_CONFIG_DIR", "/plex")


class TestAuth:
    def test_health_needs_no_key(self, make_app):
        response = make_app().test_client().get("/v1/health")

        assert response.status_code == 200
        body = response.get_json()
        assert body["ok"] is True
        assert body["node"]["version"] == __version__
        assert body["node"]["protocols"] == [1] and body["node"]["roles"] == ["worker"]
        assert "agent" not in body

    @pytest.mark.parametrize(("sha", "build"), [("ABCDEF0123456789", "abcdef0123456789"), ("unknown", ""), ("", "")])
    def test_the_node_block_carries_the_images_commit(self, make_app, monkeypatch, sha, build):
        monkeypatch.setenv("GIT_SHA", sha)

        assert make_app().test_client().get("/v1/health").get_json()["node"]["build"] == build

    @pytest.mark.parametrize(
        "headers",
        [
            {protocol.PROTOCOL_HEADER: "1"},
            {"Authorization": "Bearer wrong", protocol.PROTOCOL_HEADER: "1"},
            {"Authorization": KEY, protocol.PROTOCOL_HEADER: "1"},
            {"Authorization": "Bearer ", protocol.PROTOCOL_HEADER: "1"},
        ],
    )
    def test_missing_or_wrong_key_is_401(self, make_app, headers):
        response = make_app().test_client().get("/v1/info", headers=headers)

        assert response.status_code == 401
        assert response.get_json()["error"] == {"kind": protocol.KIND_AUTH}

    def test_non_ascii_key_is_401_not_500(self, make_app):
        headers = {"Authorization": "Bearer clé".encode().decode("latin-1"), protocol.PROTOCOL_HEADER: "1"}

        assert make_app().test_client().get("/v1/info", headers=headers).status_code == 401

    @pytest.mark.parametrize("route", ["/v1/info", "/v1/log", "/v1/tasks/x", "/v1/tasks/x/artifact"])
    def test_every_other_get_route_needs_the_key(self, make_app, route):
        assert make_app().test_client().get(route).status_code == 401

    @pytest.mark.parametrize(
        "route",
        ["/v1/gpus/rescan", "/v1/access-check", "/v1/tasks", "/v1/tasks/x/cancel", "/v1/tasks/x/pause",
         "/v1/tasks/x/resume"],
    )  # fmt: skip
    def test_every_post_route_needs_the_key(self, make_app, route):
        assert make_app().test_client().post(route, json={}).status_code == 401

    def test_delete_needs_the_key(self, make_app):
        assert make_app().test_client().delete("/v1/tasks/x").status_code == 401

    def test_an_address_that_sent_too_many_wrong_keys_is_asked_to_wait_until_it_sends_the_right_one(self, make_app):
        from media_preview_generator.nodes.server import identity

        client = make_app().test_client()
        guesser, app_address = {"REMOTE_ADDR": "10.0.0.66"}, {"REMOTE_ADDR": "10.0.0.5"}
        wrong = {"Authorization": "Bearer wrong", protocol.PROTOCOL_HEADER: "1"}
        for _ in range(identity.WRONG_KEY_BURST):
            assert client.get("/v1/info", headers=wrong, environ_base=guesser).status_code == 401

        response = client.get("/v1/info", headers=wrong, environ_base=guesser)
        assert response.status_code == 429
        assert response.get_json()["error"] == {"kind": protocol.KIND_RATE_LIMITED}
        assert 1 <= int(response.headers["Retry-After"]) <= identity.WRONG_KEY_REFILL_S + 1
        # The app behind the same address (a proxy, a Docker that hides the callers' addresses) isn't cut off...
        assert client.get("/v1/info", headers=HEADERS, environ_base=guesser).status_code == 200
        # ...and neither is one at another address.
        assert client.get("/v1/info", headers=HEADERS, environ_base=app_address).status_code == 200


class TestProtocolHeader:
    @pytest.mark.parametrize("value", [None, "2", "one", "", "¹", "1" * 5000], ids=lambda v: repr(v)[:12])
    def test_missing_or_other_protocol_is_409(self, make_app, value):
        headers = {"Authorization": f"Bearer {KEY}"}
        if value is not None:
            headers[protocol.PROTOCOL_HEADER] = value

        response = make_app().test_client().get("/v1/info", headers=headers)

        assert response.status_code == 409
        assert response.get_json()["error"]["kind"] == protocol.KIND_PROTOCOL

    def test_auth_is_checked_before_protocol(self, make_app):
        assert make_app().test_client().get("/v1/info").status_code == 401


class TestInfo:
    def test_worker_block_is_json_safe_with_detection_mocked(self, make_app, monkeypatch):
        import media_preview_generator.gpu.detect as gpu_detect

        monkeypatch.setattr(
            gpu_detect,
            "detect_all_gpus",
            lambda: [
                ("NVIDIA", "cuda:0", {"name": "RTX 4090", "status": "ok", "vram": object()}),
                ("INTEL", "/dev/dri/renderD129", {"name": "Arc", "status": "failed", "error": OSError("no")}),
                ("APPLE", "videotoolbox", {"name": "M2"}),
            ],
        )

        client = make_app().test_client()

        # FFmpeg's version and each GPU's Vulkan check are read in the background and left out until they are.
        def complete_answer() -> dict | None:
            body = client.get("/v1/info", headers=HEADERS).get_json()
            worker = body["worker"]
            return body if "ffmpeg" in worker and all("vulkan" in gpu for gpu in worker["gpus"]) else None

        body = wait_for(complete_answer, what="the node's background checks")

        json.dumps(body)
        assert body["platform"]["python"] and body["platform"]["os"] and "arch" in body["platform"]
        worker = body["worker"]
        assert worker["gpus"] == [
            {"type": "NVIDIA", "device": "cuda:0", "name": "RTX 4090", "status": "ok", "error": None, "vulkan": None},
            {
                "type": "INTEL",
                "device": "/dev/dri/renderD129",
                "name": "Arc",
                "status": "failed",
                "error": "no",
                "vulkan": None,
            },
            {"type": "APPLE", "device": "videotoolbox", "name": "M2", "status": "ok", "error": None, "vulkan": None},
        ]
        assert worker["cpu"]["cores"] >= 1
        assert set(worker["cpu"]) == {"cores", "load1", "ram_total", "ram_available"}
        assert worker["temp"]["path"] == os.environ["NODE_TEMP_DIR"] and worker["temp"]["free_bytes"] > 0
        assert worker["busy"] == 0
        assert worker["ffmpeg"] == {"path": "/usr/bin/ffmpeg", "version": "ffmpeg version 7.1"}
        assert worker["gpu_error"] is None
        assert "plex_db" not in body

    def test_info_still_answers_when_gpu_detection_raises(self, make_app, monkeypatch):
        import media_preview_generator.gpu.detect as gpu_detect

        def detect():
            raise OSError("vulkaninfo: device lost")

        monkeypatch.setattr(gpu_detect, "detect_all_gpus", detect)

        response = make_app().test_client().get("/v1/info", headers=HEADERS)

        assert response.status_code == 200
        worker = response.get_json()["worker"]
        assert worker["gpus"] == [] and worker["gpu_error"] == "OSError: vulkaninfo: device lost"
        assert worker["cpu"]["cores"] >= 1

    def test_rescan_runs_detection_again(self, make_app, monkeypatch):
        import media_preview_generator.gpu.detect as gpu_detect

        found = [[]]
        monkeypatch.setattr(gpu_detect, "detect_all_gpus", lambda: found[0])
        client = make_app().test_client()
        client.get("/v1/info", headers=HEADERS)
        found[0] = [("NVIDIA", "cuda:0", {"name": "RTX"})]

        body = client.post("/v1/gpus/rescan", headers=HEADERS).get_json()

        assert [g["device"] for g in body["worker"]["gpus"]] == ["cuda:0"]


class TestAccessCheck:
    def test_results_and_nearby(self, make_app, media):
        st = os.stat(media / "a.mkv")
        body = {
            "mapping": [{"app_prefix": "/data", "node_prefix": str(media)}],
            "files": [
                {"path": "/data/a.mkv", "size": st.st_size, "mtime_ns": st.st_mtime_ns},
                {"path": "/data/b.mkv", "size": None, "mtime_ns": None},
                {"path": "/other/c.mkv"},
            ],
        }

        response = make_app().test_client().post("/v1/access-check", headers=HEADERS, json=body)

        answer = response.get_json()
        assert response.status_code == 200
        ok, missing, unmapped = answer["results"]
        assert ok == {"path": "/data/a.mkv", "ok": True, "node_path": os.path.realpath(media / "a.mkv"),
                      "kind": None, "message": ""}  # fmt: skip
        assert (missing["ok"], missing["kind"], missing["node_path"]) == (False, "missing", str(media / "b.mkv"))
        assert (unmapped["ok"], unmapped["kind"], unmapped["node_path"]) == (False, "unmapped", None)
        assert answer["nearby"] == {str(media): ["a.mkv"]}

    @pytest.mark.parametrize(
        "body",
        [
            {"mapping": "x", "files": []},
            {"mapping": [], "files": "x"},
            {"mapping": [], "files": [{"size": 1}]},
            {"mapping": [], "files": [{"path": "/a", "size": "big"}]},
            {"mapping": [], "files": [{"path": "/a"}] * 201},
        ],
    )
    def test_malformed_body_is_400(self, make_app, body):
        response = make_app().test_client().post("/v1/access-check", headers=HEADERS, json=body)

        assert response.status_code == 400
        assert response.get_json()["error"]["kind"] == protocol.KIND_REQUEST

    def test_body_that_isnt_an_object_is_400(self, make_app):
        response = make_app().test_client().post("/v1/access-check", headers=HEADERS, json=[1])

        assert response.status_code == 400


class FakeLink:
    """The link's side of the node's switch: what it was asked, and what it answers or raises."""

    def __init__(self, problem: str = "") -> None:
        self.enabled: bool | None = True
        self.asked: list[bool] = []
        self.problem = problem

    def status(self) -> dict:
        return dict(APP_STATUS)

    def set_enabled(self, enabled: bool) -> bool:
        from media_preview_generator.nodes.server.link_app import AppProblem

        self.asked.append(enabled)
        if self.problem:
            raise AppProblem(self.problem)
        return enabled


APP_STATUS = {"url": "http://app:8080", "state": "connected", "problem": ""}


def _linked(app, link: FakeLink):
    state = app.extensions[node_app.EXTENSION]
    state.link = link
    return state


class TestOwnMachine:
    """``/v1/status`` and ``/v1/pause``: what the person at the node's own machine asks."""

    @pytest.mark.parametrize("path", ["/v1/status", "/v1/pause"])
    def test_they_need_the_nodes_key(self, make_app, path):
        client = make_app().test_client()
        send = client.get if path == "/v1/status" else client.post

        assert send(path, headers={protocol.PROTOCOL_HEADER: "1"}).status_code == 401

    @pytest.mark.parametrize("linked", [False, True], ids=["by-address", "linked"])
    def test_status(self, make_app, linked):
        app = make_app()
        state = app.extensions[node_app.EXTENSION]
        if linked:
            _linked(app, FakeLink())

        body = app.test_client().get("/v1/status", headers=HEADERS).get_json()

        assert body.pop("node") == state.node_block
        assert body == {
            "ok": True,
            "name": state.identity.name,
            "version": __version__,
            "roles": ["worker"],
            "stopping": False,
            "running": [],
            "app": {**APP_STATUS, "paused": False} if linked else None,
            "asked_s": None,
        }

    @pytest.mark.parametrize(("enabled", "paused"), [(True, False), (False, True), (None, None)])
    def test_status_says_whether_the_app_paused_it(self, make_app, enabled, paused):
        app = make_app()
        link = FakeLink()
        link.enabled = enabled  # None until the app has said
        _linked(app, link)

        assert app.test_client().get("/v1/status", headers=HEADERS).get_json()["app"]["paused"] is paused

    def test_status_lists_the_tasks_that_run(self, make_app, media):
        release = threading.Event()

        def op(ctx, node_path, params):
            release.wait(10)
            return {}

        client = make_app(ops={"test.op": op}).test_client()
        spec = {"op": "test.op", "path": "/data/a.mkv", "size": 10, "mtime_ns": None,
                "mapping": [{"app_prefix": "/data", "node_prefix": str(media)}], "gpu": None, "params": {}}  # fmt: skip
        task_id = client.post("/v1/tasks", headers=HEADERS, json=spec).get_json()["id"]

        running = client.get("/v1/status", headers=HEADERS).get_json()["running"]
        release.set()
        _wait_done(client, task_id)

        assert running == [{"file": "a.mkv", "op": "test.op", "percent": 0.0}]

    def test_asked_s_counts_from_the_apps_last_request_not_from_this_machines(self, make_app, monkeypatch):
        now = [100.0]
        monkeypatch.setattr(node_app.time, "monotonic", lambda: now[0])
        app = make_app()
        _linked(app, FakeLink())
        client = app.test_client()

        def asked_s():
            return client.get("/v1/status", headers=HEADERS).get_json()["asked_s"]

        client.get("/v1/info", headers={protocol.PROTOCOL_HEADER: "1"})
        assert asked_s() is None
        client.get("/v1/info", headers=HEADERS)
        now[0] += 30
        client.post("/v1/pause", headers=HEADERS, json={"paused": True})

        assert asked_s() == 30.0

    @pytest.mark.parametrize("paused", [True, False])
    def test_pause_asks_the_app_and_answers_what_it_said(self, make_app, paused):
        app = make_app()
        link = FakeLink()
        _linked(app, link)

        response = app.test_client().post("/v1/pause", headers=HEADERS, json={"paused": paused})

        assert (response.status_code, response.get_json()["paused"]) == (200, paused)
        assert link.asked == [not paused]

    def test_pause_on_a_node_added_by_address_says_where_to_do_it(self, make_app):
        response = make_app().test_client().post("/v1/pause", headers=HEADERS, json={"paused": True})

        assert response.status_code == 409
        assert response.get_json()["error"] == {
            "kind": protocol.KIND_REQUEST,
            "message": "This node is added by its address. Pause it in the app, on the Nodes page.",
        }

    def test_pause_when_the_app_cant_be_asked(self, make_app):
        app = make_app()
        _linked(app, FakeLink("Can't reach http://app:8080 (connection refused)."))

        response = app.test_client().post("/v1/pause", headers=HEADERS, json={"paused": True})

        assert response.status_code == 502
        assert response.get_json()["error"]["message"] == "Can't reach http://app:8080 (connection refused)."

    @pytest.mark.parametrize("body", [{}, {"paused": "yes"}, {"paused": 1}, ["paused"]])
    def test_pause_takes_only_a_bool(self, make_app, body):
        app = make_app()
        link = FakeLink()
        _linked(app, link)

        response = app.test_client().post("/v1/pause", headers=HEADERS, json=body)

        assert response.status_code == 400 and link.asked == []

    @pytest.mark.parametrize(
        ("path", "refused"),
        [
            ("/v1/status", (403,)),
            ("/v1/pause", (403,)),
            # Spelt another way it is the same route, or none.
            ("/v1/st%61tus", (403, 404)),
            ("/v1/./pause", (403, 404)),
        ],
    )
    def test_neither_is_answered_over_a_link(self, make_app, path, refused):
        app = make_app()
        link = FakeLink()
        _linked(app, link)
        headers = {**HEADERS, protocol.LINK_HEADER: "1"}
        client = app.test_client()

        if "pause" in path:
            response = client.post(path, headers=headers, json={"paused": True})
        else:
            response = client.get(path, headers=headers)

        assert response.status_code in refused and link.asked == []
        assert "running" not in (response.get_json(silent=True) or {})


class TestTaskRoutes:
    def test_start_poll_artifact_delete(self, make_app, media):
        def op(ctx, node_path, params):
            path = os.path.join(ctx.temp_dir, "frames.tar")
            with open(path, "wb") as handle:
                handle.write(b"TAR!")
            ctx.set_artifact(path)
            return {"frames": 1}

        client = make_app(ops={"test.op": op}).test_client()
        spec = {"op": "test.op", "path": "/data/a.mkv", "size": 10, "mtime_ns": None,
                "mapping": [{"app_prefix": "/data", "node_prefix": str(media)}], "gpu": None, "params": {}}  # fmt: skip

        started = client.post("/v1/tasks", headers=HEADERS, json=spec)
        assert started.status_code == 202
        task_id = started.get_json()["id"]
        state = _wait_done(client, task_id)
        artifact = client.get(f"/v1/tasks/{task_id}/artifact", headers=HEADERS)
        deleted = client.delete(f"/v1/tasks/{task_id}", headers=HEADERS)
        after = client.get(f"/v1/tasks/{task_id}", headers=HEADERS)

        assert state["status"] == "done" and state["result"] == {"frames": 1} and state["node"]["roles"] == ["worker"]
        assert set(state) >= {"id", "op", "status", "progress", "log", "next_log", "result", "error", "seconds"}
        assert artifact.status_code == 200 and artifact.data == b"TAR!"
        assert deleted.status_code == 200 and deleted.get_json()["ok"] is True
        assert after.status_code == 404 and after.get_json()["error"]["kind"] == protocol.KIND_UNKNOWN_TASK

    def test_a_stopping_node_answers_503_to_a_start_and_says_it_is_stopping(self, make_app, media):
        # wsgi's stop cancels every task, then waits for their FFmpeg while the server still answers.
        runs: list[int] = []
        app = make_app(ops={"test.op": lambda *a: runs.append(1) or {}})
        client = app.test_client()
        assert client.get("/v1/health").get_json()["stopping"] is False
        assert client.get("/v1/info", headers=HEADERS).get_json()["stopping"] is False
        spec = {"op": "test.op", "path": "/data/a.mkv", "size": 10, "mtime_ns": None,
                "mapping": [{"app_prefix": "/data", "node_prefix": str(media)}], "gpu": None, "params": {}}  # fmt: skip

        app.extensions[node_app.EXTENSION].close()
        started = client.post("/v1/tasks", headers=HEADERS, json=spec)

        assert started.status_code == 503 and started.get_json()["error"]["kind"] == protocol.KIND_NODE_STOPPING
        assert runs == []
        assert client.get("/v1/health").get_json()["stopping"] is True
        assert client.get("/v1/info", headers=HEADERS).get_json()["stopping"] is True

    def test_a_repeated_start_with_the_same_client_id_answers_the_same_task(self, make_app, media):
        runs = []
        client = make_app(ops={"test.op": lambda *a: runs.append(1) or {}}).test_client()
        client_id = "fedcba9876543210fedcba9876543210"
        spec = {"op": "test.op", "path": "/data/a.mkv", "client_task_id": client_id,
                "mapping": [{"app_prefix": "/data", "node_prefix": str(media)}]}  # fmt: skip

        first = client.post("/v1/tasks", headers=HEADERS, json=spec)
        _wait_done(client, client_id)
        again = client.post("/v1/tasks", headers=HEADERS, json=spec)

        assert (first.status_code, first.get_json()["id"]) == (202, client_id)
        assert (again.status_code, again.get_json()["id"]) == (202, client_id)
        assert runs == [1]

    def test_a_start_after_its_delete_is_409_task_deleted(self, make_app, media):
        runs = []
        client = make_app(ops={"test.op": lambda *a: runs.append(1) or {}}).test_client()
        client_id = "fedcba9876543210fedcba9876543210"
        spec = {"op": "test.op", "path": "/data/a.mkv", "client_task_id": client_id,
                "mapping": [{"app_prefix": "/data", "node_prefix": str(media)}]}  # fmt: skip

        deleted = client.delete(f"/v1/tasks/{client_id}", headers=HEADERS)
        late = client.post("/v1/tasks", headers=HEADERS, json=spec)

        assert deleted.status_code == 404
        assert late.status_code == 409 and late.get_json()["error"]["kind"] == protocol.KIND_TASK_DELETED
        assert runs == []

    def test_no_artifact_is_404_request(self, make_app, media):
        client = make_app(ops={"test.op": lambda *a: {}}).test_client()
        spec = {"op": "test.op", "path": "/data/a.mkv", "mapping": [{"app_prefix": "/data", "node_prefix": str(media)}]}
        task_id = client.post("/v1/tasks", headers=HEADERS, json=spec).get_json()["id"]
        _wait_done(client, task_id)

        response = client.get(f"/v1/tasks/{task_id}/artifact", headers=HEADERS)

        assert response.status_code == 404 and response.get_json()["error"]["kind"] == protocol.KIND_REQUEST

    def test_a_full_temp_disk_is_400_with_the_cause_not_500(self, make_app, media, monkeypatch):
        import tempfile

        def full(*_args, **_kwargs):
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(tempfile, "mkdtemp", full)
        spec = {"op": "test.op", "path": "/data/a.mkv", "mapping": [{"app_prefix": "/data", "node_prefix": str(media)}]}

        response = make_app(ops={"test.op": lambda *a: {}}).test_client().post("/v1/tasks", headers=HEADERS, json=spec)

        # Below 500: the app reads any 5xx as a node that didn't answer, and would bounce the file instead.
        assert response.status_code == 400
        error = response.get_json()["error"]
        assert error["kind"] == protocol.KIND_FAILED and "is full (No space left on device)" in error["message"]

    def test_unknown_op_is_400(self, make_app):
        response = make_app().test_client().post("/v1/tasks", headers=HEADERS, json={"op": "x", "path": "/a"})

        assert response.status_code == 400 and response.get_json()["error"]["kind"] == protocol.KIND_REQUEST

    @pytest.mark.parametrize(
        ("method", "route"),
        [("get", ""), ("post", "/cancel"), ("post", "/pause"), ("post", "/resume"), ("get", "/artifact"),
         ("delete", "")],
    )  # fmt: skip
    def test_unknown_task_is_404_unknown_task(self, make_app, method, route):
        client = make_app().test_client()

        response = getattr(client, method)(f"/v1/tasks/nope{route}", headers=HEADERS)

        assert response.status_code == 404
        assert response.get_json()["error"]["kind"] == protocol.KIND_UNKNOWN_TASK

    # "²" is a digit to str.isdigit() but not to int(); int() refuses text of over 4,300 digits.
    @pytest.mark.parametrize("value", ["abc", "²", "9" * 5000, "--"], ids=lambda v: repr(v)[:12])
    def test_bad_log_from_is_400(self, make_app, value):
        response = make_app().test_client().get(f"/v1/tasks/x?log_from={value}", headers=HEADERS)

        assert response.status_code == 400
        assert response.get_json()["error"]["kind"] == protocol.KIND_REQUEST

    @pytest.mark.parametrize("route", [protocol.ROUTE_TASKS, protocol.ROUTE_ACCESS_CHECK])
    def test_a_deeply_nested_body_is_400(self, make_app, route):
        deep = "[" * 100_000 + "]" * 100_000
        response = (
            make_app().test_client().post(route, headers={**HEADERS, "Content-Type": "application/json"}, data=deep)
        )

        assert response.status_code == 400
        assert response.get_json()["error"]["kind"] == protocol.KIND_REQUEST

    def test_body_over_2_mb_is_refused(self, make_app):
        response = (
            make_app()
            .test_client()
            .post("/v1/tasks", headers={**HEADERS, "Content-Type": "application/json"}, data=b" " * (3 * 1024 * 1024))
        )

        assert response.status_code == 413
        assert response.get_json()["error"]["kind"] == protocol.KIND_REQUEST


class TestLogRoute:
    def test_returns_the_last_lines(self, make_app):
        from loguru import logger

        client = make_app().test_client()
        before = time.time()
        for n in range(5):
            logger.info("node line {}", n)

        body = client.get("/v1/log?lines=2", headers=HEADERS).get_json()

        assert [line["message"] for line in body["lines"]] == ["node line 3", "node line 4"]
        line = body["lines"][0]
        assert set(line) == {"time", "ts", "level", "message"}
        # ``ts`` is the instant with no zone to misread; ``time`` keeps the node's offset, and both are the same moment.
        assert before - 1 <= line["ts"] <= time.time() + 1
        assert abs(datetime.fromisoformat(line["time"]).timestamp() - line["ts"]) < 1

    @pytest.mark.parametrize("value", ["x", "²", "9" * 5000], ids=lambda v: repr(v)[:12])
    def test_bad_lines_is_400(self, make_app, value):
        assert make_app().test_client().get(f"/v1/log?lines={value}", headers=HEADERS).status_code == 400


class TestRoles:
    def test_node_roles_env(self, make_app, monkeypatch):
        monkeypatch.setenv("NODE_ROLES", "worker, worker")

        body = make_app().test_client().get("/v1/health").get_json()

        assert body["node"]["roles"] == ["worker"]

    @pytest.mark.parametrize("value", ["gpu", "worker,plexdb"])
    def test_unknown_role_refuses_to_start(self, make_app, monkeypatch, value):
        monkeypatch.setenv("NODE_ROLES", value)

        with pytest.raises(SystemExit, match="unknown role"):
            make_app()

    def test_empty_roles_list_refuses_to_start(self, make_app):
        with pytest.raises(SystemExit):
            make_app(roles=[])

    @pytest.mark.parametrize("value", ["worker", "plex_db,worker"])
    def test_the_plex_database_image_refuses_the_worker_role(self, make_app, monkeypatch, value):
        # The slim image sets NODE_IMAGE_ROLES: it has no FFmpeg, so a worker there would fail every file it got.
        monkeypatch.setenv("NODE_IMAGE_ROLES", "plex_db")
        monkeypatch.setenv("NODE_ROLES", value)

        with pytest.raises(SystemExit, match="only has the Plex database role; use the main image"):
            make_app(ops=None)

    def test_plex_db_without_plex_config_dir_refuses_to_start(self, make_app):
        with pytest.raises(SystemExit, match="PLEX_CONFIG_DIR"):
            make_app(roles=["plex_db"])

    def test_plex_db_role_registers_and_carries_the_agent_block(self, make_app, monkeypatch, tmp_path):
        calls: list = []
        _fake_plex_db(
            monkeypatch,
            calls=calls,
            agent_block={"version": "1.1.2", "protocols": [1], "capabilities": []},
            info_block={"config_dir": "/plex", "db_present": True, "machine_identifier": "abc"},
        )

        client = make_app(roles=["plex_db"]).test_client()
        health = client.get("/v1/health").get_json()
        body = client.get("/v1/info", headers=HEADERS).get_json()

        # Its own id too: the role refuses a request naming another node's.
        assert calls == [{"plex_config_dir": "/plex", "key": KEY, "node_uid": body["node"]["id"], "on_asked": ANY}]
        assert health["agent"]["version"] == "1.1.2" and health["node"]["roles"] == ["plex_db"]
        assert body["plex_db"] == {"config_dir": "/plex", "db_present": True, "machine_identifier": "abc"}
        assert "worker" not in body

    def test_plex_db_only_node_has_no_worker_routes_to_run(self, make_app, monkeypatch):
        _fake_plex_db(monkeypatch)
        client = make_app(roles=["plex_db"]).test_client()

        assert client.post("/v1/gpus/rescan", headers=HEADERS).status_code == 400
        assert client.post("/v1/tasks", headers=HEADERS, json={"op": "preview.frames", "path": "/a"}).status_code == 400

    def test_plex_db_only_node_lists_no_folders(self, make_app, monkeypatch, tmp_path):
        _fake_plex_db(monkeypatch)
        private = tmp_path / "Users" / "steve" / "Documents"
        private.mkdir(parents=True)
        (private / "passwords.kdbx").write_bytes(b"secret")
        body = {
            "mapping": [{"app_prefix": "/x", "node_prefix": str(tmp_path)}],
            "files": [{"path": "/x/Users/steve/Documents/nope/a.mkv"}],
        }

        response = make_app(roles=["plex_db"]).test_client().post("/v1/access-check", headers=HEADERS, json=body)

        assert response.status_code == 400
        answer = response.get_json()
        assert answer["error"]["kind"] == protocol.KIND_REQUEST and "nearby" not in answer
        assert "passwords" not in response.get_data(as_text=True)

    def test_plex_db_only_node_loads_no_worker_modules(self, tmp_path):
        script = f"""
import sys, types
fake = types.ModuleType("media_preview_generator.nodes.server.plex_db")
fake.register_plex_db = lambda app, **kwargs: None
fake.agent_block = lambda: {{}}
sys.modules[fake.__name__] = fake
from media_preview_generator.nodes.server.app import create_node_app
create_node_app(config_dir={str(tmp_path)!r}, roles=["plex_db"], key="k")
heavy = [m for m in ("numpy", "requests", "media_preview_generator.gpu.detect",
                     "media_preview_generator.nodes.server.info", "media_preview_generator.config") if m in sys.modules]
print(heavy)
"""
        env = {**os.environ, "PLEX_CONFIG_DIR": "/plex", "NODE_TEMP_DIR": str(tmp_path / "t")}

        done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, env=env, timeout=60)

        assert done.returncode == 0, done.stderr
        assert done.stdout.strip().splitlines()[-1] == "[]"

    def test_worker_node_loads_the_ops_code_before_two_tasks_can_race_to_import_it(self, tmp_path):
        # Two first tasks importing it at once deadlocked on its circular imports and one failed.
        script = f"""
import ast, importlib.util, sys, threading
from media_preview_generator.nodes.server import ops
from media_preview_generator.nodes.server.app import create_node_app
create_node_app(config_dir={str(tmp_path)!r}, roles=["worker"], key="k")
def is_module(name):
    try:
        return importlib.util.find_spec(name) is not None
    except ModuleNotFoundError:  # a name inside a module, not a submodule
        return False
# Every module an op imports inside its function body, read from ops.py itself so a new op or import is covered.
wanted = set()
for fn in ast.parse(open(ops.__file__).read()).body:
    if isinstance(fn, ast.FunctionDef):
        for node in ast.walk(fn):
            if isinstance(node, ast.ImportFrom) and node.level:
                module = importlib.util.resolve_name("." * node.level + (node.module or ""), ops.__package__)
                wanted.add(module)
                wanted.update(f"{{module}}.{{a.name}}" for a in node.names if is_module(f"{{module}}.{{a.name}}"))
missing = sorted(m for m in wanted if m not in sys.modules)
errors = []
start = threading.Barrier(2)
def task(module):
    start.wait()
    try:
        __import__(module)
    except Exception as exc:
        errors.append(repr(exc))
threads = [threading.Thread(target=task, args=(m,)) for m in ("media_preview_generator.processing.generator",
                                                            "media_preview_generator.markers.credits.frames")]
for t in threads: t.start()
for t in threads: t.join()
print(len(wanted) > 10, missing, errors)
"""
        env = {**os.environ, "NODE_TEMP_DIR": str(tmp_path / "t")}

        done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, env=env, timeout=60)

        assert done.returncode == 0, done.stderr
        assert done.stdout.strip().splitlines()[-1] == "True [] []"


def _no_system_temp(monkeypatch) -> None:
    import tempfile

    def none() -> str:
        # What `docker run --read-only` without a tmpfs at /tmp gets.
        raise FileNotFoundError(2, "No usable temporary directory found in ['/tmp', '/var/tmp', '/usr/tmp']")

    monkeypatch.delenv("NODE_TEMP_DIR", raising=False)
    monkeypatch.setattr(tempfile, "gettempdir", none)


class TestTempFolderAtStart:
    def test_a_worker_node_whose_temp_folder_cant_be_made_refuses_to_start(self, make_app, monkeypatch, tmp_path):
        blocker = tmp_path / "a-file"
        blocker.write_text("x")
        monkeypatch.setenv("NODE_TEMP_DIR", str(blocker / "node-tmp"))

        with pytest.raises(SystemExit, match=r"NODE_TEMP_DIR \(.*\) can't be made \(Not a directory\)"):
            make_app(roles=["worker"])
        # Refused before its identity: the one-time notice of a new key is still to come at the start that works.
        assert not (tmp_path / "config" / "node.json").exists()

    def test_a_worker_node_without_a_writable_system_temp_folder_refuses_to_start(self, make_app, monkeypatch):
        _no_system_temp(monkeypatch)

        with pytest.raises(SystemExit, match="no temp folder it can write to .* Set NODE_TEMP_DIR"):
            make_app(roles=["worker"])

    def test_a_plex_database_node_needs_no_temp_folder(self, make_app, monkeypatch):
        _fake_plex_db(monkeypatch)
        _no_system_temp(monkeypatch)

        client = make_app(roles=["plex_db"]).test_client()

        assert client.get("/v1/health").status_code == 200
        response = client.post("/v1/tasks", headers=HEADERS, json={"op": "preview.frames", "path": "/a"})
        assert response.status_code == 400 and response.get_json()["error"]["kind"] == protocol.KIND_REQUEST


class TestSecretFiles:
    def test_a_key_in_the_file_file_node_key_names_is_the_key_the_node_expects(self, make_app, monkeypatch, tmp_path):
        # linuxserver's FILE__ convention for Docker secrets was ignored: the node made a key of its own and every
        # request from the app was refused.
        secret = tmp_path / "node_key"
        secret.write_text("a-key-from-a-docker-secret\n")
        monkeypatch.setenv("NODE_KEY", "")  # so monkeypatch takes back the value the node sets
        monkeypatch.setenv("FILE__NODE_KEY", str(secret))

        client = make_app(key=None).test_client()

        allowed = {"Authorization": "Bearer a-key-from-a-docker-secret", protocol.PROTOCOL_HEADER: "1"}
        assert client.get("/v1/log", headers=allowed).status_code == 200
        assert client.get("/v1/log", headers=HEADERS).status_code == 401

    def test_any_setting_can_come_from_a_file(self, make_app, monkeypatch, tmp_path):
        secret = tmp_path / "name"
        secret.write_text("gpu-box\n")
        monkeypatch.setenv("NODE_NAME", "")
        monkeypatch.setenv("FILE__NODE_NAME", str(secret))

        assert make_app().test_client().get("/v1/health").get_json()["node"]["name"] == "gpu-box"

    def test_a_file_the_node_cant_read_refuses_to_start(self, make_app, monkeypatch, tmp_path):
        monkeypatch.setenv("FILE__NODE_KEY", str(tmp_path / "missing"))

        with pytest.raises(SystemExit, match=r"FILE__NODE_KEY names a file the node can't read \(No such"):
            make_app(key=None)

    def test_a_secret_the_plex_database_image_cant_read_names_its_user_setting_not_puid(
        self, make_app, monkeypatch, tmp_path
    ):
        # That image runs as a fixed user and ignores PUID/PGID; only compose's user: or docker run's --user moves it.
        monkeypatch.setenv("NODE_IMAGE_ROLES", "plex_db")
        monkeypatch.setenv("NODE_ROLES", "plex_db")
        monkeypatch.setenv("FILE__NODE_KEY", str(tmp_path / "missing"))

        with pytest.raises(SystemExit) as refused:
            make_app(key=None)
        assert "`--user` with docker run" in str(refused.value) and "PUID" not in str(refused.value)

    @pytest.mark.parametrize("content", ["", "\n", "   \r\n"], ids=["empty", "newline", "blank"])
    def test_an_empty_file_refuses_to_start(self, make_app, monkeypatch, tmp_path, content):
        # NODE_KEY came out blank, which the node skips for node.json's key without a word: the app's every request
        # was then refused.
        secret = tmp_path / "node_key"
        secret.write_text(content)
        monkeypatch.setenv("NODE_KEY", "")  # so monkeypatch takes back the value the node would set
        monkeypatch.setenv("FILE__NODE_KEY", str(secret))

        with pytest.raises(SystemExit, match=r"FILE__NODE_KEY names .*node_key, which is empty\. Put NODE_KEY in"):
            make_app(key=None)

    def test_a_key_file_saved_by_notepad_gives_the_key_itself(self, make_app, monkeypatch, tmp_path):
        # Notepad starts a UTF-8 file with a byte-order mark and ends a line with CRLF; a trailing space is a slip.
        secret = tmp_path / "node_key"
        secret.write_bytes("\ufeff a-key-from-notepad \r\n".encode())
        monkeypatch.setenv("NODE_KEY", "")
        monkeypatch.setenv("FILE__NODE_KEY", str(secret))

        client = make_app(key=None).test_client()

        allowed = {"Authorization": "Bearer a-key-from-notepad", protocol.PROTOCOL_HEADER: "1"}
        assert client.get("/v1/log", headers=allowed).status_code == 200

    def test_a_key_put_in_file_node_key_itself_is_never_printed(self, make_app, monkeypatch):
        # The obvious slip (the key where the path of a file holding it belongs) put the key in the refusal, which
        # the node logs to docker logs and its app.log.
        key = "9f2c1d7e5a3b48c6a0e1f4d2b7c9e8a1"
        monkeypatch.setenv("FILE__NODE_KEY", key)

        with pytest.raises(SystemExit) as refused:
            make_app(key=None)

        assert "FILE__NODE_KEY" in str(refused.value) and "set NODE_KEY to the value itself" in str(refused.value)
        assert key not in str(refused.value)
        assert refused.value.__cause__ is None and refused.value.__suppress_context__


COMMIT = "a" * 40
UPDATE = {"version": "9.9.10", "commit": COMMIT}


class FakeUpdate:
    """Stands in for ``SelfUpdate`` behind the route; ``raises`` is what ``start`` does instead."""

    def __init__(self, raises: Exception | None = None):
        self.raises = raises
        self.started: list = []
        self.state = {"state": "", "version": "", "message": ""}

    def block(self) -> dict:
        return self.state

    def start(self, version, commit) -> None:
        if self.raises is not None:
            raise self.raises
        self.started.append((version, commit))
        self.state = {"state": "waiting", "version": version, "message": ""}


def _linked_mac(monkeypatch, *, installer: str = "macos", platform: str = "darwin") -> None:
    monkeypatch.setenv("APP_URL", "http://app:8080")
    monkeypatch.setenv("NODE_CODE", "K7QF-29XM")
    monkeypatch.setenv("NODE_INSTALLER", installer)
    monkeypatch.setattr(node_app.sys, "platform", platform)


class TestSelfUpdateOffered:
    def test_a_mac_worker_that_calls_the_app_and_came_from_the_installer_has_it(self, make_app, monkeypatch, tmp_path):
        _linked_mac(monkeypatch)
        monkeypatch.setenv("GIT_SHA", COMMIT)

        app = make_app(config_dir=str(tmp_path / "config"))

        update = app.extensions[node_app.EXTENSION].self_update
        assert update._folder == str(tmp_path / "config" / "update")
        assert (update._version, update._build) == (__version__, COMMIT)
        info = app.test_client().get("/v1/info", headers=HEADERS).get_json()
        assert info["update"] == {"state": "", "version": "", "message": ""}

    @pytest.mark.parametrize(
        ("installer", "platform", "linked"),
        [("", "darwin", True), ("docker", "darwin", True), ("macos", "linux", True), ("macos", "win32", True),
         ("macos", "darwin", False)],
    )  # fmt: skip
    def test_any_other_node_has_neither_the_block_nor_the_route(
        self, make_app, monkeypatch, installer, platform, linked
    ):
        _linked_mac(monkeypatch, installer=installer, platform=platform)
        if not linked:
            monkeypatch.delenv("APP_URL")
        client = make_app().test_client()

        assert "update" not in client.get("/v1/info", headers=HEADERS).get_json()
        response = client.post("/v1/update", headers=HEADERS, json=UPDATE)

        assert response.status_code == 400
        assert response.get_json()["error"] == {
            "kind": protocol.KIND_REQUEST,
            "message": "This node can't update itself",
        }


class TestUpdateRoute:
    def _client(self, make_app, update):
        app = make_app()
        app.extensions[node_app.EXTENSION].self_update = update
        return app.test_client()

    def test_an_accepted_update_answers_202_with_its_block(self, make_app):
        update = FakeUpdate()
        client = self._client(make_app, update)

        response = client.post("/v1/update", headers=HEADERS, json=UPDATE)

        assert response.status_code == 202
        body = response.get_json()
        assert body["ok"] is True and body["node"]["version"] == __version__
        assert body["update"] == {"state": "waiting", "version": "9.9.10", "message": ""}
        assert update.started == [("9.9.10", COMMIT)]

    def test_it_needs_the_key(self, make_app):
        update = FakeUpdate()
        client = self._client(make_app, update)

        assert client.post("/v1/update", json=UPDATE).status_code == 401
        assert update.started == []

    @pytest.mark.parametrize("asked", [str(protocol.NODE_PROTOCOL + 1), ""])
    def test_an_app_of_another_protocol_can_ask_and_follow_it(self, make_app, asked):
        update = FakeUpdate()
        client = self._client(make_app, update)
        headers = {**HEADERS, protocol.PROTOCOL_HEADER: asked}

        assert client.post("/v1/update", headers=headers, json=UPDATE).status_code == 202
        assert update.started == [("9.9.10", COMMIT)]

        refused = client.get("/v1/info", headers=headers)
        assert refused.status_code == 409
        assert refused.get_json()["error"]["kind"] == protocol.KIND_PROTOCOL
        assert refused.get_json()["update"] == {"state": "waiting", "version": "9.9.10", "message": ""}

    def test_a_node_that_cant_update_itself_refuses_another_protocol_without_the_block(self, make_app):
        headers = {**HEADERS, protocol.PROTOCOL_HEADER: str(protocol.NODE_PROTOCOL + 1)}
        refused = make_app().test_client().get("/v1/info", headers=headers)
        assert refused.status_code == 409 and "update" not in refused.get_json()

    def test_a_running_update_is_409_with_its_block(self, make_app):
        from media_preview_generator.nodes.server.self_update import UpdateRunning

        update = FakeUpdate(UpdateRunning("This node is already updating."))
        update.state = {"state": "installing", "version": "9.9.10", "message": ""}

        response = self._client(make_app, update).post("/v1/update", headers=HEADERS, json=UPDATE)

        assert response.status_code == 409
        body = response.get_json()
        assert body["error"] == {"kind": protocol.KIND_FAILED, "message": "This node is already updating."}
        assert body["ok"] is False and body["update"] == update.state

    @pytest.mark.parametrize("raw", ["[]", "not json", '"x"'])
    def test_a_body_that_isnt_an_object_is_400(self, make_app, raw):
        update = FakeUpdate()

        response = self._client(make_app, update).post(
            "/v1/update", headers=HEADERS, data=raw, content_type="application/json"
        )

        assert response.status_code == 400 and update.started == []

    def test_a_bad_value_is_400_saying_which(self, make_app, tmp_path):
        from media_preview_generator.nodes.server.self_update import SelfUpdate

        update = SelfUpdate(str(tmp_path / "update"), lambda: 0, "9.9.9", "")

        response = self._client(make_app, update).post("/v1/update", headers=HEADERS, json={**UPDATE, "commit": "main"})

        assert response.status_code == 400
        assert response.get_json()["error"]["kind"] == protocol.KIND_REQUEST
        assert "commit" in response.get_json()["error"]["message"]

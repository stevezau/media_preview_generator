"""The real app and a real worker node over a link, with only a TCP relay between them (``link_relay``)."""

from __future__ import annotations

import gc
import os
import shutil
import tarfile
import threading
from concurrent.futures import Future, ThreadPoolExecutor

import pytest

from media_preview_generator.nodes import executor, protocol
from media_preview_generator.nodes.link import pairing, wire
from media_preview_generator.nodes.link.hub import get_links, set_links
from media_preview_generator.nodes.registry import STATE_READY, client_for, get_registry, set_registry
from media_preview_generator.nodes.server import app as node_app
from media_preview_generator.nodes.server import wsgi
from media_preview_generator.nodes.server.identity import load_link
from media_preview_generator.nodes.server.link import LinkRunner
from media_preview_generator.nodes.server.link_app import Timing
from media_preview_generator.nodes.settings import find_node, is_linked
from media_preview_generator.web.app import create_app
from media_preview_generator.web.settings_manager import get_settings_manager
from tests.helpers.app_state import reset_app_state
from tests.helpers.waiting import wait_for

from .link_relay import Relay
from .node_http import direct_session, serve_app

FRAMES_BYTES = 5 * 1024 * 1024
WAIT_S = 20.0
TIMING = Timing(retry_delays_s=(0.1, 0.2, 0.5), refused_retry_s=0.5, piece_retry_delay_s=0.2, bye_timeout_s=2.0)


@pytest.fixture(autouse=True)
def short_waits(monkeypatch):
    """The link's waits, cut so a test of a lost connection takes seconds."""
    monkeypatch.setattr(wire, "HOLD_S", 1.0)
    monkeypatch.setattr(wire, "NEXT_READ_TIMEOUT_S", 3.0)
    monkeypatch.setattr(wire, "GONE_S", 4.0)
    monkeypatch.setattr(wire, "PIECE_HOLD_S", 1.0)
    monkeypatch.setattr(wire, "PIECE_READ_TIMEOUT_S", 3.0)


class Step:
    """The node's op: it runs until :attr:`release` is set or it is cancelled, then answers with its frames."""

    def __init__(self) -> None:
        self.runs = 0
        self.started = threading.Event()
        self.release = threading.Event()
        self.paused = False
        self.cancelled = threading.Event()
        self.frames = os.urandom(FRAMES_BYTES)
        # Called once the frames are written, just before the task reads as finished.
        self.on_written = lambda: None

    def __call__(self, ctx, node_path, params):
        self.runs += 1
        ctx.log("info", f"reading {os.path.basename(node_path)}")
        self.started.set()
        while not self.release.wait(0.01):
            self.paused = ctx.pause_check()
            if ctx.cancel_check():
                self.cancelled.set()
                return {}
        frame = os.path.join(ctx.temp_dir, "img-000001.jpg")
        with open(frame, "wb") as handle:
            handle.write(self.frames)
        tar_path = os.path.join(ctx.temp_dir, "frames.tar")
        with tarfile.open(tar_path, "w") as tar:
            tar.add(frame, arcname="img-000001.jpg")
        ctx.set_artifact(tar_path)
        self.on_written()
        return {"frames": params["frames"]}


class Node:
    """A node process: its app on waitress and, with ``app_url``, its link to the app."""

    def __init__(self, tmp_path, config_dir: str, step: Step, app_url: str | None = None, code: str = "") -> None:
        self.config_dir = config_dir
        with pytest.MonkeyPatch.context() as env:
            # Each process its own temp folder, as each container has: a starting node clears it.
            env.setenv("NODE_TEMP_DIR", str(tmp_path / f"node-tmp-{os.urandom(4).hex()}"))
            app = node_app.create_node_app(
                config_dir=config_dir, roles=["worker"], ops={protocol.OP_PREVIEW_FRAMES: step}
            )
        self.state = app.extensions[node_app.EXTENSION]
        self._server = wsgi.create_node_server(app, host="127.0.0.1", port=0, threads=8)
        self._serving = threading.Thread(target=self._server.run, daemon=True)
        self._serving.start()
        self.url = f"http://127.0.0.1:{self._server.effective_port}"
        self.runner = None
        if app_url is not None:
            self.runner = LinkRunner(
                app_url, code, config_dir, self.state.identity, self.url, self.state.roles, timing=TIMING
            )
            self.state.link_status = self.runner.status
            self.state.link = self.runner
            self.runner.start()
        self._stopped = False

    def problem(self) -> str:
        return self.runner.status()["problem"]

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        self.state.close(wait_s=2.0)
        if self.runner is not None:
            self.runner.stop(2.0)
            self.runner._asker.join(WAIT_S)
            assert not self.runner._asker.is_alive()
        # urllib3 closes a pooled connection when its pool is collected, and after a lost connection a reference cycle
        # through the exception keeps it: the server thread would not end while it is open.
        gc.collect()
        self._server.task_dispatcher.shutdown()
        self._server.close()
        self._serving.join(5.0)
        assert not self._serving.is_alive(), "the node's server didn't stop"


class App:
    """The app behind one address, so it can be started again where the node looks for it."""

    def __init__(self, config_dir: str) -> None:
        self.config_dir = config_dir
        self.flask = None

    def start(self) -> None:
        self.flask = create_app(config_dir=self.config_dir)
        get_registry().start()

    def restart(self) -> None:
        """A new process as far as the link goes: no mailboxes, codes, registry or other state survive."""
        get_registry().stop()
        set_registry(None)
        set_links(None)
        pairing.set_pairings(None)
        reset_app_state()
        self.start()

    def __call__(self, environ, start_response):
        return self.flask(environ, start_response)


class Setup:
    def __init__(self, tmp_path, app: App, app_port: int, relay: Relay) -> None:
        from media_preview_generator.web.auth import get_auth_token

        self.tmp_path = tmp_path
        self.app = app
        self.app_url = f"http://127.0.0.1:{app_port}"
        self.relay = relay
        self.session = direct_session()
        self.session.headers["X-Auth-Token"] = get_auth_token()
        self.step = Step()
        self.nodes: list[Node] = []
        self.pool = ThreadPoolExecutor(max_workers=2)
        self.media = tmp_path / "media"
        self.media.mkdir()
        (self.media / "a.mkv").write_bytes(b"x" * 10)
        self.cancel = threading.Event()
        self.pause = threading.Event()

    def api(self, method: str, path: str, **kwargs) -> dict:
        response = self.session.request(method, f"{self.app_url}/api{path}", timeout=WAIT_S, **kwargs)
        assert response.ok, f"{method} {path}: {response.status_code} {response.text}"
        return response.json()

    def node(self, folder: str = "node-config", *, code: str = "", linked: bool = True) -> Node:
        node = Node(
            self.tmp_path,
            str(self.tmp_path / folder),
            self.step,
            app_url=self.relay.url if linked else None,
            code=code,
        )
        self.nodes.append(node)
        return node

    def records(self) -> list[dict]:
        return get_settings_manager().nodes

    def wait_ready(self, node_id: str) -> None:
        wait_for(
            lambda: get_links().connected(node_id) and get_registry().view(node_id).state == STATE_READY,
            timeout=WAIT_S,
            what=lambda: f"{node_id} to be ready: {get_registry().view(node_id)}",
        )

    def pair(self, folder: str = "node-config") -> tuple[Node, str]:
        """A node paired with a new code, mapped to the media folder and ready."""
        offer = self.api("POST", "/nodes/pairing", json={})
        node = self.node(folder, code=offer["code"])
        node_id = wait_for(
            lambda: self.api("GET", f"/nodes/pairing/{offer['id']}")["node_id"], timeout=WAIT_S, what="pairing"
        )
        mapping = {"app_prefix": str(self.media), "node_prefix": str(self.media)}
        self.api("PUT", f"/nodes/{node_id}", json={"path_mappings": [mapping]})
        self.wait_ready(node_id)
        return node, node_id

    def run_task(self, node_id: str) -> tuple[Future, str]:
        """Start a file's preview step on the node, as a remote worker does; its result and the frames' folder."""
        frames = self.tmp_path / f"frames-{os.urandom(4).hex()}"
        frames.mkdir()

        def work() -> dict:
            with executor.placed_on(executor.Placement(node_id, "test-node")):
                return executor.run_on_node(
                    protocol.OP_PREVIEW_FRAMES,
                    str(self.media / "a.mkv"),
                    {"frames": 3},
                    gpu=None,
                    cancel_check=self.cancel.is_set,
                    pause_check=self.pause.is_set,
                    artifact_to=str(frames),
                )

        return self.pool.submit(work), str(frames)

    def assert_ran_once(self, running: Future, frames: str) -> None:
        assert running.result(timeout=WAIT_S) == {"frames": 3}
        with open(os.path.join(frames, "img-000001.jpg"), "rb") as handle:
            assert handle.read() == self.step.frames
        assert self.step.runs == 1

    def close(self) -> None:
        self.cancel.set()
        self.step.release.set()
        self.pool.shutdown(wait=True)
        self.relay.restore()
        self.relay.refusing = False
        get_registry().stop()
        for node in self.nodes:
            node.stop()
        # A health check still waiting for a stopped node ends at once, not after its own timeout.
        for record in self.records():
            get_links().forget(record["id"])
        wait_for(
            lambda: not any(t.name.startswith("node-check") for t in threading.enumerate()),
            timeout=WAIT_S,
            what="the registry's checks to end",
        )
        self.session.close()


@pytest.fixture
def link(tmp_path, monkeypatch, clean_node_env, mock_auth_config):
    monkeypatch.setenv("NODE_NAME", "test-node")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    set_links(None)
    pairing.set_pairings(None)
    app = App(mock_auth_config)
    app.start()
    with serve_app(app) as url:
        port = int(url.rsplit(":", 1)[1])
        relay = Relay(port)
        setup = Setup(tmp_path, app, port, relay)
        try:
            yield setup
        finally:
            setup.close()
            relay.close()
    set_registry(None)
    set_links(None)
    pairing.set_pairings(None)


class TestPairing:
    def test_a_code_from_the_dialog_gives_a_ready_node_that_calls_the_app(self, link):
        offer = link.api("POST", "/nodes/pairing", json={})

        node = link.node(code=offer["code"])

        state = wait_for(
            lambda: (s := link.api("GET", f"/nodes/pairing/{offer['id']}"))["state"] == "connected" and s,
            timeout=WAIT_S,
            what="the dialog to read connected",
        )
        (record,) = link.records()
        assert state["node_id"] == record["id"] and state["name"] == "test-node" and state["was_here"] is False
        assert record["connects"] == "node" and record["url"] == "" and record["node_uid"] == node.state.identity.id
        assert load_link(node.config_dir).key == record["key"]
        link.wait_ready(record["id"])
        assert client_for(record).info()["node"]["id"] == node.state.identity.id


class TestATask:
    def test_it_returns_its_result_log_lines_and_frames(self, link, loguru_caplog):
        _node, node_id = link.pair()
        link.step.release.set()

        running, frames = link.run_task(node_id)

        link.assert_ran_once(running, frames)
        assert "test-node/CPU · reading a.mkv" in loguru_caplog.text

    def test_pause_resume_and_cancel_reach_the_node(self, link):
        _node, node_id = link.pair()
        running, _frames = link.run_task(node_id)
        assert link.step.started.wait(WAIT_S)

        link.pause.set()
        wait_for(lambda: link.step.paused, what="the pause to reach the node")
        link.pause.clear()
        wait_for(lambda: not link.step.paused, what="the resume to reach the node")
        link.cancel.set()

        assert link.step.cancelled.wait(WAIT_S)
        with pytest.raises(executor.NodeTaskCancelledError):
            running.result(timeout=WAIT_S)


class TestALostConnection:
    def test_every_connection_cut_mid_task_and_the_task_runs_once(self, link):
        node, node_id = link.pair()
        running, frames = link.run_task(node_id)
        assert link.step.started.wait(WAIT_S)

        link.relay.refusing = True
        link.relay.cut()
        wait_for(lambda: "Can't reach" in node.problem(), what="the node to notice")
        link.step.release.set()
        link.relay.refusing = False

        link.assert_ran_once(running, frames)

    def test_every_connection_cut_mid_artifact_and_it_arrives_whole(self, link):
        _node, node_id = link.pair()
        link.step.on_written = lambda: link.relay.cut_after(FRAMES_BYTES // 2)
        link.step.release.set()

        running, frames = link.run_task(node_id)

        link.assert_ran_once(running, frames)
        assert link.relay.cut_partway.is_set()

    def test_a_dead_network_and_the_task_still_finishes_once(self, link):
        node, node_id = link.pair()
        running, frames = link.run_task(node_id)
        assert link.step.started.wait(WAIT_S)

        def wait_to_notice(noticed) -> None:
            wait_for(
                noticed,
                timeout=WAIT_S,
                what=lambda: (
                    f"the node to notice: {link.relay.lost_to_node} bytes to it and {link.relay.lost_to_app} from it "
                    f"lost, {node.runner.status()}"
                ),
            )

        # What the app sends is lost first: with both ways dead at once no answer may be on its way to be lost.
        link.relay.swallow(to_app=False)
        wait_to_notice(lambda: link.relay.lost_to_node)
        link.relay.swallow()
        # Now a request of the node's is lost too, and neither side is told.
        wait_to_notice(lambda: link.relay.lost_to_app and "Can't reach" in node.problem())
        link.step.release.set()
        link.relay.restore()

        link.assert_ran_once(running, frames)


class TestEitherSideStartingAgain:
    def test_a_new_node_process_connects_with_the_same_key_and_no_code(self, link):
        node, node_id = link.pair()
        key = load_link(node.config_dir).key
        node.stop()
        assert not get_links().connected(node_id)

        again = link.node()

        link.wait_ready(node_id)
        assert load_link(again.config_dir).key == key == link.records()[0]["key"]
        link.step.release.set()
        link.assert_ran_once(*link.run_task(node_id))

    def test_the_node_connects_again_by_itself_to_an_app_started_again(self, link):
        _node, node_id = link.pair()
        before = get_links()

        link.app.restart()

        assert get_links() is not before
        link.wait_ready(node_id)
        link.step.release.set()
        link.assert_ran_once(*link.run_task(node_id))


class TestOneEntryOneMachine:
    def test_a_copied_config_folder_is_refused_while_the_first_is_connected(self, link):
        node, node_id = link.pair()
        shutil.copytree(node.config_dir, link.tmp_path / "copied-config")

        copy = link.node("copied-config")

        wait_for(lambda: "already connected" in copy.problem(), timeout=WAIT_S, what="the copy to be refused")
        assert copy.runner.status()["state"] != "connected"
        link.step.release.set()
        link.assert_ran_once(*link.run_task(node_id))
        assert node.runner.status() == {"url": link.relay.url, "state": "connected", "problem": ""}

    def test_a_removed_node_pairs_again_with_a_new_code(self, link):
        node, node_id = link.pair()
        old_key = link.records()[0]["key"]

        link.api("DELETE", f"/nodes/{node_id}")
        wait_for(lambda: "was removed" in node.problem(), timeout=WAIT_S, what="the node to be told")
        node.stop()
        again, new_id = link.pair()

        (record,) = link.records()
        assert record["id"] == new_id and record["key"] != old_key
        assert load_link(again.config_dir).key == record["key"]

    def test_a_node_added_by_address_keeps_its_entry_when_moved(self, link):
        by_address = link.node(linked=False)
        mappings = [{"app_prefix": str(link.media), "node_prefix": str(link.media)}]
        added = link.api(
            "POST",
            "/nodes",
            json={
                "name": "Den box",
                "url": by_address.url,
                "key": by_address.state.identity.key,
                "path_mappings": mappings,
                "enabled": False,
            },
        )
        before = find_node(link.records(), added["id"])
        assert before["url"] == by_address.url and not is_linked(before)
        by_address.stop()
        offer = link.api("POST", "/nodes/pairing", json={"node_id": added["id"]})

        moved = link.node(code=offer["code"])

        wait_for(lambda: get_links().connected(added["id"]), timeout=WAIT_S, what="the moved node to call")
        (record,) = link.records()
        assert {k: record[k] for k in ("id", "name", "path_mappings", "enabled", "added_at", "node_uid")} == {
            k: before[k] for k in ("id", "name", "path_mappings", "enabled", "added_at", "node_uid")
        }
        assert record["enabled"] is False and record["name"] == "Den box"
        assert record["connects"] == "node" and record["url"] == "" and record["key"] != before["key"]
        assert load_link(moved.config_dir).node_id == added["id"]


class TestPause:
    def _own(self, link, node, method: str, path: str, **kwargs) -> dict:
        """What the person at the node's machine asks the node, with the node's own key."""
        headers = {"Authorization": f"Bearer {node.state.identity.key}", protocol.PROTOCOL_HEADER: "1"}
        # Closed with each request: a connection left open would keep the node's server from stopping.
        with direct_session() as session:
            response = session.request(method, node.url + path, headers=headers, timeout=WAIT_S, **kwargs)
        assert response.ok, f"{method} {path}: {response.status_code} {response.text}"
        return response.json()

    def test_pausing_from_the_nodes_machine_is_what_the_app_and_the_node_say(self, link):
        node, node_id = link.pair()

        for paused in (True, False):
            answer = self._own(link, node, "POST", protocol.ROUTE_PAUSE, json={"paused": paused})

            assert answer["enabled"] is not paused
            assert find_node(link.records(), node_id)["enabled"] is not paused
            (row,) = link.api("GET", "/nodes")["nodes"]
            assert row["enabled"] is not paused and (row["state"] == "disabled") is paused
            assert self._own(link, node, "GET", protocol.ROUTE_STATUS)["app"]["enabled"] is not paused
        link.wait_ready(node_id)

    def test_pausing_in_the_app_lets_the_running_file_finish_once(self, link):
        node, node_id = link.pair()
        running, frames = link.run_task(node_id)
        assert link.step.started.wait(WAIT_S)

        link.api("PUT", f"/nodes/{node_id}", json={"enabled": False})

        wait_for(
            lambda: self._own(link, node, "GET", protocol.ROUTE_STATUS)["app"]["enabled"] is False,
            timeout=WAIT_S,
            what="the node to hear it is paused",
        )
        assert [t["file"] for t in self._own(link, node, "GET", protocol.ROUTE_STATUS)["running"]] == ["a.mkv"]
        assert not link.step.cancelled.is_set() and not link.step.paused
        link.step.release.set()
        link.assert_ran_once(running, frames)
        assert get_registry().capacity(node_id).cpu is False

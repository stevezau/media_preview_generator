"""A node that calls the app: pairing, asking for messages, running them on itself and sending the answers."""

from __future__ import annotations

import hashlib
import json
import os
import signal
import socket
import ssl
import stat
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests
from flask import Flask, Response, jsonify, redirect, request
from loguru import logger
from urllib3.exceptions import MaxRetryError

from media_preview_generator import __version__
from media_preview_generator.nodes.link import wire
from media_preview_generator.nodes.server import app as node_app
from media_preview_generator.nodes.server import healthcheck, identity, link, wsgi
from media_preview_generator.nodes.server.link_app import AppConnection, AppProblem, Timing
from media_preview_generator.nodes.server.link_messages import MessageRunner
from tests.helpers.waiting import wait_for
from tests.nodes.fake_app import LINK_KEY, NODE_ID, OLD_KEY, FakeApp, refusal
from tests.nodes.node_http import direct_session, serve_app

pytestmark = pytest.mark.usefixtures("clean_node_env")

CODE = "K7QF-29XM"
NEW_CODE = "ABCD-2345"
FAST = Timing(
    retry_delays_s=(0.01,),
    refused_retry_s=0.02,
    piece_retry_s=0.2,
    piece_retry_delay_s=0.01,
    other_machine_after_s=0.15,
    bye_timeout_s=0.5,
)
REMOVED = "This node was removed from the app, or set up again on another machine."
CODE_DEAD = "This code isn't valid."
SIGN_IN = (
    "A sign-in page answered instead of the app. Use the app's address on your network, such as "
    "http://192.168.1.10:8080."
)
OTHER_MACHINE = "Another machine is already connected as gaming-pc. Give this one its own config folder."
MIB = 1024 * 1024


class Local:
    """A stand-in for the node's own routes: what was called, and answers of any size."""

    def __init__(self) -> None:
        self.url = ""
        self.calls: list[dict] = []
        self.release = threading.Event()
        self.app = Flask(__name__)

        @self.app.route("/v1/<path:rest>", methods=["GET", "POST", "DELETE"])
        def any_route(rest: str):
            self.calls.append(
                {
                    "method": request.method,
                    "path": request.full_path.rstrip("?"),
                    "body": request.get_data(),
                    "headers": dict(request.headers),
                }
            )
            if rest.startswith(("big/", "stalls/")):
                size = int(rest.split("/")[1])
                stalls = rest.startswith("stalls/")

                def blocks():
                    for index in range(size):
                        if stalls and index == 2:
                            self.release.wait(10)
                        yield bytes([index % 251]) * MIB

                return Response(blocks(), mimetype="application/octet-stream")
            return jsonify({"ok": True, "path": rest}), 202 if request.method == "POST" else 200


class Lines:
    """Every line logged, and a way to wait for one."""

    def __init__(self) -> None:
        self.seen: list[str] = []
        self.changed = threading.Condition()

    def sink(self, message) -> None:
        with self.changed:
            self.seen.append(message.record["message"])
            self.changed.notify_all()

    def count(self, text: str) -> int:
        return sum(text in line for line in list(self.seen))

    def wait(self, text: str) -> None:
        with self.changed:
            assert self.changed.wait_for(lambda: self.count(text), 10), f"never said: {text}"


@pytest.fixture
def lines():
    seen = Lines()
    handler = logger.add(seen.sink, level="DEBUG", format="{message}")
    yield seen
    logger.remove(handler)


@pytest.fixture
def fake():
    app = FakeApp()
    with serve_app(app.app) as url:
        app.url = url
        yield app


@pytest.fixture
def local():
    stand_in = Local()
    with serve_app(stand_in.app) as url:
        stand_in.url = url
        yield stand_in
        stand_in.release.set()


@pytest.fixture
def config_dir(tmp_path) -> str:
    return str(tmp_path / "config")


@pytest.fixture
def me(config_dir):
    return identity.load_identity(config_dir, announce_key=False)


@pytest.fixture
def start(config_dir, me, local):
    """Start a runner; every one started is stopped at the end."""
    runners: list[link.LinkRunner] = []

    def _start(app_url: str, code: str = CODE, *, timing: Timing = FAST) -> link.LinkRunner:
        runner = link.LinkRunner(app_url, code, config_dir, me, local.url, ["worker"], timing=timing)
        runners.append(runner)
        runner.start()
        return runner

    yield _start
    local.release.set()
    for runner in runners:
        runner.stop(1.0)


def after_more_asks(fake: FakeApp, count: int = 3) -> None:
    """Wait for some more requests, so a line said at every try would have repeated."""
    target = len(fake.nexts) + count
    fake.wait_for(lambda: len(fake.nexts) >= target)


def paired_link(config_dir: str, code: str = CODE) -> identity.Link:
    stored = identity.Link(url="http://old.example", key=OLD_KEY, node_id=NODE_ID, code_hash=link.hash_code(code))
    identity.store_link(config_dir, stored)
    return stored


def link_threads() -> list[str]:
    return [t.name for t in threading.enumerate() if t.name.startswith("node-link")]


class TestPairing:
    def test_a_new_node_pairs_and_keeps_the_link_beside_what_node_json_holds(
        self, fake, start, config_dir, me, monkeypatch
    ):
        monkeypatch.setenv("GIT_SHA", "abcdef1")
        start(fake.url)
        fake.wait_for(lambda: bool(fake.nexts))

        sent = fake.pairs[0]
        assert sent == {
            "link": wire.LINK_VERSION,
            "code": "K7QF29XM",
            "node_uid": me.id,
            "process": sent["process"],
            "name": me.name,
            "version": __version__,
            "build": "abcdef1",
            "roles": ["worker"],
        }
        asked = fake.nexts[0]
        assert {k: asked[k] for k in ("link", "process", "app_url", "got")} == {
            "link": wire.LINK_VERSION,
            "process": sent["process"],
            "app_url": fake.url,
            "got": [],
        }
        assert asked["headers"]["Authorization"] == f"Bearer {LINK_KEY}"
        assert asked["headers"][wire.NODE_HEADER] == NODE_ID
        path = Path(config_dir, "node.json")
        assert json.loads(path.read_text()) == {
            "id": me.id,
            "key": me.key,
            "announced": False,
            "app": {
                "url": fake.url,
                "key": LINK_KEY,
                "node_id": NODE_ID,
                "code_hash": hashlib.sha256(b"K7QF29XM").hexdigest(),
            },
        }
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600

    def test_a_code_already_used_is_ignored_once_paired(self, fake, start, config_dir, me):
        paired_link(config_dir, CODE)

        start(fake.url)
        fake.wait_for(lambda: bool(fake.nexts))

        assert fake.pairs == []
        assert fake.nexts[0]["headers"]["Authorization"] == f"Bearer {OLD_KEY}"

    def test_a_new_code_replaces_an_old_link(self, fake, start, config_dir, me):
        paired_link(config_dir, CODE)

        start(fake.url, NEW_CODE)
        fake.wait_for(lambda: bool(fake.nexts))

        assert fake.pairs[0]["code"] == "ABCD2345"
        assert fake.nexts[0]["headers"]["Authorization"] == f"Bearer {LINK_KEY}"
        assert identity.load_link(config_dir).key == LINK_KEY

    @pytest.mark.parametrize(
        ("kind", "text"),
        [("code", CODE_DEAD), ("version", "Run 5.7.0 on the node."), ("other_node", "This code is for gaming-pc.")],
    )
    def test_a_refused_new_code_leaves_the_link_in_use(self, fake, start, config_dir, me, lines, kind, text):
        paired_link(config_dir, CODE)
        fake.pair_always = refusal(kind, text)

        start(fake.url, NEW_CODE)
        fake.wait_for(lambda: bool(fake.nexts))

        assert len(fake.pairs) == 1
        assert fake.nexts[0]["headers"]["Authorization"] == f"Bearer {OLD_KEY}"
        assert lines.count(f"{text} The node keeps the connection it already has.") == 1

    def test_the_same_code_is_sent_again_when_the_answer_was_lost(self, fake, start, config_dir, me):
        fake.pair_script.append(lambda: Response("bad gateway", status=502, mimetype="text/html"))

        start(fake.url)
        fake.wait_for(lambda: bool(fake.nexts))

        assert [p["code"] for p in fake.pairs] == ["K7QF29XM", "K7QF29XM"]
        assert identity.load_link(config_dir).key == LINK_KEY

    def test_a_refused_code_stops_pairing_for_good(self, fake, start, config_dir, me, lines):
        fake.pair_always = refusal("code", CODE_DEAD)

        start(fake.url)
        wait_for(lambda: "node-link-ask" not in link_threads())

        assert len(fake.pairs) == 1 and fake.nexts == []
        assert lines.count(CODE_DEAD) == 1
        assert identity.load_link(config_dir) is None

    @pytest.mark.parametrize("kind", ["version", "build", "role", "other_node", "rate_limited"])
    def test_any_other_refusal_is_tried_again_and_said_once(self, fake, start, config_dir, me, lines, kind):
        text = "This node is 5.6.1 and the app is 5.7.0. Run 5.7.0 on the node."
        fake.pair_script.extend([refusal(kind, text)] * 3)

        start(fake.url)
        fake.wait_for(lambda: bool(fake.nexts))

        assert len(fake.pairs) == 4
        assert lines.count(text) == 1

    @pytest.mark.parametrize(
        ("kind", "timing"),
        [
            ("version", Timing(refused_retry_s=0.01, retry_delays_s=(60.0,), bye_timeout_s=0.5)),
            ("build", Timing(refused_retry_s=0.01, retry_delays_s=(60.0,), bye_timeout_s=0.5)),
            ("busy", Timing(refused_retry_s=60.0, retry_delays_s=(0.01,), bye_timeout_s=0.5)),
        ],
    )
    def test_which_wait_follows_each_refusal_to_pair(self, fake, start, kind, timing):
        fake.pair_always = refusal(kind)

        start(fake.url, timing=timing)

        fake.wait_for(lambda: len(fake.pairs) >= 3)  # the other wait is a minute

    def test_another_version_is_tried_again_once_a_minute(self):
        assert Timing().refused_retry_s == 60.0


class TestWhatItSays:
    def test_connected_is_said_once(self, fake, start, lines):
        start(fake.url)

        lines.wait(f"Connected to the app at {fake.url}")
        after_more_asks(fake)

        assert lines.count("Connected to the app") == 1

    def test_an_app_that_cant_be_reached_is_said_once_with_the_reason(self, start, config_dir, me, lines, monkeypatch):
        tried = threading.Semaphore(0)
        post = AppConnection.post

        def counted(*args, **kwargs):
            try:
                return post(*args, **kwargs)
            finally:
                tried.release()

        monkeypatch.setattr(AppConnection, "post", counted)
        with socket.socket() as taken:
            taken.bind(("127.0.0.1", 0))
            url = f"http://127.0.0.1:{taken.getsockname()[1]}"

        runner = start(url)
        for _ in range(3):  # by the third, the first two have been said or not
            assert tried.acquire(timeout=10)
        runner.stop(1.0)

        assert lines.count(f"Can't reach {url} (connection refused). Check the address in the command.") == 1
        assert lines.count("Can't reach") == 1

    def test_a_certificate_the_node_doesnt_trust_is_said_with_what_helps(self, start, lines, monkeypatch):
        def refuse(*args, **kwargs):
            untrusted = ssl.SSLCertVerificationError("certificate verify failed")
            raise requests.exceptions.SSLError(MaxRetryError(None, "/", untrusted))

        monkeypatch.setattr(requests.Session, "request", refuse)

        start("https://app.example")

        lines.wait("This node doesn't trust the certificate of https://app.example. Use the app's http address, or set")
        assert lines.count("Check the address") == 0

    def test_removed_from_the_app(self, fake, start, config_dir, me, lines):
        paired_link(config_dir)
        fake.next_always = refusal("auth")

        start(fake.url)
        lines.wait(REMOVED)
        after_more_asks(fake)

        assert lines.count(REMOVED) == 1

    def test_another_machine_is_only_said_once_it_has_lasted(self, fake, start, config_dir, me, lines):
        paired_link(config_dir)
        fake.next_always = refusal("other_machine", OTHER_MACHINE)

        start(fake.url, timing=Timing(retry_delays_s=(0.01,), other_machine_after_s=60.0, bye_timeout_s=0.5))
        after_more_asks(fake, 4)

        assert lines.count(OTHER_MACHINE) == 0

    def test_another_machine_that_lasts_is_said_once(self, fake, start, config_dir, me, lines):
        paired_link(config_dir)
        fake.next_always = refusal("other_machine", OTHER_MACHINE)

        start(fake.url)
        lines.wait(OTHER_MACHINE)
        after_more_asks(fake)

        assert lines.count(OTHER_MACHINE) == 1

    def test_a_redirect_to_https_names_the_address_to_use(self, fake, start, lines):
        fake.pair_always = lambda: redirect(f"https://127.0.0.1{wire.ROUTE_PAIR}", code=301)

        start(fake.url)
        lines.wait("Use that address in APP_URL")

        assert lines.count(f"{fake.url} sends this node to https://127.0.0.1. Use that address in APP_URL.") == 1
        assert fake.nexts == []

    @pytest.mark.parametrize(
        ("location", "says"),
        [
            (
                "https://app.example/previews/api/node-link/next",
                "http://app.example/previews sends this node to https://app.example/previews. "
                "Use that address in APP_URL.",
            ),
            (
                "https://app.example:8443/previews/api/node-link/next",
                "http://app.example/previews sends this node to https://app.example:8443/previews. "
                "Use that address in APP_URL.",
            ),
            ("https://login.example/previews/api/node-link/next", SIGN_IN),
            ("https://app.example/login", SIGN_IN),
        ],
        ids=["under-a-path", "another-port", "another-host", "another-page"],
    )
    def test_which_redirect_is_to_https(self, location, says):
        app = AppConnection("http://app.example/previews")

        assert app._redirected(location, wire.ROUTE_NEXT) == says

    @pytest.mark.parametrize(
        "answer",
        [
            lambda: redirect("https://login.example/?rd=x", code=302),
            lambda: redirect("/login", code=302),
            lambda: Response("<html>Sign in</html>", status=200, mimetype="text/html"),
            lambda: Response("<html>401</html>", status=401, mimetype="text/html"),
        ],
        ids=["redirect-elsewhere", "redirect-same-host", "html", "html-401"],
    )
    def test_a_sign_in_page(self, fake, start, lines, answer):
        fake.pair_always = answer

        start(fake.url)
        lines.wait(SIGN_IN)
        target = len(fake.pairs) + 2
        fake.wait_for(lambda: len(fake.pairs) >= target)

        assert lines.count(SIGN_IN) == 1

    def test_no_code_or_key_is_logged(self, fake, start, me, lines):
        fake.pair_script.append(refusal("busy"))
        start(fake.url)
        fake.send("m1", "GET", "/v1/info")
        fake.done("m1")
        fake.next_always = refusal("auth")
        lines.wait(REMOVED)

        everything = "\n".join(lines.seen)
        for secret in (CODE, "K7QF29XM", LINK_KEY, me.key):
            assert secret not in everything


class TestMessages:
    def test_a_message_runs_on_the_nodes_own_routes_with_its_local_key(self, fake, start, local, me):
        start(fake.url)
        fake.send("m1", "POST", "/v1/tasks", {"op": "preview"})

        answer = fake.done("m1")

        call = local.calls[0]
        assert (call["method"], call["path"], json.loads(call["body"])) == ("POST", "/v1/tasks", {"op": "preview"})
        assert call["headers"]["Authorization"] == f"Bearer {me.key}"
        assert call["headers"]["X-Mpg-Node-Protocol"] == "1"
        assert call["headers"]["X-Mpg-Node-Link"] == "1"
        assert call["headers"]["Content-Type"] == "application/json"
        assert (answer["status"], answer["content_type"]) == (202, "application/json")
        assert json.loads(answer["data"]) == {"ok": True, "path": "tasks"}
        headers = fake.pieces[0]["headers"]
        assert headers["Authorization"] == f"Bearer {LINK_KEY}"
        assert headers[wire.NODE_HEADER] == NODE_ID
        assert headers[wire.PROCESS_HEADER] == fake.pairs[0]["process"]
        assert headers[wire.LAST_HEADER] == "1"

    def test_a_body_sent_as_text_is_passed_on_as_it_is_and_a_query_is_kept(self, fake, start, local):
        start(fake.url)
        fake.send("m1", "GET", "/v1/tasks/abc?log_from=3")
        fake.send("m2", "POST", "/v1/tasks", '{"op":"preview"}')
        fake.done("m1")
        fake.done("m2")

        by_method = {c["method"]: c for c in local.calls}
        assert by_method["GET"]["path"] == "/v1/tasks/abc?log_from=3" and by_method["GET"]["body"] == b""
        assert by_method["POST"]["body"] == b'{"op":"preview"}'

    @pytest.mark.parametrize(
        ("method", "path"),
        [("GET", "/api/agent/x"), ("GET", "http://example.com/v1/info"), ("PUT", "/v1/tasks"), ("GET", "v1/info")],
    )
    def test_only_the_nodes_routes_run(self, fake, start, local, method, path):
        start(fake.url)
        fake.send("m1", method, path)

        answer = fake.done("m1")

        assert answer["status"] == 400 and json.loads(answer["data"])["error"]["kind"] == "request"
        assert local.calls == []

    def test_a_message_sent_again_after_a_lost_answer_runs_once(self, fake, start, local):
        start(fake.url)
        fake.wait_for(lambda: bool(fake.nexts))
        fake.lose_next = 1
        fake.send("m1", "POST", "/v1/tasks", {})

        fake.done("m1")

        assert fake.lose_next == 0 and len(local.calls) == 1

    def test_a_message_already_run_isnt_run_again_and_is_named_as_got(self, fake, start, local):
        start(fake.url)
        fake.send("m1", "POST", "/v1/tasks", {})
        fake.done("m1")
        fake.send("m1", "POST", "/v1/tasks", {})
        fake.wait_for(lambda: sum("m1" in n["got"] for n in fake.nexts) >= 2)
        fake.send("m2", "GET", "/v1/info")
        fake.done("m2")

        assert [c["method"] for c in local.calls] == ["POST", "GET"]

    def test_the_memory_of_messages_is_bounded(self):
        seen = link.SeenMessages(3)

        assert [seen.first_time(i) for i in ("a", "b", "a", "c", "d", "a")] == [True, True, False, True, True, True]

    def test_a_large_answer_is_passed_on_in_pieces_as_it_is_read(self, fake, start, local):
        start(fake.url)
        fake.send("m1", "GET", "/v1/stalls/5")
        # The node's own route hasn't finished: what it sent so far reaches the app all the same.
        fake.wait_for(lambda: len(fake.pieces) >= 1)
        assert not fake.answers.get("m1", {}).get("done")
        local.release.set()

        data = fake.done("m1")["data"]

        assert bytes(data) == b"".join(bytes([i]) * MIB for i in range(5))
        sizes = [p["size"] for p in fake.pieces]
        assert sizes[:-1] == [wire.PIECE_BYTES] * (len(sizes) - 1) and 0 < sizes[-1] <= wire.PIECE_BYTES
        assert [p["number"] for p in fake.pieces] == list(range(len(sizes)))
        assert [p["headers"].get(wire.LAST_HEADER) for p in fake.pieces] == [None] * (len(sizes) - 1) + ["1"]
        assert [wire.STATUS_HEADER in p["headers"] for p in fake.pieces] == [True] + [False] * (len(sizes) - 1)

    def test_two_pieces_at_most_are_sent_at_once(self, fake, start, local):
        start(fake.url)
        fake.piece_delay_s = 0.02
        for index in range(5):
            fake.send(f"m{index}", "GET", "/v1/big/3")

        for index in range(5):
            assert len(fake.done(f"m{index}")["data"]) == 3 * MIB

        assert fake.most_sending == 2

    def test_large_answers_dont_hold_up_a_small_one(self, fake, start, local):
        start(fake.url)
        fake.send("big1", "GET", "/v1/stalls/4")
        fake.send("big2", "GET", "/v1/stalls/4")
        fake.wait_for(lambda: {p["id"] for p in fake.pieces} == {"big1", "big2"})
        fake.send("small", "GET", "/v1/info")

        fake.done("small")

        assert not fake.answers["big1"]["done"] and not fake.answers["big2"]["done"]

    def test_a_piece_that_didnt_get_through_is_sent_again_with_its_number(self, fake, start, local):
        start(fake.url)
        fake.answer_script.extend([refusal("busy"), lambda: Response("x", status=502)])
        fake.send("m1", "GET", "/v1/info")

        fake.done("m1")

        assert [p["number"] for p in fake.pieces] == [0, 0, 0]
        assert len(local.calls) == 1

    def test_a_piece_is_given_up_after_a_while(self, fake, start, local, monkeypatch):
        outcomes: list[bool] = []
        finished = threading.Event()
        send = MessageRunner._send

        def watched(*args):
            outcomes.append(send(*args))
            finished.set()
            return outcomes[-1]

        monkeypatch.setattr(MessageRunner, "_send", watched)
        start(fake.url)
        fake.answer_always = refusal("busy")
        fake.send("m1", "GET", "/v1/big/2")

        assert finished.wait(10), "the node never gave up"

        assert outcomes == [False]
        assert len(fake.pieces) >= 2 and {p["number"] for p in fake.pieces} == {0}

    def test_gone_stops_the_answer(self, fake, start, local):
        start(fake.url)
        fake.answer_script.append(refusal("gone"))
        fake.send("m1", "GET", "/v1/big/8")
        fake.wait_for(lambda: bool(fake.pieces))
        fake.send("m2", "GET", "/v1/info")
        fake.done("m2")

        assert [p["number"] for p in fake.pieces if p["id"] == "m1"] == [0]


class TestSwitch:
    """The app's on/off switch for this node, as the node hears and flips it."""

    @pytest.mark.parametrize(
        ("extra", "heard"),
        [({"enabled": True}, True), ({"enabled": False}, False), ({}, None), ({"enabled": "no"}, None)],
        ids=["on", "paused", "an-app-that-doesnt-say", "not-a-bool"],
    )
    def test_it_remembers_what_each_request_for_messages_said(self, fake, start, extra, heard):
        fake.next_extra = extra

        runner = start(fake.url)
        after_more_asks(fake)

        assert runner.enabled is heard

    @pytest.mark.parametrize("enabled", [False, True], ids=["pause", "resume"])
    def test_setting_it_asks_the_app_with_the_links_key(self, fake, start, lines, enabled):
        fake.next_extra = {}
        runner = start(fake.url)
        lines.wait("Connected to the app")

        assert runner.set_enabled(enabled) is enabled

        (sent,) = fake.switches
        assert (sent["link"], sent["enabled"]) == (wire.LINK_VERSION, enabled)
        assert sent["headers"]["Authorization"] == f"Bearer {LINK_KEY}"
        assert sent["headers"][wire.NODE_HEADER] == NODE_ID
        assert runner.enabled is enabled

    def test_no_connection_yet(self, me, config_dir, local, fake):
        runner = link.LinkRunner(fake.url, CODE, config_dir, me, local.url, ["worker"], timing=FAST)

        with pytest.raises(AppProblem, match="hasn't connected to the app yet"):
            runner.set_enabled(False)

        assert fake.switches == []

    @pytest.mark.parametrize(
        ("answer", "said"),
        [
            (refusal("auth"), REMOVED),
            (refusal("gone", "This node was removed from the app"), "This node was removed from the app"),
            (lambda: jsonify({}), "didn't answer as the app"),
        ],
        ids=["key-refused", "refused", "no-value"],
    )
    def test_an_app_that_doesnt_take_it(self, fake, start, lines, answer, said):
        runner = start(fake.url)
        lines.wait("Connected to the app")
        wait_for(lambda: runner.enabled is True)
        fake.switch_script.append(answer)

        with pytest.raises(AppProblem, match=said.split(".")[0]):
            runner.set_enabled(False)

        assert runner.enabled is True


class TestStatus:
    """What ``/v1/health`` says about the connection, for the installer."""

    def test_connecting_until_the_app_has_answered_a_request_for_messages(self, fake, me, config_dir, local):
        runner = link.LinkRunner(fake.url, CODE, config_dir, me, local.url, ["worker"], timing=FAST)

        assert runner.status() == {"url": fake.url, "state": "connecting", "problem": ""}

    def test_connected_and_connecting_again_after_a_failure(self, fake, start, lines):
        runner = start(fake.url)
        lines.wait("Connected to the app")
        assert runner.status() == {"url": fake.url, "state": "connected", "problem": ""}

        fake.next_always = refusal("auth")
        lines.wait(REMOVED)

        status = runner.status()
        assert status["state"] == "connecting" and status["problem"].startswith(REMOVED)

    def test_a_failed_try_to_pair_is_the_problem(self, fake, start, lines):
        fake.pair_always = refusal("version", "Run 5.7.0 on the node.")

        runner = start(fake.url)
        lines.wait("Run 5.7.0 on the node.")

        assert runner.status() == {"url": fake.url, "state": "connecting", "problem": "Run 5.7.0 on the node."}

    def test_refused_when_the_code_is_dead_and_there_is_no_link(self, fake, start):
        fake.pair_always = refusal("code", CODE_DEAD)

        runner = start(fake.url)
        wait_for(lambda: runner.status()["state"] == "refused")

        assert runner.status() == {"url": fake.url, "state": "refused", "problem": CODE_DEAD}

    def test_connected_over_the_old_link_keeps_the_refusal_as_the_problem(self, fake, start, config_dir, me, lines):
        paired_link(config_dir)
        fake.pair_always = refusal("code", CODE_DEAD)

        runner = start(fake.url, NEW_CODE)
        lines.wait("Connected to the app")

        assert runner.status() == {
            "url": fake.url,
            "state": "connected",
            "problem": f"{CODE_DEAD} The node keeps the connection it already has.",
        }

    @pytest.mark.parametrize("linked", [False, True], ids=["by-address", "linked"])
    def test_the_health_answer_carries_it_only_for_a_linked_node(self, linked):
        made = node_app.create_node_app(ops={})
        state = made.extensions[node_app.EXTENSION]
        status = {"url": "http://app:8080", "state": "connected", "problem": ""}
        if linked:
            state.link = SimpleNamespace(status=lambda: status)
        try:
            body = made.test_client().get("/v1/health").get_json()
        finally:
            state.close()

        assert body.pop("node") == state.node_block
        assert body == {"ok": True, "stopping": False, **({"app": status} if linked else {})}


class TestStop:
    def test_bye_is_the_last_thing_sent_and_the_threads_end(self, fake, start, local):
        runner = start(fake.url)
        fake.send("m1", "GET", "/v1/info")
        fake.done("m1")

        runner.stop(2.0)

        assert fake.events[-1] == "bye"
        assert fake.byes[0]["process"] == fake.pairs[0]["process"] and fake.byes[0]["link"] == wire.LINK_VERSION
        assert fake.byes[0]["headers"]["Authorization"] == f"Bearer {LINK_KEY}"
        assert link_threads() == []

    def test_it_stops_while_the_app_cant_be_reached(self, start, config_dir, me, lines):
        paired_link(config_dir)
        runner = start("http://127.0.0.1:9", timing=Timing(retry_delays_s=(30.0,), bye_timeout_s=0.5))
        lines.wait("Can't reach")

        runner.stop(2.0)

        assert link_threads() == []


class TestSettings:
    """What ``APP_URL`` changes, and what stays as it is without it."""

    @pytest.mark.parametrize("roles", ["", "worker"])
    @pytest.mark.parametrize("host", ["", "0.0.0.0", "192.168.1.5"])
    def test_a_node_with_app_url_listens_on_its_own_machine_only(self, host, roles):
        environ = {"APP_URL": "http://app:8080", "NODE_HOST": host, "NODE_ROLES": roles}

        assert wsgi.listen_address(environ) == ("127.0.0.1", "9494")

    @pytest.mark.parametrize("roles", ["plex_db", "worker,plex_db"])
    def test_a_plex_database_node_listens_as_before(self, roles):
        environ = {"APP_URL": "http://app:8080", "NODE_ROLES": roles}

        assert wsgi.listen_address(environ) == ("0.0.0.0", "9494")

    @pytest.mark.parametrize("from_file", [False, True], ids=["variable", "file"])
    def test_the_health_check_asks_on_loopback(self, tmp_path, monkeypatch, from_file):
        monkeypatch.setenv("NODE_HOST", "192.168.1.5")
        if from_file:
            (tmp_path / "url").write_text("http://app:8080\n")
            monkeypatch.setenv("FILE__APP_URL", str(tmp_path / "url"))
        else:
            monkeypatch.setenv("APP_URL", "http://app:8080")

        assert healthcheck._node_url() == "http://127.0.0.1:9494/v1/health"

    def test_no_key_notice_with_app_url_and_it_is_shown_later_without(self, monkeypatch, lines, tmp_path):
        monkeypatch.setenv("APP_URL", "http://app:8080")
        monkeypatch.setenv("NODE_CODE", CODE)
        node_app.create_node_app(ops={}).extensions[node_app.EXTENSION].close()

        stored = json.loads((tmp_path / "config" / "node.json").read_text())
        assert stored["announced"] is False and lines.count(stored["key"]) == 0

        monkeypatch.delenv("APP_URL")
        node_app.create_node_app(ops={}).extensions[node_app.EXTENSION].close()

        assert lines.count(stored["key"]) == 1

    def test_app_url_without_a_code_the_first_time_stops_the_node(self, monkeypatch, tmp_path):
        monkeypatch.setenv("APP_URL", "http://app:8080")

        with pytest.raises(SystemExit) as refused:
            node_app.create_node_app(ops={})

        assert str(refused.value) == (
            "APP_URL needs NODE_CODE the first time. Open Add node in the app and copy a new command."
        )
        assert not (tmp_path / "config" / "node.json").exists()

    def test_app_url_without_a_code_is_fine_once_paired(self, monkeypatch, config_dir):
        monkeypatch.setenv("APP_URL", "http://app:8080")
        identity.load_identity(config_dir)
        paired_link(config_dir)

        node_app.create_node_app(ops={}).extensions[node_app.EXTENSION].close()

    def test_an_app_url_that_isnt_one_stops_the_node(self, monkeypatch):
        monkeypatch.setenv("APP_URL", "app:8080")
        monkeypatch.setenv("NODE_CODE", CODE)

        with pytest.raises(SystemExit, match="APP_URL must be the app's http"):
            node_app.create_node_app(ops={})

    def test_a_node_with_the_plex_database_role_says_so_once_and_runs_by_address(self, monkeypatch, tmp_path, lines):
        monkeypatch.setenv("APP_URL", "http://app:8080")
        monkeypatch.setenv("PLEX_CONFIG_DIR", str(tmp_path))

        made = node_app.create_node_app(roles=["plex_db"], ops={})
        made.extensions[node_app.EXTENSION].close()

        assert lines.count("This node opens Plex's database, so add it by its address. APP_URL is ignored.") == 1
        stored = json.loads((tmp_path / "config" / "node.json").read_text())
        assert lines.count(stored["key"]) == 1

    def test_a_node_without_app_url_never_loads_the_link(self):
        script = (
            "import sys\n"
            "from media_preview_generator.nodes.server import app, wsgi\n"
            "sys.exit(any(m.startswith('media_preview_generator.nodes.server.link') for m in sys.modules))\n"
        )

        assert subprocess.run([sys.executable, "-c", script], timeout=60).returncode == 0


def test_a_node_started_with_app_url_links_listens_on_loopback_and_says_bye(fake, monkeypatch):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    monkeypatch.setenv("NODE_PORT", str(port))
    monkeypatch.setenv("NODE_HOST", "0.0.0.0")
    monkeypatch.setenv("NODE_KEY", "a-key-left-over-0123456789")
    monkeypatch.setenv("APP_URL", fake.url + "/")
    monkeypatch.setenv("NODE_CODE", CODE)
    node = subprocess.Popen(
        [sys.executable, "-m", "media_preview_generator.nodes.server.wsgi"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        fake.send("m1", "GET", "/v1/log")
        assert fake.done("m1")["status"] == 200
        healthcheck.main(["--node"])
        health = direct_session().get(f"http://127.0.0.1:{port}/v1/health", timeout=5).json()
        assert health["app"] == {"url": fake.url, "state": "connected", "problem": ""}
        node.send_signal(signal.SIGTERM)
        output, _ = node.communicate(timeout=30)
    finally:
        node.kill()

    assert node.returncode == 0, output
    assert f"Listening on http://127.0.0.1:{port}" in output
    assert fake.events[-1] == "bye"
    assert fake.nexts[0]["app_url"] == fake.url
    assert CODE not in output and "K7QF29XM" not in output and LINK_KEY not in output

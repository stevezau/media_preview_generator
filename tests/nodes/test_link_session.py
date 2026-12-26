"""``NodeClient`` over a link: the same calls, errors and limits as by address, carried by the node's own requests."""

from __future__ import annotations

import json
import threading

import pytest

from media_preview_generator.nodes import client as client_module
from media_preview_generator.nodes import protocol
from media_preview_generator.nodes.client import (
    UNREACHABLE_NOT_CALLING,
    NodeAddress,
    NodeClient,
    NodeProtocolError,
    NodeStalledError,
    NodeTimeoutError,
    NodeUnknownTaskError,
    NodeUnreachableError,
)
from media_preview_generator.nodes.link import wire
from media_preview_generator.nodes.link.hub import NodeLinks
from media_preview_generator.nodes.link.session import link_session
from tests.nodes.link_hub_fakes import APP_URL, NODE, WAIT_S, LinkedNode, fake_links


def _client(links: NodeLinks) -> NodeClient:
    return NodeClient(NodeAddress(f"node:{NODE}", "", label="gaming-pc"), session=link_session(NODE, links))


def _json(status: int, body: dict) -> tuple[int, str, bytes]:
    return status, "application/json", json.dumps(body).encode()


@pytest.fixture
def links() -> NodeLinks:
    return NodeLinks()


@pytest.fixture
def node_for(links):
    nodes: list[LinkedNode] = []

    def start(handle) -> LinkedNode:
        nodes.append(LinkedNode(links, handle))
        return nodes[-1]

    yield start
    for node in nodes:
        node.stop()


class TestCalls:
    def test_a_call_reaches_the_node_as_the_client_made_it(self, links, node_for):
        node = node_for(lambda _message: _json(200, {"ok": True}))

        assert _client(links).poll_task("abc", log_from=4) == {"ok": True}
        _client(links).cancel_task("abc")

        poll, cancel = node.messages
        assert (poll["method"], poll["path"], poll["body"]) == ("GET", "/v1/tasks/abc?log_from=4", None)
        assert (cancel["method"], cancel["path"], cancel["body"]) == ("POST", "/v1/tasks/abc/cancel", {})
        assert poll["protocol"] == protocol.NODE_PROTOCOL

    def test_the_nodes_error_is_read_as_by_address(self, links, node_for):
        node_for(
            lambda _message: _json(404, {"error": {"kind": protocol.KIND_UNKNOWN_TASK, "message": "no such task"}})
        )

        with pytest.raises(NodeUnknownTaskError):
            _client(links).poll_task("abc")

    def test_a_large_artifact_arrives_whole_with_few_pieces_held(self, links, node_for):
        artifact = bytes(range(256)) * (5 * 1024 * 4)
        node = node_for(lambda _message: (200, "application/x-tar", artifact))

        assert _client(links).fetch_artifact("abc") == artifact

        assert node.done.wait(WAIT_S)
        assert node.most_held <= wire.PIECES_AHEAD
        assert node.refused == []

    def test_an_answer_over_the_limit_is_refused_and_the_node_hears_gone(self, links, node_for):
        size = client_module.MAX_ANSWER_BYTES + 8 * wire.PIECE_BYTES
        node = node_for(lambda _message: (200, "application/json", b" " * size))

        with pytest.raises(NodeProtocolError, match="gaming-pc sent more than 1 MB"):
            _client(links).info()

        assert node.done.wait(WAIT_S)
        assert node.refused == [wire.KIND_GONE]


class TestNoAnswer:
    def test_a_node_that_is_not_calling(self):
        links, clock = fake_links()

        with pytest.raises(NodeUnreachableError, match="gaming-pc isn't calling this app") as raised:
            _client(links).info()

        assert raised.value.reason == UNREACHABLE_NOT_CALLING
        assert not isinstance(raised.value, NodeTimeoutError)
        assert clock.now == 1000.0

    def test_a_message_nobody_takes_did_not_run(self):
        links, _clock = fake_links()
        links.next(NODE, "p", [], APP_URL)

        with pytest.raises(NodeUnreachableError) as raised:
            _client(links).start_task({"op": "x"})

        assert raised.value.reason == UNREACHABLE_NOT_CALLING
        assert not isinstance(raised.value, NodeTimeoutError)

    def test_one_taken_and_not_answered_may_have_run(self, links, node_for, monkeypatch):
        release = threading.Event()
        node_for(lambda _message: (release.wait(WAIT_S), _json(200, {}))[1])
        monkeypatch.setattr(client_module, "READ_TIMEOUT_S", 0.1)

        with pytest.raises(NodeTimeoutError, match="gaming-pc didn't answer in time"):
            _client(links).log()
        release.set()

    def test_an_answer_that_stops_partway_is_a_stall(self, links, monkeypatch):
        monkeypatch.setattr(client_module, "READ_TIMEOUT_S", 0.1)
        connected = threading.Event()
        links.on_connected(lambda _node_id: connected.set())

        def half() -> None:
            while not (messages := links.next(NODE, "p", [], APP_URL)):
                pass
            links.answer(NODE, "p", messages[0]["id"], 0, False, 200, "application/json", b"{")

        thread = threading.Thread(target=half, daemon=True)
        thread.start()
        assert connected.wait(WAIT_S)

        with pytest.raises(NodeStalledError):
            _client(links).log()
        thread.join(WAIT_S)

    def test_a_node_removed_mid_call_drops_it(self, links, node_for):
        node_for(lambda _message: (links.forget(NODE), _json(200, {}))[1])

        with pytest.raises(NodeTimeoutError, match="dropped the connection"):
            _client(links).log()

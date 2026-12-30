"""``NodeClient`` is shared by the health loop and every job thread: each thread gets its own HTTP session."""

from __future__ import annotations

import threading

import pytest
import requests

from media_preview_generator.nodes.client import (
    NodeAddress,
    NodeClient,
    NodeProtocolError,
    NodeRequestError,
    NodeUpdateRunningError,
)
from tests.nodes.fake_answers import fake_answer


def test_requests_from_two_threads_go_through_two_sessions(monkeypatch):
    used: list[int] = []

    def request(self, method, url, **kwargs):
        used.append(id(self))
        return fake_answer(200, b'{"ok": true}')

    monkeypatch.setattr(requests.Session, "request", request)
    client = NodeClient(NodeAddress("http://nuc:9494", "k"))
    client.info()
    worker = threading.Thread(target=client.info)
    worker.start()
    worker.join()
    assert len(used) == 2 and used[0] != used[1]


@pytest.mark.parametrize(
    ("status", "body", "error"),
    [
        (409, b'{"ok": false, "error": {"kind": "failed", "message": "Already updating."}}', NodeUpdateRunningError),
        (400, b'{"ok": false, "error": {"kind": "request", "message": "Already updating."}}', NodeRequestError),
    ],
)
def test_a_refused_update_raises_with_the_nodes_words(monkeypatch, status, body, error):
    monkeypatch.setattr(requests.Session, "request", lambda self, *a, **k: fake_answer(status, body))

    with pytest.raises(error, match="Already updating."):
        NodeClient(NodeAddress("http://nuc:9494", "k")).update("9.9.10", "a" * 40)


def test_an_update_posts_the_version_and_commit(monkeypatch):
    sent: list = []

    def request(self, method, url, **kwargs):
        sent.append((method, url, kwargs["json"]))
        return fake_answer(202, b'{"ok": true, "update": {"state": "waiting"}}')

    monkeypatch.setattr(requests.Session, "request", request)

    answer = NodeClient(NodeAddress("http://nuc:9494", "k")).update("9.9.10", "a" * 40)

    assert sent == [("POST", "http://nuc:9494/v1/update", {"version": "9.9.10", "commit": "a" * 40})]
    assert answer["update"] == {"state": "waiting"}


def test_a_node_of_another_protocol_is_named_with_its_update(monkeypatch):
    body = (
        b'{"ok": false, "node": {"id": "x"}, "update": {"state": "waiting"},'
        b' "error": {"kind": "protocol", "message": "Another protocol."}}'
    )
    monkeypatch.setattr(requests.Session, "request", lambda self, *a, **k: fake_answer(409, body))

    with pytest.raises(NodeProtocolError) as raised:
        NodeClient(NodeAddress("http://nuc:9494", "k")).info()

    assert (raised.value.node, raised.value.update) == ({"id": "x"}, {"state": "waiting"})

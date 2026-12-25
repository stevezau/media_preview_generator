"""``NodeClient`` is shared by the health loop and every job thread: each thread gets its own HTTP session."""

from __future__ import annotations

import threading

import requests

from media_preview_generator.nodes.client import NodeAddress, NodeClient
from tests.nodes.fake_answers import fake_answer


def test_requests_from_two_threads_go_through_two_sessions(monkeypatch):
    used: list[int] = []

    def request(self, method, url, **kwargs):
        used.append(id(self))
        return fake_answer(200, b'{"ok": true}')

    monkeypatch.setattr(requests.Session, "request", request)
    client = NodeClient(NodeAddress("http://nuc:9494", "k"))
    client.health()
    worker = threading.Thread(target=client.health)
    worker.start()
    worker.join()
    assert len(used) == 2 and used[0] != used[1]

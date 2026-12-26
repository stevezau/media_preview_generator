"""The two fakes of the app's side of a link (``fake_app.py``, ``stand_in_app.py``) answer a node the same way."""

from __future__ import annotations

import threading

import pytest

from media_preview_generator.nodes.link import wire
from tests.nodes.fake_app import FakeApp
from tests.nodes.node_http import direct_session, serve_app
from tests.nodes.stand_in_app import StandInApp

CODE = "K7QF-29XM"


@pytest.fixture(params=["fake", "stand-in"])
def app_url(request):
    if request.param == "fake":
        with serve_app(FakeApp().app) as url:
            yield url
        return
    server = StandInApp(("127.0.0.1", 0), CODE, hold_s=0.01)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


def test_the_wire_routes_answer_alike(app_url):
    session = direct_session()

    def post(route: str, body: dict, headers: dict | None = None) -> tuple[int, str, list[str]]:
        response = session.post(app_url + route, json=body, headers=headers, timeout=5)
        answer = response.json()
        return response.status_code, answer.get("error", {}).get("kind", ""), sorted(answer)

    wrong_code = post(wire.ROUTE_PAIR, {"code": "AAAA-AAAA", "name": "pc"})
    paired = session.post(app_url + wire.ROUTE_PAIR, json={"code": CODE, "name": "pc"}, timeout=5)
    node = paired.json()
    right = {"Authorization": f"Bearer {node['key']}", wire.NODE_HEADER: node["node_id"]}
    wrong = {**right, "Authorization": "Bearer not-the-key"}
    asking = {"link": wire.LINK_VERSION, "process": "p", "app_url": app_url, "got": []}

    assert wrong_code == (403, wire.KIND_CODE, ["error"])
    assert (paired.status_code, sorted(node)) == (200, ["key", "node_id"])
    assert post(wire.ROUTE_NEXT, asking, right) == (200, "", ["enabled", "messages"])
    assert post(wire.ROUTE_NEXT, asking, wrong) == (401, wire.KIND_AUTH, ["error"])
    first_and_last = {wire.PIECE_HEADER: "0", wire.LAST_HEADER: "1", wire.STATUS_HEADER: "200"}
    assert post(f"{wire.ROUTE_ANSWER}/m1", {}, {**right, **first_and_last}) == (200, "", [])
    assert post(f"{wire.ROUTE_ANSWER}/m1", {}, {**wrong, **first_and_last}) == (401, wire.KIND_AUTH, ["error"])
    assert post(wire.ROUTE_BYE, {"process": "p"}, right) == (200, "", [])
    assert post(wire.ROUTE_BYE, {"process": "p"}, wrong) == (401, wire.KIND_AUTH, ["error"])

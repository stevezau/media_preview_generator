"""``/api/node-link/*``: the routes a node that calls the app asks for its messages and posts its answers on."""

from __future__ import annotations

import io

import pytest

from media_preview_generator.nodes import registry as reg
from media_preview_generator.nodes.link import wire
from media_preview_generator.nodes.link.hub import get_links
from media_preview_generator.nodes.settings import default_record, linked_record
from media_preview_generator.web.auth import tokens_match
from media_preview_generator.web.routes import api_node_link
from media_preview_generator.web.settings_manager import get_settings_manager
from tests.nodes.link_hub_fakes import APP_URL, Background, Waits

KEY = "linked-key-" + "a" * 32
pytest_plugins = ["tests.helpers.node_link_fixtures"]
NODE = "n1"
NEXT = wire.ROUTE_NEXT
BYE = wire.ROUTE_BYE


@pytest.fixture
def client(flask_app, link_clock):
    flask_app.config["WTF_CSRF_ENABLED"] = True
    linked = {**linked_record(name="gaming-pc", key=KEY, node_uid="uid-1"), "id": NODE}
    by_address = default_record(id="n2", name="nuc", url="http://nuc:9494", key="address-key")
    get_settings_manager().update_nodes([linked, by_address])
    return flask_app.test_client()


def _headers(key: str = KEY, node: str = NODE, **extra: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}", wire.NODE_HEADER: node, **extra}


def _next_body(**changes) -> dict:
    return {"link": wire.LINK_VERSION, "process": "p1", "app_url": APP_URL, "got": [], **changes}


def _piece_headers(piece="0", last="1", status="200", process="p1") -> dict[str, str]:
    extra = {wire.PROCESS_HEADER: process, wire.PIECE_HEADER: piece, wire.LAST_HEADER: last}
    if status is not None:
        extra[wire.STATUS_HEADER] = status
    return _headers(**extra)


def _error(response) -> tuple[int, str]:
    return response.status_code, response.get_json()["error"]["kind"]


class TestMessages:
    def test_a_call_goes_out_and_its_answer_comes_back(self, client, link_clock):
        _links, clock = link_clock
        assert client.post(NEXT, headers=_headers(), json=_next_body()).get_json() == {"messages": [], "enabled": True}
        clock.real = Waits()
        calling = Background(lambda: reg.client_for(get_settings_manager().nodes[0]).log(7))
        clock.real.of(calling)

        [message] = client.post(NEXT, headers=_headers(), json=_next_body()).get_json()["messages"]
        url = f"{wire.ROUTE_ANSWER}/{message['id']}"
        first = client.post(url, headers=_piece_headers(last="0"), data=b'{"lines"', content_type="application/json")
        second = client.post(url, headers=_piece_headers("1", status=None), data=b": []}")

        assert (message["method"], message["path"]) == ("GET", "/v1/log?lines=7")
        assert (first.status_code, first.get_json(), second.status_code) == (200, {}, 200)
        assert calling.result() == {"lines": []}

    def test_bye_lets_the_next_process_in(self, client):
        client.post(NEXT, headers=_headers(), json=_next_body())
        refused = client.post(NEXT, headers=_headers(), json=_next_body(process="p2"))

        bye = client.post(BYE, headers=_headers(), json={"link": wire.LINK_VERSION, "process": "p1"})
        taken = client.post(NEXT, headers=_headers(), json=_next_body(process="p2"))

        assert _error(refused) == (409, wire.KIND_OTHER_MACHINE)
        assert refused.get_json()["error"]["message"] == (
            "Another machine is already connected as gaming-pc. Give this one its own config folder and a new command."
        )
        assert (bye.status_code, taken.status_code) == (200, 200)

    def test_an_answer_nothing_waits_for_is_gone(self, client):
        response = client.post(f"{wire.ROUTE_ANSWER}/abc", headers=_piece_headers(), data=b"{}")

        assert _error(response) == (410, wire.KIND_GONE)

    def test_another_link_version_is_named(self, client):
        response = client.post(NEXT, headers=_headers(), json=_next_body(link=wire.LINK_VERSION + 1))

        assert _error(response) == (409, wire.KIND_LINK_VERSION)


class TestKey:
    @pytest.mark.parametrize(
        "headers",
        [
            {},
            _headers(key="wrong"),
            _headers(node="unknown"),
            _headers(key="address-key", node="n2"),
            _headers(key="test-token-12345678"),
        ],
        ids=["none", "wrong", "unknown-node", "a-node-by-address", "the-access-token"],
    )
    @pytest.mark.parametrize("url", [NEXT, BYE, f"{wire.ROUTE_ANSWER}/abc"])
    def test_only_the_nodes_own_key_opens_its_routes(self, client, url, headers):
        response = client.post(url, headers=headers, json=_next_body())

        assert _error(response) == (401, wire.KIND_AUTH)

    def test_a_key_replaced_while_its_request_arrives_is_refused(self, client, monkeypatch):
        def pairs_again_meanwhile(sent, stored):
            matched = tokens_match(sent, stored)
            get_links().forget("n1")
            return matched

        monkeypatch.setattr(api_node_link, "tokens_match", pairs_again_meanwhile)

        assert _error(client.post(NEXT, headers=_headers(), json=_next_body())) == (401, wire.KIND_AUTH)

    def test_the_key_is_checked_before_the_body_is_read(self, client):
        body = io.BytesIO(b"x" * (2 * 1024 * 1024))

        response = client.post(NEXT, headers=_headers(key="wrong"), data=body, content_type="application/json")

        assert _error(response) == (401, wire.KIND_AUTH)

    def test_wrong_keys_are_slowed_down(self, client):
        answers = [client.post(NEXT, headers=_headers(key="wrong"), json=_next_body()) for _ in range(11)]

        assert [a.status_code for a in answers] == [401] * 10 + [429]
        assert _error(answers[-1]) == (429, wire.KIND_RATE_LIMITED)

    def test_a_strangers_wrong_keys_never_shut_out_the_node(self, client):
        for _ in range(12):
            client.post(NEXT, headers=_headers(key="wrong"), json=_next_body())

        assert client.post(NEXT, headers=_headers(), json=_next_body()).status_code == 200

    def test_a_linked_nodes_key_opens_nothing_else(self, client):
        assert client.get("/api/nodes", headers=_headers()).status_code == 401


class TestMalformed:
    @pytest.mark.parametrize(
        "body",
        [b"", b"nonsense", b"[1]", b"[" * 30000, b"x" * (2 * 1024 * 1024)],
        ids=["empty", "not-json", "not-an-object", "deeply-nested", "too-large"],
    )
    @pytest.mark.parametrize("url", [NEXT, BYE])
    def test_a_body_that_is_not_one(self, client, url, body):
        response = client.post(url, headers=_headers(), data=body, content_type="application/json")

        assert _error(response) == (400, wire.KIND_REQUEST)

    @pytest.mark.parametrize(
        "changes",
        [
            {"link": "1"},
            {"link": True},
            {"process": ""},
            {"process": 5},
            {"process": "p" * 65},
            {"got": "abc"},
            {"got": [1]},
            {"got": ["a" * 65]},
            {"got": ["a"] * 1001},
            {"app_url": None},
            {"app_url": "ftp://nas"},
            {"app_url": "http://user:pw@nas"},
        ],
    )
    def test_a_field_of_a_request_for_messages(self, client, changes):
        response = client.post(NEXT, headers=_headers(), json=_next_body(**changes))

        assert _error(response) == (400, wire.KIND_REQUEST)

    @pytest.mark.parametrize(
        "headers",
        [
            _piece_headers(process=""),
            _piece_headers(piece="-1"),
            _piece_headers(piece="one"),
            _piece_headers(piece="9" * 20),
            _piece_headers(last="yes"),
            _piece_headers(status=None),
            _piece_headers(status="99"),
            _piece_headers(status="ok"),
        ],
        ids=["no-process", "negative", "not-a-number", "huge", "last", "no-status", "status-99", "status-text"],
    )
    def test_a_header_of_a_piece(self, client, headers):
        response = client.post(f"{wire.ROUTE_ANSWER}/abc", headers=headers, data=b"{}")

        assert _error(response) == (400, wire.KIND_REQUEST)

    def test_a_piece_over_the_piece_size(self, client):
        response = client.post(f"{wire.ROUTE_ANSWER}/abc", headers=_piece_headers(), data=b"x" * (wire.PIECE_BYTES + 1))

        assert _error(response) == (400, wire.KIND_REQUEST)


class TestNodesPageRoutes:
    """The Nodes page asks a linked node through the link."""

    def test_its_log(self, client, auth_headers):
        response = client.get(f"/api/nodes/{NODE}/log", headers=auth_headers)

        assert response.status_code == 502
        assert "gaming-pc isn't calling this app" in response.get_json()["error"]

    def test_its_access_test(self, client, auth_headers, tmp_path):
        folder = tmp_path / "Movies"
        folder.mkdir()
        (folder / "a.mkv").write_bytes(b"x")
        library = {"id": "1", "name": "Movies", "remote_paths": [str(folder)], "enabled": True}
        server = {"id": "p", "type": "plex", "name": "Home", "enabled": True, "libraries": [library]}
        get_settings_manager().set("media_servers", [{**server, "url": "http://p:32400"}])
        rows = [{"app_prefix": str(folder), "node_prefix": "/media"}]

        response = client.post(f"/api/nodes/{NODE}/test-access", headers=auth_headers, json={"path_mappings": rows})

        assert response.status_code == 502
        assert "gaming-pc isn't calling this app" in response.get_json()["error"]

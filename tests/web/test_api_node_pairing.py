"""The routes of pairing: the dialog's two, the one a node calls, and what a linked node changes on the Nodes page."""

from __future__ import annotations

import pytest

from media_preview_generator.nodes import protocol
from media_preview_generator.nodes import registry as reg
from media_preview_generator.nodes.link import pairing, wire
from media_preview_generator.nodes.link.hub import set_links
from media_preview_generator.nodes.settings import default_record
from media_preview_generator.web.routes import api_node_pairing, api_nodes
from media_preview_generator.web.settings_manager import get_settings_manager
from tests.helpers.sign_in import sign_in
from tests.nodes.link_hub_fakes import ask, fake_links

SHARED_FLASK_APP = True
APP_VERSION = "5.7.0"
CALLED_AT = 1234.5


class FakeRegistry:
    gpus: tuple = ()

    def report_unavailable(self, node_id):
        pass

    def details(self, node_id):
        if not self.gpus:
            return None
        return type("Details", (), {"gpus": self.gpus})()


def _sm():
    return get_settings_manager()


@pytest.fixture
def links():
    made, _clock = fake_links(wall_clock=lambda: CALLED_AT)
    set_links(made)
    yield made
    set_links(None)


@pytest.fixture
def registry(monkeypatch):
    fake = FakeRegistry()
    monkeypatch.setattr(pairing, "get_registry", lambda: fake)
    monkeypatch.setattr(api_node_pairing, "get_registry", lambda: fake)
    return fake


@pytest.fixture
def app(flask_app, links, registry, monkeypatch):
    for module in (pairing, api_node_pairing, api_nodes):
        monkeypatch.setattr(module, "app_version", lambda: APP_VERSION)
    monkeypatch.setattr(protocol, "build_sha", lambda: "")
    pairing.set_pairings(pairing.Pairings())
    yield flask_app
    pairing.set_pairings(None)


@pytest.fixture
def user(app):
    """A signed-in browser. CSRF is off, so it can post without a page's token."""
    app.config["WTF_CSRF_ENABLED"] = False
    _sm().complete_setup()
    client = app.test_client()
    sign_in(client)
    return client


@pytest.fixture
def node(app):
    """A caller with no session, no token and no CSRF token, with the CSRF guard on."""
    app.config["WTF_CSRF_ENABLED"] = True
    return app.test_client()


def _hello(shown, /, **fields):
    return {
        "link": wire.LINK_VERSION,
        "code": shown,
        "node_uid": "uid-1",
        "process": "p-1",
        "name": "gaming-pc",
        "version": APP_VERSION,
        "build": "",
        "roles": ["worker"],
        **fields,
    }


def _new_code():
    return pairing.get_pairings().offer(None)


class TestMakingACode:
    def test_answers_with_what_the_command_needs(self, user, monkeypatch):
        monkeypatch.setenv("PUID", "99")
        monkeypatch.setenv("PGID", "100")

        resp = user.post("/api/nodes/pairing", json={})

        body = resp.get_json()
        assert resp.status_code == 201
        assert sorted(body) == ["code", "expires_at", "id", "pgid", "puid", "released", "version"]
        assert wire.clean_code(body["code"])
        assert (body["version"], body["released"], body["puid"], body["pgid"]) == (APP_VERSION, True, 99, 100)
        assert body["expires_at"] > 1_700_000_000

    def test_a_dev_build_is_not_released(self, user, monkeypatch):
        monkeypatch.setattr(api_node_pairing, "app_version", lambda: "5.7.1.dev3")

        assert user.post("/api/nodes/pairing").get_json()["released"] is False

    @pytest.mark.parametrize(("body", "status"), [({"node_id": "nope"}, 404), ({"node_id": 5}, 400), ([1], 400)])
    def test_refuses_what_it_cannot_make_one_for(self, user, body, status):
        assert user.post("/api/nodes/pairing", json=body).status_code == status

    @pytest.mark.parametrize(("method", "url"), [("post", "/api/nodes/pairing"), ("get", "/api/nodes/pairing/x")])
    def test_needs_a_sign_in(self, node, method, url):
        node.application.config["WTF_CSRF_ENABLED"] = False

        assert getattr(node, method)(url).status_code == 401


class TestTheDialogsState:
    def test_follows_the_node(self, user, links, registry):
        made = user.post("/api/nodes/pairing", json={}).get_json()
        url = f"/api/nodes/pairing/{made['id']}"
        assert user.get(url).get_json() == {
            "state": "waiting",
            "kind": "",
            "message": "",
            "node_id": "",
            "name": "",
            "gpu": "",
            "was_here": False,
        }

        joined = user.post(wire.ROUTE_PAIR, json=_hello(made["code"])).get_json()
        ask(links, node=joined["node_id"])

        connected = user.get(url).get_json()
        assert connected == {
            "state": "connected",
            "kind": "",
            "message": "",
            "node_id": joined["node_id"],
            "name": "gaming-pc",
            "gpu": "",
            "was_here": False,
        }
        registry.gpus = ({"status": "failed", "name": "Old"}, {"status": "ok", "name": "NVIDIA RTX 3060"})
        assert user.get(url).get_json()["gpu"] == "NVIDIA RTX 3060"

    def test_names_the_node_a_code_is_for(self, user):
        record = default_record(name="nuc", url="http://nuc:9494", key="k")
        _sm().update_nodes([record])

        made = user.post("/api/nodes/pairing", json={"node_id": record["id"]}).get_json()

        state = user.get(f"/api/nodes/pairing/{made['id']}").get_json()
        assert (state["state"], state["node_id"], state["name"]) == ("waiting", record["id"], "nuc")


class TestPair:
    @pytest.mark.parametrize("setup_complete", [False, True], ids=["before-setup", "after-setup"])
    def test_a_right_code_needs_no_sign_in(self, node, monkeypatch, setup_complete):
        monkeypatch.setattr(type(_sm()), "is_setup_complete", lambda self: setup_complete)
        offer = _new_code()

        resp = node.post(wire.ROUTE_PAIR, json=_hello(offer.code.lower()))

        [record] = _sm().nodes
        assert resp.status_code == 200
        assert resp.get_json() == {"node_id": record["id"], "key": record["key"]}

    def test_a_right_code_works_with_proxy_sign_in(self, node, monkeypatch):
        monkeypatch.setenv("AUTH_METHOD", "proxy")
        monkeypatch.setenv("AUTH_PROXY_SECRET", "s" * 32)

        assert node.post(wire.ROUTE_PAIR, json=_hello(_new_code().code)).status_code == 200

    def test_wrong_and_used_codes_get_one_answer(self, node):
        used = _new_code()
        node.post(wire.ROUTE_PAIR, json=_hello(used.code))

        answers = [
            node.post(wire.ROUTE_PAIR, json=_hello(code, node_uid="uid-2", version="0.0.1"))
            for code in ("AAAA-AAAA", "nonsense", used.code)
        ]

        expected = wire.error_body(wire.KIND_CODE, wire.CODE_GONE)
        assert [(a.status_code, a.get_json()) for a in answers] == [(403, expected)] * 3

    def test_wrong_codes_are_slowed_down_apart_from_wrong_tokens(self, node):
        offer = _new_code()
        statuses = [node.post(wire.ROUTE_PAIR, json=_hello("AAAA-AAAA")).status_code for _ in range(10)]

        resp = node.post(wire.ROUTE_PAIR, json=_hello(offer.code))

        assert statuses == [403] * 10
        assert resp.status_code == 429
        assert resp.get_json()["error"]["kind"] == wire.KIND_RATE_LIMITED
        assert _sm().nodes == []
        # The count of wrong access tokens is its own.
        assert node.get("/api/nodes", headers={"X-Auth-Token": "wrong"}).status_code == 401

    def test_a_refusal_after_a_right_code_is_sent_as_its_kind(self, node):
        resp = node.post(wire.ROUTE_PAIR, json=_hello(_new_code().code, roles=["plex_db"]))

        assert resp.status_code == 409
        assert resp.get_json() == wire.error_body(wire.KIND_ROLE, wire.PLEX_DB_NODE)

    @pytest.mark.parametrize(
        "fields",
        [
            {"link": "1"},
            {"link": True},
            {"code": 5},
            {"code": None},
            {"node_uid": ""},
            {"node_uid": 7},
            {"node_uid": "u" * 101},
            {"node_uid": "a\ud800"},
            {"process": ""},
            {"process": ["p"]},
            {"name": None},
            {"name": "n" * 501},
            {"version": ""},
            {"version": "v" * 65},
            {"version": "5.7\n0"},
            {"build": None},
            {"build": "b" * 101},
            {"roles": "worker"},
            {"roles": []},
            {"roles": [1]},
            {"roles": [{}]},
            {"roles": ["worker"] * 9},
        ],
    )
    def test_a_malformed_field_is_a_bad_request(self, node, fields):
        resp = node.post(wire.ROUTE_PAIR, json=_hello(_new_code().code, **fields))

        assert resp.status_code == 400
        assert resp.get_json()["error"]["kind"] == wire.KIND_REQUEST
        assert _sm().nodes == []

    @pytest.mark.parametrize(
        "body",
        [b"", b"not json", b"[1]", b'"x"', b"[" * 5000, b'{"name": "' + b"n" * 20000 + b'"}'],
        ids=["empty", "text", "list", "string", "deeply-nested", "too-large"],
    )
    def test_a_malformed_body_is_a_bad_request(self, node, body):
        resp = node.post(wire.ROUTE_PAIR, data=body, content_type="application/json")

        assert resp.status_code == 400
        assert resp.get_json()["error"]["kind"] == wire.KIND_REQUEST


class TestALinkedNodeOnTheNodesPage:
    @pytest.fixture
    def saved(self, user, monkeypatch):
        linked = default_record(name="gaming-pc", key="k1", node_uid="uid-1", connects="node")
        plain = default_record(name="nuc", url="http://nuc:9494", key="k2")
        _sm().update_nodes([linked, plain])
        reg.set_registry(reg.NodeRegistry(client_factory=lambda record: None, attempt_gap_s=0.0))
        monkeypatch.setattr(reg.NodeRegistry, "report_unavailable", lambda self, node_id: None)
        monkeypatch.setattr(reg.NodeRegistry, "details", lambda self, node_id: None)
        return linked, plain

    def test_its_row_says_how_it_connects(self, user, links, saved):
        linked, plain = saved
        ask(links, node=linked["id"])

        rows = {row["id"]: row for row in user.get("/api/nodes").get_json()["nodes"]}

        assert (rows[linked["id"]]["connects"], rows[linked["id"]]["last_called"]) == ("node", CALLED_AT)
        assert (rows[plain["id"]]["connects"], rows[plain["id"]]["last_called"]) == ("address", None)

    def test_name_switch_and_mappings_can_be_changed(self, user, saved):
        linked, _ = saved
        rows = [{"app_prefix": "/media", "node_prefix": "/mnt"}]

        resp = user.put(f"/api/nodes/{linked['id']}", json={"name": "den", "enabled": False, "path_mappings": rows})

        assert resp.status_code == 200
        record = _sm().nodes[0]
        assert (record["name"], record["enabled"], record["path_mappings"]) == ("den", False, rows)
        assert (record["connects"], record["url"], record["key"]) == ("node", "", "k1")

    @pytest.mark.parametrize("body", [{"url": "http://x:9494"}, {"url": ""}, {"key": "new"}, {"key": "****"}], ids=str)
    def test_it_has_no_address_or_key_to_change(self, user, saved, body):
        linked, _ = saved
        before = _sm().nodes

        resp = user.put(f"/api/nodes/{linked['id']}", json=body)

        assert resp.status_code == 400
        assert _sm().nodes == before

    def test_removing_it_ends_its_link(self, user, links, saved):
        linked, plain = saved
        ask(links, node=linked["id"])

        assert user.delete(f"/api/nodes/{plain['id']}").status_code == 200
        assert links.connected(linked["id"])
        assert user.delete(f"/api/nodes/{linked['id']}").status_code == 200
        assert not links.connected(linked["id"])

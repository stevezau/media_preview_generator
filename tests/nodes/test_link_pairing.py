"""Codes and what a node that shows one gets (``nodes.link.pairing``)."""

from __future__ import annotations

import copy
import json
import threading
from pathlib import Path

import pytest

from media_preview_generator.nodes import protocol
from media_preview_generator.nodes.link import pairing, wire
from media_preview_generator.nodes.link.hub import set_links
from media_preview_generator.nodes.settings import default_record
from media_preview_generator.web.settings_manager import get_settings_manager
from tests.nodes.link_hub_fakes import PROCESS, ask, fake_links

SHARED_FLASK_APP = True
APP_VERSION = "5.7.0"
BUILD = "a" * 40
CALLED_AT = 5000.0


class FakeRegistry:
    def __init__(self):
        self.reported: list[str] = []

    def report_unavailable(self, node_id):
        self.reported.append(node_id)


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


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
    return fake


@pytest.fixture
def forgotten_capability(monkeypatch):
    seen: list[str] = []
    monkeypatch.setattr("media_preview_generator.markers.inspect.forget_node_capability", seen.append)
    return seen


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def codes(flask_app, links, registry, forgotten_capability, clock, monkeypatch):
    monkeypatch.setattr(pairing, "app_version", lambda: APP_VERSION)
    monkeypatch.setattr(protocol, "build_sha", lambda: BUILD)
    return pairing.Pairings(clock=clock)


def _sm():
    return get_settings_manager()


def _hello(shown, /, **fields):
    values = {
        "link": wire.LINK_VERSION,
        "code": wire.clean_code(shown),
        "node_uid": "uid-1",
        "process": "p-1",
        "name": "gaming-pc",
        "version": APP_VERSION,
        "build": BUILD,
        "roles": ("worker",),
        **fields,
    }
    return pairing.Hello(**values)


def _by_address(**fields):
    record = default_record(
        name="nuc",
        url="http://nuc:9494",
        key="old-key",
        node_uid="uid-1",
        enabled=False,
        path_mappings=[{"app_prefix": "/media", "node_prefix": "/mnt"}],
        **fields,
    )
    _sm().update_nodes([record])
    return _sm().nodes[0]


def _linked(**fields):
    record = default_record(name="gaming-pc", key="old-key", node_uid="uid-1", connects="node", **fields)
    _sm().update_nodes([record])
    return _sm().nodes[0]


def _refusal(codes, hello):
    with pytest.raises(pairing.Refused) as refused:
        codes.join(hello)
    return refused.value


class TestANewNode:
    def test_is_saved_with_a_key_of_its_own(self, codes, registry, forgotten_capability):
        offer = codes.offer(None)

        joined = codes.join(_hello(offer.code))

        [record] = _sm().nodes
        assert record == {
            "id": joined.node_id,
            "node_uid": "uid-1",
            "name": "gaming-pc",
            "url": "",
            "key": joined.key,
            "enabled": True,
            "path_mappings": [],
            "added_at": record["added_at"],
            "connects": "node",
        }
        assert len(joined.key) >= 40
        assert registry.reported == [joined.node_id]
        assert forgotten_capability == [joined.node_id]

    def test_reads_as_connected_once_it_has_called_with_its_key(self, codes, links, clock):
        offer = codes.offer(None)
        joined = codes.join(_hello(offer.code))
        assert codes.state(offer.id)["state"] == "waiting"

        ask(links, node=joined.node_id)

        clock.now += wire.CODE_TTL_S
        assert codes.state(offer.id) == {
            "state": "connected",
            "kind": "",
            "message": "",
            "node_id": joined.node_id,
            "was_here": False,
        }

    def test_a_code_whose_node_never_called_runs_out(self, codes, clock):
        offer = codes.offer(None)
        codes.join(_hello(offer.code))

        clock.now += wire.CODE_TTL_S

        assert codes.state(offer.id)["state"] == "expired"

    def test_two_codes_give_two_keys(self, codes):
        first = codes.join(_hello(codes.offer(None).code))
        second = codes.join(_hello(codes.offer(None).code, node_uid="uid-2"))

        assert first.key != second.key
        assert [n["name"] for n in _sm().nodes] == ["gaming-pc", "gaming-pc 2"]

    def test_neither_the_code_nor_the_key_is_logged(self, codes, loguru_caplog):
        offer = codes.offer(None)
        _refusal(codes, _hello(offer.code, version="5.6.1"))

        joined = codes.join(_hello(offer.code))

        logged = loguru_caplog.text
        assert "gaming-pc" in logged
        for secret in (offer.code, wire.clean_code(offer.code), joined.key):
            assert secret not in logged


class TestTheCode:
    def test_waits_until_it_is_used(self, codes):
        offer = codes.offer(None)

        assert codes.state(offer.id)["state"] == "waiting"
        assert codes.knows(wire.clean_code(offer.code), "uid-1")

    @pytest.mark.parametrize("code", ["", "AAAAAAAA"])
    def test_a_wrong_one_is_refused(self, codes, code):
        codes.offer(None)

        assert codes.knows(code, "uid-1") is False
        assert _refusal(codes, _hello(code, code=code)).kind == wire.KIND_CODE
        assert _sm().nodes == []

    def test_ends_after_30_minutes(self, codes, clock):
        offer = codes.offer(None)
        clock.now += wire.CODE_TTL_S

        assert codes.knows(wire.clean_code(offer.code), "uid-1") is False
        assert _refusal(codes, _hello(offer.code)).message == wire.CODE_GONE
        assert codes.state(offer.id)["state"] == "expired"

    def test_an_unknown_id_has_expired(self, codes):
        assert codes.state("no-such-id")["state"] == "expired"

    def test_only_the_20_newest_are_kept(self, codes):
        offers = [codes.offer(None) for _ in range(21)]

        assert codes.state(offers[0].id)["state"] == "expired"
        assert not codes.knows(wire.clean_code(offers[0].code), "uid-1")
        assert [codes.state(o.id)["state"] for o in offers[1:]] == ["waiting"] * 20

    def test_the_same_machine_gets_the_same_key_until_it_first_calls(self, codes, links):
        offer = codes.offer(None)
        first = codes.join(_hello(offer.code))

        assert codes.join(_hello(offer.code)) == first
        assert len(_sm().nodes) == 1

        ask(links, node=first.node_id)
        assert codes.knows(wire.clean_code(offer.code), "uid-1") is False
        assert _refusal(codes, _hello(offer.code)).kind == wire.KIND_CODE

    def test_a_used_one_is_wrong_for_another_machine(self, codes):
        offer = codes.offer(None)
        codes.join(_hello(offer.code))

        assert codes.knows(wire.clean_code(offer.code), "uid-2") is False
        assert _refusal(codes, _hello(offer.code, node_uid="uid-2")).kind == wire.KIND_CODE

    @pytest.mark.parametrize("change", ["removed", "new key"])
    def test_a_used_one_is_wrong_once_its_node_changed(self, codes, change):
        offer = codes.offer(None)
        codes.join(_hello(offer.code))
        _sm().update_nodes([] if change == "removed" else [{**_sm().nodes[0], "key": "other"}])

        assert _refusal(codes, _hello(offer.code)).kind == wire.KIND_CODE

    def test_two_machines_racing_for_it_give_one_node(self, codes, monkeypatch):
        offer = codes.offer(None)
        sm = _sm()
        saving, saved = threading.Event(), sm.update_nodes

        def slow_save(nodes):
            saving.set()
            threading.Event().wait(0.1)
            return saved(nodes)

        monkeypatch.setattr(sm, "update_nodes", slow_save)
        results: dict[str, object] = {}

        def join(uid):
            try:
                results[uid] = codes.join(_hello(offer.code, node_uid=uid))
            except pairing.Refused as exc:
                results[uid] = exc.kind

        first = threading.Thread(target=join, args=("uid-1",))
        first.start()
        assert saving.wait(5)
        join("uid-2")
        first.join(5)

        assert results["uid-2"] == wire.KIND_CODE
        assert [n["node_uid"] for n in sm.nodes] == ["uid-1"]

    @pytest.mark.parametrize("error", [ValueError("nuc: bad"), OSError("disk full")])
    def test_stays_usable_when_the_save_fails(self, codes, registry, monkeypatch, error):
        before = _by_address()
        offer = codes.offer(None)

        def fail(nodes):
            raise error

        with monkeypatch.context() as broken:
            broken.setattr(_sm(), "update_nodes", fail)
            assert _refusal(codes, _hello(offer.code)).kind == wire.KIND_BUSY
        assert _sm().nodes == [before]
        assert registry.reported == []
        assert codes.state(offer.id)["state"] == "refused"

        assert codes.join(_hello(offer.code)).node_id == before["id"]


class TestRefusalsAfterARightCode:
    @pytest.mark.parametrize(
        ("fields", "kind", "message"),
        [
            (
                {"version": "5.6.1"},
                wire.KIND_VERSION,
                "This node is 5.6.1 and the app is 5.7.0. Run 5.7.0 on the node.",
            ),
            ({"build": "b" * 40}, wire.KIND_BUILD, pairing.OTHER_BUILD),
            (
                {"link": 2, "version": "5.8.0"},
                wire.KIND_LINK_VERSION,
                "This node is 5.8.0 and the app is 5.7.0. Run 5.7.0 on the node.",
            ),
            ({"roles": ("worker", "plex_db")}, wire.KIND_ROLE, wire.PLEX_DB_NODE),
            ({"roles": ("plex_db",)}, wire.KIND_ROLE, wire.PLEX_DB_NODE),
        ],
    )
    def test_is_told_to_the_node_and_the_dialog(self, codes, fields, kind, message):
        offer = codes.offer(None)

        refused = _refusal(codes, _hello(offer.code, **fields))

        assert (refused.kind, refused.message) == (kind, message)
        assert codes.state(offer.id) == {
            "state": "refused",
            "kind": kind,
            "message": message,
            "node_id": "",
            "was_here": False,
        }
        assert _sm().nodes == []
        assert codes.join(_hello(offer.code)).node_id == _sm().nodes[0]["id"]
        assert codes.state(offer.id)["state"] == "waiting"

    def test_two_dev_builds_are_told_apart_by_their_builds(self, codes, monkeypatch):
        monkeypatch.setattr(pairing, "app_version", lambda: "5.7.1.dev5")

        refused = _refusal(codes, _hello(codes.offer(None).code, version="5.7.1.dev3"))

        assert (refused.kind, refused.message) == (wire.KIND_BUILD, pairing.OTHER_BUILD)


class TestAMachineTheAppAlreadyHas:
    def test_is_moved_and_keeps_everything_else(self, codes, registry, forgotten_capability):
        before = _by_address()
        path = Path(_sm().config_dir) / "settings.json"
        file_before = json.loads(path.read_text())
        offer = codes.offer(None)

        joined = codes.join(_hello(offer.code, name="other-name"))

        file_after = json.loads(path.read_text())
        expected = copy.deepcopy(file_before)
        expected["nodes"][0].update(connects="node", url="", key=joined.key)
        expected["nodes_revision"] = file_after["nodes_revision"]
        assert file_after == expected
        assert joined.node_id == before["id"]
        assert codes.state(offer.id)["was_here"] is True
        assert registry.reported == [before["id"]]
        assert forgotten_capability == [before["id"]]

    def test_a_copy_of_one_that_is_connected_is_refused(self, codes, links):
        before = _linked()
        ask(links, node=before["id"])
        offer = codes.offer(None)

        refused = _refusal(codes, _hello(offer.code))

        assert (refused.kind, refused.message) == (wire.KIND_OTHER_MACHINE, wire.other_machine(before["name"]))
        assert _sm().nodes == [before]
        links.bye(before["id"], PROCESS)
        assert codes.join(_hello(offer.code)).node_id == before["id"]

    @pytest.mark.parametrize("enabled", [True, False])
    @pytest.mark.parametrize("for_node", [False, True], ids=["add-node", "this-node"])
    def test_is_not_switched_while_a_plex_server_names_it_for_its_database(self, codes, for_node, enabled):
        before = _by_address()
        agent = {"enabled": enabled, "node_id": before["id"]}
        _sm().set("media_servers", [{"id": "p", "type": "plex", "name": "Home", "markers": {"plex": {"agent": agent}}}])
        offer = codes.offer(before["id"] if for_node else None)

        refused = _refusal(codes, _hello(offer.code))

        assert (refused.kind, refused.message) == (wire.KIND_ROLE, wire.PLEX_DB_NODE)
        assert _sm().nodes == [before]


class TestACodeForOneNode:
    def test_by_address_takes_its_own_machine(self, codes):
        before = _by_address()

        joined = codes.join(_hello(codes.offer(before["id"]).code))

        assert joined.node_id == before["id"]
        assert _sm().nodes[0]["connects"] == "node"

    def test_by_address_refuses_another_machine(self, codes):
        before = _by_address()

        refused = _refusal(codes, _hello(codes.offer(before["id"]).code, node_uid="uid-2"))

        assert (refused.kind, refused.message) == (
            wire.KIND_OTHER_NODE,
            "This code is for nuc. Use Add node for a new one.",
        )
        assert _sm().nodes == [before]

    def test_by_address_with_no_known_id_takes_any_machine(self, codes):
        record = default_record(name="nuc", url="http://nuc:9494", key="old-key")
        _sm().update_nodes([record])

        codes.join(_hello(codes.offer(record["id"]).code, node_uid="uid-9"))

        assert _sm().nodes[0]["node_uid"] == "uid-9"

    def test_new_command_replaces_the_machine(self, codes, links):
        before = _linked()
        ask(links, node=before["id"])
        offer = codes.offer(before["id"])

        joined = codes.join(_hello(offer.code, node_uid="uid-2"))

        [record] = _sm().nodes
        assert (record["id"], record["node_uid"], record["name"]) == (before["id"], "uid-2", "gaming-pc")
        assert joined.key != "old-key"
        assert not links.connected(before["id"])
        assert codes.join(_hello(offer.code, node_uid="uid-2")) == joined
        assert codes.state(offer.id)["was_here"] is True

    def test_new_command_refuses_a_machine_that_is_another_node(self, codes):
        before = _linked()
        other = default_record(name="nuc", url="http://nuc:9494", key="k", node_uid="uid-2")
        _sm().update_nodes([before, other])
        saved = _sm().nodes

        refused = _refusal(codes, _hello(codes.offer(before["id"]).code, node_uid="uid-2"))

        assert refused.kind == wire.KIND_OTHER_NODE
        assert _sm().nodes == saved

    def test_is_gone_with_its_node(self, codes):
        before = _by_address()
        offer = codes.offer(before["id"])
        _sm().update_nodes([])

        assert _refusal(codes, _hello(offer.code)).kind == wire.KIND_CODE
        assert _sm().nodes == []

"""What follows a change to a node (``nodes.switch``) and the route a linked node flips its own switch with."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from media_preview_generator.nodes import switch
from media_preview_generator.nodes.link import wire
from media_preview_generator.web.settings_manager import get_settings_manager

pytest_plugins = ["tests.helpers.node_link_fixtures"]

KEY = "link-key-of-the-first-node-0123456789"
OTHER_KEY = "link-key-of-the-other-node-0123456789"


def _record(node_id: str, key: str, **fields) -> dict:
    return {
        "id": node_id,
        "name": f"box-{node_id}",
        "url": "",
        "key": key,
        "connects": "node",
        "enabled": True,
        "path_mappings": [],
        **fields,
    }


@pytest.fixture
def changed(monkeypatch):
    """What the app was told to act on: the nodes checked again, and those whose cached answers were dropped."""
    seen: list[tuple[str, str]] = []
    registry = SimpleNamespace(report_unavailable=lambda i: seen.append(("registry", i)))
    monkeypatch.setattr(switch, "get_registry", lambda: registry)
    monkeypatch.setattr(
        "media_preview_generator.markers.inspect.forget_node_capability", lambda i: seen.append(("markers", i))
    )
    return seen


@pytest.fixture
def two_nodes(flask_app):
    get_settings_manager().update_nodes([_record("n1", KEY), _record("n2", OTHER_KEY)])


def _enabled() -> list[bool]:
    return [n["enabled"] for n in get_settings_manager().nodes]


class TestSetEnabled:
    @pytest.mark.parametrize("enabled", [False, True], ids=["pause", "resume"])
    def test_it_saves_the_switch_and_acts_on_it(self, two_nodes, changed, enabled):
        switch.set_enabled("n1", not enabled, "in a test")
        changed.clear()

        assert switch.set_enabled("n1", enabled, "in a test") is True

        assert _enabled() == [enabled, True]
        assert changed == [("registry", "n1"), ("markers", "n1")]

    def test_the_value_it_has_is_not_written_again(self, two_nodes, changed):
        revision = get_settings_manager().nodes_revision

        assert switch.set_enabled("n1", True, "in a test") is True

        assert get_settings_manager().nodes_revision == revision
        assert changed == []

    def test_a_node_that_is_gone(self, two_nodes, changed):
        assert switch.set_enabled("nope", False, "in a test") is False
        assert changed == []


class TestAfterChange:
    @pytest.mark.parametrize(
        ("field", "value"),
        [("url", "http://new:9494"), ("key", "k2"), ("path_mappings", [{"app_prefix": "/a"}]), ("enabled", False)],
    )
    def test_a_change_of_how_it_is_reached_or_used_has_the_app_act(self, changed, field, value):
        before = _record("n1", KEY)

        switch.after_change(before, {**before, field: value}, "in a test")

        assert changed == [("registry", "n1"), ("markers", "n1")]

    @pytest.mark.parametrize("name", ["box-n1", "den"], ids=["no-change", "renamed"])
    def test_another_name_changes_nothing_about_it(self, changed, loguru_caplog, name):
        before = _record("n1", KEY)

        switch.after_change(before, {**before, "name": name}, "in a test")

        assert changed == []
        assert "Paused" not in loguru_caplog.text and "Resumed" not in loguru_caplog.text


class TestTheRoute:
    def _post(self, flask_app, body: object, *, key: str = KEY, node_id: str = "n1"):
        headers = {"Authorization": f"Bearer {key}", wire.NODE_HEADER: node_id}
        return flask_app.test_client().post(wire.ROUTE_ENABLED, json=body, headers=headers)

    @pytest.mark.parametrize(("enabled", "word"), [(False, "Paused"), (True, "Resumed")], ids=["pause", "resume"])
    def test_it_flips_its_own_node_and_logs_it(self, flask_app, two_nodes, changed, loguru_caplog, enabled, word):
        switch.set_enabled("n1", not enabled, "in a test")

        response = self._post(flask_app, {"link": wire.LINK_VERSION, "enabled": enabled})

        assert response.status_code == 200 and response.get_json() == {"enabled": enabled}
        assert _enabled() == [enabled, True]
        assert f"{word} box-n1 from its own machine" in loguru_caplog.text
        assert KEY not in loguru_caplog.text

    def test_a_key_opens_no_other_node(self, flask_app, two_nodes, changed):
        response = self._post(flask_app, {"link": wire.LINK_VERSION, "enabled": False}, node_id="n2")

        assert response.status_code == 401 and response.get_json()["error"]["kind"] == wire.KIND_AUTH
        assert _enabled() == [True, True]

    def test_the_access_token_does_not_open_it(self, flask_app, two_nodes, changed):
        from media_preview_generator.web.auth import get_auth_token

        response = flask_app.test_client().post(
            wire.ROUTE_ENABLED,
            json={"link": wire.LINK_VERSION, "enabled": False},
            headers={"X-Auth-Token": get_auth_token()},
        )

        assert response.status_code == 401
        assert _enabled() == [True, True]

    @pytest.mark.parametrize("value", ["false", 0, None], ids=["text", "number", "missing"])
    def test_anything_but_a_bool_is_refused(self, flask_app, two_nodes, changed, value):
        body = {"link": wire.LINK_VERSION} if value is None else {"link": wire.LINK_VERSION, "enabled": value}

        response = self._post(flask_app, body)

        assert response.status_code == 400 and response.get_json()["error"]["kind"] == wire.KIND_REQUEST
        assert _enabled() == [True, True]

    @pytest.mark.parametrize("paused", [False, True], ids=["running", "paused"])
    def test_next_says_what_the_switch_is_now(self, flask_app, two_nodes, changed, links, monkeypatch, paused):
        def wait(node_id, process, got, app_url, *, generation):
            # Flipped while the request was held.
            if paused:
                switch.set_enabled(node_id, False, "in a test")
            return []

        monkeypatch.setattr(links, "next", wait)
        body = {"link": wire.LINK_VERSION, "process": "p", "app_url": "http://app:8080", "got": []}

        response = flask_app.test_client().post(
            wire.ROUTE_NEXT, json=body, headers={"Authorization": f"Bearer {KEY}", wire.NODE_HEADER: "n1"}
        )

        assert response.get_json() == {"messages": [], "enabled": not paused}

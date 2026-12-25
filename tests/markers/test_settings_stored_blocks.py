"""What one bad value in an Intro & Credits block costs: a posted one is refused, a stored one never takes the rest
along."""

from __future__ import annotations

import copy
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from media_preview_generator.library_health import plex as library_health_plex
from media_preview_generator.loudness.guard import RemoteLoudnessDb, create_loudness_db
from media_preview_generator.markers import settings as ms
from media_preview_generator.markers.publishers import plex_chapters
from media_preview_generator.markers.publishers.plex_remote import AgentClient, RemotePlexDb
from media_preview_generator.servers.base import ServerType
from media_preview_generator.voice.guard import RemoteVoiceDb, create_voice_db

NOT_BOOLEANS = ["false", "true", 0, 1, None]
SOURCE_DEFAULTS = {source["id"]: source["enabled"] for source in ms.DEFAULT_GLOBAL_MARKERS["sources"]}


def _global_block() -> dict:
    """A stored global block whose every switch is the opposite of its default."""
    sources = [{"id": sid, "enabled": not enabled} for sid, enabled in SOURCE_DEFAULTS.items()]
    sources[1] |= {"api_key": "a-key", "share": True, "share_mode": "mine"}
    return {
        "detect": {"intro": False, "credits": False, "recap": True},
        "credits_window": {"tv_s": 600, "movie_s": None},
        "sources": sources,
    }


def _set_source(block: dict, source_id: str, key: str, value: object) -> None:
    next(s for s in block["sources"] if s["id"] == source_id)[key] = value


GLOBAL_SWITCHES = [
    *(
        pytest.param(lambda b, v, t=t: b["detect"].update({t: v}), f"markers.detect.{t}", id=t)
        for t in ("intro", "credits", "recap")
    ),
    *(
        pytest.param(lambda b, v, s=s: _set_source(b, s, "enabled", v), f"markers.sources: {s} enabled", id=s)
        for s in ms.SOURCE_IDS
    ),
    pytest.param(
        lambda b, v: _set_source(b, "theintrodb", "share", v), "markers.sources: theintrodb share", id="share"
    ),
]


@pytest.fixture
def node(tmp_path):
    """The Plex database node ``n1``, as the Nodes page stores it."""
    from media_preview_generator.web.settings_manager import get_settings_manager, reset_settings_manager

    reset_settings_manager()
    record = {
        "id": "n1",
        "node_uid": None,
        "name": "Plex box",
        "url": "http://plex-host.lan:9494",
        "key": "stored-key",
        "enabled": True,
        "path_mappings": [],
        "added_at": "2026-10-15T00:00:00+00:00",
    }
    get_settings_manager(str(tmp_path)).apply_changes(updates={"nodes": [record]})
    yield record
    reset_settings_manager()


def _plex_block(**changes) -> dict:
    """A confirmed Plex server with Intro & Credits on and its database opened by ``n1``."""
    block = {
        "enabled": True,
        "library_ids": ["1"],
        "plex": {
            "db_write_confirmed_at": "2026-09-13T10:00:00+00:00",
            "on_plex_redetect": "keep_plex",
            "agent": {"enabled": True, "node_id": "n1"},
        },
    }
    plex_changes = changes.pop("plex", {})
    return {**block, **changes, "plex": {**block["plex"], **plex_changes}}


class TestPostedSwitches:
    @pytest.mark.parametrize("value", NOT_BOOLEANS)
    @pytest.mark.parametrize(("change", "name"), GLOBAL_SWITCHES)
    def test_a_global_switch_that_is_not_a_boolean_is_refused(self, change, name, value):
        stored = _global_block()
        posted = copy.deepcopy(stored)
        change(posted, value)
        assert ms.validate_global(posted, stored) == (None, f"{name} must be true or false")

    @pytest.mark.parametrize("value", NOT_BOOLEANS)
    @pytest.mark.parametrize("server_type", ["plex", "emby", "jellyfin"])
    def test_a_server_switch_that_is_not_a_boolean_is_refused(self, server_type, value):
        stored = _plex_block() if server_type == "plex" else {"enabled": True, "library_ids": None}
        refused = (None, "markers.enabled must be true or false")
        assert ms.validate_server({**stored, "enabled": value}, server_type, stored) == refused
        assert ms.validate_server({**stored, "enabled": value}, server_type) == refused

    @pytest.mark.parametrize("value", NOT_BOOLEANS)
    def test_a_node_switch_that_is_not_a_boolean_is_refused(self, value):
        posted = _plex_block(plex={"agent": {"enabled": value, "node_id": "n1"}})
        assert ms.validate_server(posted, "plex", _plex_block()) == (
            None,
            "markers.plex.agent.enabled must be true or false",
        )

    @pytest.mark.parametrize(("source_id", "enabled"), SOURCE_DEFAULTS.items())
    def test_a_source_without_the_switch_reads_as_its_own_default(self, source_id, enabled):
        block, err = ms.validate_global({"sources": [{"id": source_id}]}, None)
        assert err == ""
        assert block["sources"][0]["enabled"] is enabled


class TestStoredSwitches:
    @pytest.mark.parametrize("value", NOT_BOOLEANS)
    @pytest.mark.parametrize(("change", "name"), GLOBAL_SWITCHES)
    def test_a_bad_global_switch_reads_as_its_default_and_the_rest_is_kept(self, change, name, value, loguru_caplog):
        stored, expected = _global_block(), _global_block()
        change(stored, value)
        if name.startswith("markers.detect."):
            expected["detect"].update({(kind := name.rsplit(".", 1)[-1]): ms.DEFAULT_GLOBAL_MARKERS["detect"][kind]})
        elif name.endswith(" share"):
            _set_source(expected, "theintrodb", "share", False)
        else:
            source_id = name.split()[1]
            _set_source(expected, source_id, "enabled", SOURCE_DEFAULTS[source_id])
        assert ms.load_global(stored) == ms.load_global(expected)
        assert f"({name} must be true or false)" in loguru_caplog.text
        assert "Ignoring invalid Intro & Credits settings" not in loguru_caplog.text

    @pytest.mark.parametrize("value", NOT_BOOLEANS)
    def test_a_bad_server_switch_reads_as_off_and_the_rest_is_kept(self, node, value):
        loaded = ms.load_server(_plex_block(enabled=value), "plex")
        assert loaded == ms.load_server(_plex_block(enabled=False), "plex")
        assert (loaded.library_ids, loaded.on_plex_redetect, loaded.agent_node_id) == (("1",), "keep_plex", "n1")

    @pytest.mark.parametrize(("value", "used"), [("false", True), ("true", True), (1, True), (0, False), (None, False)])
    def test_a_bad_node_switch_never_turns_a_chosen_node_off_by_guessing(self, node, value, used):
        # Off opens this app's own copy of Plex's database, so only an empty value reads as off.
        loaded = ms.load_server(_plex_block(plex={"agent": {"enabled": value, "node_id": "n1"}}), "plex")
        assert (loaded.enabled, loaded.agent_enabled, loaded.agent_node_id) == (True, used, "n1")

    def test_a_save_elsewhere_in_the_global_block_goes_through(self, client):
        from media_preview_generator.web.settings_manager import get_settings_manager

        stored = _global_block()
        stored["detect"]["intro"] = "false"
        get_settings_manager().set("markers", stored)
        resp = client.post("/api/settings", json={"markers": {"detect": {"recap": False}}})
        assert resp.status_code == 200, resp.get_json()
        saved = get_settings_manager().get("markers")
        assert saved == {**_global_block(), "detect": {"intro": True, "credits": False, "recap": False}}

    def test_a_save_elsewhere_in_the_server_block_goes_through(self, client):
        self._add_jellyfin({"enabled": "true", "library_ids": ["7"]})
        resp = client.put("/api/servers/jf-1", json={"markers": {"library_ids": ["8"]}})
        assert resp.status_code == 200, resp.get_json()
        assert self._saved_markers() == {"enabled": False, "library_ids": ["8"]}

    def test_a_posted_string_is_refused_by_both_routes_and_nothing_is_saved(self, client):
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().set("markers", _global_block())
        resp = client.post("/api/settings", json={"markers": {"detect": {"intro": "false"}}})
        assert (resp.status_code, resp.get_json()) == (400, {"error": "markers.detect.intro must be true or false"})
        assert get_settings_manager().get("markers") == _global_block()

        block = {"enabled": True, "library_ids": None}
        self._add_jellyfin(block)
        resp = client.put("/api/servers/jf-1", json={"markers": {"enabled": "false"}})
        assert resp.status_code == 400 and "markers.enabled must be true or false" in resp.get_json()["error"]
        assert self._saved_markers() == block

    @staticmethod
    def _add_jellyfin(markers: dict) -> None:
        from media_preview_generator.web.settings_manager import get_settings_manager

        entry = {
            "id": "jf-1",
            "type": "jellyfin",
            "name": "Jellyfin",
            "enabled": True,
            "url": "http://jellyfin:8096",
            "auth": {"method": "api_key", "api_key": "k"},
            "libraries": [],
            "path_mappings": [],
            "markers": markers,
        }
        get_settings_manager().set("media_servers", [entry])

    @staticmethod
    def _saved_markers() -> dict:
        from media_preview_generator.web.settings_manager import get_settings_manager

        return get_settings_manager().get("media_servers")[0]["markers"]


# Stored Plex blocks that don't validate for a reason that has nothing to do with the node.
INVALID_PLEX_BLOCKS = [
    pytest.param({"plex": {"db_write_confirmed_at": None}}, id="on-without-a-confirmation"),
    pytest.param({"library_ids": "1"}, id="library-ids-not-a-list"),
    pytest.param({"plex": {"on_plex_redetect": "sometimes"}}, id="unknown-redetect-choice"),
]


@pytest.mark.parametrize("change", INVALID_PLEX_BLOCKS)
class TestNodeOfAnInvalidPlexBlock:
    """Intro & Credits is off then, but everything else that opens Plex's database still goes through the chosen
    node."""

    @staticmethod
    def _config(change: dict, tmp_path) -> SimpleNamespace:
        return SimpleNamespace(
            id="plex-1",
            type=ServerType.PLEX,
            name="Plex",
            markers=_plex_block(**copy.deepcopy(change)),
            output={"plex_config_folder": str(tmp_path / "plex")},
        )

    def test_the_node_is_kept_and_intro_and_credits_is_off(self, node, change):
        loaded = ms.load_server(_plex_block(**copy.deepcopy(change)), "plex")
        assert loaded.enabled is False
        assert (loaded.agent_enabled, loaded.agent_node_id, loaded.agent_url) == (True, "n1", node["url"])

    def test_a_node_switched_off_stays_off(self, node, change):
        block = _plex_block(**copy.deepcopy(change))
        block["plex"]["agent"]["enabled"] = False
        loaded = ms.load_server(block, "plex")
        assert (loaded.agent_enabled, loaded.agent_node_id) == (False, "n1")

    def test_a_node_missing_from_the_nodes_page_is_still_the_one_chosen(self, node, change):
        block = _plex_block(**copy.deepcopy(change))
        block["plex"]["agent"]["node_id"] = "gone"
        loaded = ms.load_server(block, "plex")
        assert (loaded.agent_enabled, loaded.agent_node_id, loaded.agent_url) == (True, "gone", "")

    def test_library_health_opens_the_nodes_database(self, node, change, tmp_path):
        assert isinstance(library_health_plex._open_db(self._config(change, tmp_path)), RemotePlexDb)

    def test_loudness_writes_through_the_node(self, node, change, tmp_path):
        assert isinstance(create_loudness_db(self._config(change, tmp_path), MagicMock()), RemoteLoudnessDb)

    def test_voice_activity_writes_through_the_node(self, node, change, tmp_path):
        assert isinstance(create_voice_db(self._config(change, tmp_path), MagicMock()), RemoteVoiceDb)

    def test_chapter_thumbnails_are_registered_through_the_node(self, node, change, tmp_path, monkeypatch):
        monkeypatch.setattr(plex_chapters, "node_refusal", lambda *_args: None)  # the node was heard from
        server = MagicMock()
        server._connect.return_value.query.return_value = {"machineIdentifier": "plex-a", "version": "1.43.4.12345-abc"}
        backend = plex_chapters._context(server, self._config(change, tmp_path))[0]
        assert isinstance(backend, AgentClient)

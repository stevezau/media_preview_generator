"""Settings schema steps 15 to 24: removed options, workers and remote nodes."""

# ruff: noqa: F811 - imported fixtures

import json
from unittest.mock import patch

import pytest

from media_preview_generator.upgrade import _USER_FACING_NOTES, CURRENT_SCHEMA_VERSION
from tests.helpers.upgrade_settings import (
    _plex_entry,
    settings_manager,  # noqa: F401 - fixtures
)


class TestMigrateToV15:
    def test_seeds_global_and_per_server_blocks(self, settings_manager):
        from media_preview_generator.markers.settings import DEFAULT_GLOBAL_MARKERS, default_server_markers
        from media_preview_generator.upgrade import _migrate_to_v15

        settings_manager.apply_changes(
            updates={
                "media_servers": [
                    {"id": "p1", "type": "plex", "name": "P"},
                    {"id": "j1", "type": "jellyfin", "name": "J"},
                    {"id": "e1", "type": "emby", "name": "E", "markers": {"enabled": False, "library_ids": ["9"]}},
                ]
            }
        )
        notes = _migrate_to_v15(settings_manager)
        assert settings_manager.get("markers") == DEFAULT_GLOBAL_MARKERS
        servers = {s["id"]: s for s in settings_manager.get("media_servers")}
        assert servers["p1"]["markers"] == default_server_markers("plex")
        assert servers["j1"]["markers"] == default_server_markers("jellyfin")
        assert servers["e1"]["markers"] == {"enabled": False, "library_ids": ["9"]}  # untouched
        assert len(notes) == 2

    def test_idempotent(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_to_v15

        settings_manager.apply_changes(updates={"media_servers": [{"id": "p1", "type": "plex", "name": "P"}]})
        _migrate_to_v15(settings_manager)

        # Customise both blocks so the second run can prove it leaves user changes alone, not
        # just that it happens to return no notes.
        customised_markers = {**settings_manager.get("markers"), "detect": {"intro": False, "credits": True}}
        settings_manager.set("markers", customised_markers)
        servers_before = settings_manager.get("media_servers")

        assert _migrate_to_v15(settings_manager) == []
        assert settings_manager.get("markers") == customised_markers
        assert settings_manager.get("media_servers") == servers_before

    def test_no_media_servers_key_only_seeds_global_markers(self, settings_manager):
        from media_preview_generator.markers.settings import DEFAULT_GLOBAL_MARKERS
        from media_preview_generator.upgrade import _migrate_to_v15

        assert settings_manager.get("media_servers") is None  # fresh install: key never set

        notes = _migrate_to_v15(settings_manager)

        assert settings_manager.get("markers") == DEFAULT_GLOBAL_MARKERS
        assert len(notes) == 1
        assert _migrate_to_v15(settings_manager) == []

    def test_schema_chain_from_14_leaves_no_v16_user_note(self, settings_manager):
        # v15 seeds the block without the removed publish rule, so v16 has nothing to tell a new Intro & Credits user.
        from media_preview_generator.upgrade import _migrate_schema

        settings_manager.apply_changes(updates={"_schema_version": 14})
        _migrate_schema(settings_manager)
        assert settings_manager.get("_schema_version") == CURRENT_SCHEMA_VERSION
        assert "publish_when" not in settings_manager.get("markers")
        notice = settings_manager.get("_pending_migration_notice") or {}
        assert notice.get("notes", []) == [_USER_FACING_NOTES[21]]


class TestMigrateToV16:
    """The "Publish when" High/Medium choice was removed: its key goes."""

    BLOCK = {
        "detect": {"intro": True, "credits": True, "recap": False},
        "credits_window": {"tv_s": 600, "movie_s": None},
        "sources": [{"id": "chapters", "enabled": True}, {"id": "theintrodb", "enabled": True, "api_key": "k1"}],
    }

    @pytest.mark.parametrize(
        ("stored", "notes"),
        [
            (
                "high",
                ["v16: removed the Intro & Credits publish rule High; every file is decided at Medium's rules now"],
            ),
            ("medium", []),  # the rules didn't change for this install: no note
        ],
    )
    def test_the_stored_rule_is_dropped_and_everything_else_kept(self, settings_manager, stored, notes):
        from media_preview_generator.upgrade import _migrate_to_v16

        settings_manager.apply_changes(updates={"markers": {**self.BLOCK, "publish_when": stored}})
        assert _migrate_to_v16(settings_manager) == notes
        assert settings_manager.get("markers") == self.BLOCK

    @pytest.mark.parametrize("markers", [None, BLOCK], ids=["no-block", "block-without-the-key"])
    def test_nothing_to_drop_changes_nothing(self, settings_manager, markers):
        from media_preview_generator.upgrade import _migrate_to_v16

        if markers is not None:
            settings_manager.apply_changes(updates={"markers": dict(markers)})
        assert _migrate_to_v16(settings_manager) == []
        assert settings_manager.get("markers") == markers

    def test_the_schema_step_runs_once(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_schema

        settings_manager.apply_changes(
            updates={"_schema_version": 15, "markers": {**self.BLOCK, "publish_when": "high"}}
        )
        _migrate_schema(settings_manager)
        assert settings_manager.get("_schema_version") == CURRENT_SCHEMA_VERSION
        assert settings_manager.get("markers") == self.BLOCK
        assert settings_manager.get("_pending_migration_notice")["notes"] == [_USER_FACING_NOTES[21]]

        # A later start at the current version doesn't run the step again (the version gate).
        settings_manager.apply_changes(updates={"markers": {**self.BLOCK, "publish_when": "high"}})
        _migrate_schema(settings_manager)
        assert settings_manager.get("markers")["publish_when"] == "high"  # untouched now; validate_global ignores it


class TestMigrateToV20:
    """Needs review is gone: every type ends decided or with nothing found; the settings only carry a note."""

    PLEX_WITH_MARKERS_ON = {"id": "p1", "type": "plex", "name": "P", "markers": {"enabled": True, "library_ids": None}}

    def test_it_changes_nothing_but_the_note(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_to_v20

        block = {"detect": {"intro": True, "credits": True, "recap": False}}
        settings_manager.apply_changes(updates={"markers": dict(block), "media_servers": [self.PLEX_WITH_MARKERS_ON]})
        assert len(_migrate_to_v20(settings_manager)) == 1
        assert settings_manager.get("markers") == block
        assert settings_manager.get("media_servers") == [self.PLEX_WITH_MARKERS_ON]

    # Only an install with Intro & Credits on can hold Needs review files; every install has a ``markers`` block since
    # v15, so the note would otherwise reach people who never saw the list.
    @pytest.mark.parametrize(
        "servers",
        [
            None,
            [],
            [{"id": "p1", "type": "plex", "name": "P"}],
            [{"id": "p1", "type": "plex", "markers": {"enabled": False}}],
        ],
        ids=["no-servers-key", "no-servers", "server-without-markers", "markers-off"],
    )
    def test_an_install_without_intro_credits_gets_no_note(self, settings_manager, servers):
        from media_preview_generator.upgrade import _migrate_to_v20

        updates = {"markers": {"detect": {"intro": True, "credits": True, "recap": False}}}
        if servers is not None:
            updates["media_servers"] = servers
        settings_manager.apply_changes(updates=updates)
        assert _migrate_to_v20(settings_manager) == []

    def test_the_upgrade_stamps_the_version_and_tells_the_user_where_needs_review_went(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_schema

        settings_manager.apply_changes(updates={"_schema_version": 19, "media_servers": [self.PLEX_WITH_MARKERS_ON]})
        _migrate_schema(settings_manager)
        assert settings_manager.get("_schema_version") == CURRENT_SCHEMA_VERSION
        assert settings_manager.get("_pending_migration_notice")["notes"] == [
            _USER_FACING_NOTES[20],
            _USER_FACING_NOTES[21],
        ]


_GPU_NO_WORKERS = [{"device": "cuda:0", "name": "GPU", "enabled": True, "workers": 0, "ffmpeg_threads": 2}]


_GPU_DISABLED = [{"device": "cuda:0", "name": "GPU", "enabled": False, "workers": 2, "ffmpeg_threads": 2}]


_GPU_ONE_WORKER = [{"device": "cuda:0", "name": "GPU", "enabled": True, "workers": 1, "ffmpeg_threads": 2}]


class TestMigrateToV19:
    """v19 removes a no-workers auto-pause flag the settings no longer match, and never adds one."""

    def test_a_pause_that_matches_its_flag_is_left_alone(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_to_v19

        settings_manager.apply_changes(
            updates={
                "cpu_threads": 0,
                "gpu_config": _GPU_NO_WORKERS,
                "processing_paused": True,
                "processing_auto_paused": True,
            }
        )
        before = settings_manager.get_all()

        assert _migrate_to_v19(settings_manager) == []
        assert settings_manager.get_all() == before

    @pytest.mark.parametrize(
        ("updates", "reason"),
        [
            ({"processing_paused": False, "cpu_threads": 0, "gpu_config": _GPU_NO_WORKERS}, "not paused"),
            ({"processing_paused": True, "cpu_threads": 2, "gpu_config": _GPU_DISABLED}, "workers configured"),
            ({"processing_paused": True, "cpu_threads": 0, "gpu_config": _GPU_ONE_WORKER}, "GPU workers configured"),
        ],
        ids=["not-paused", "cpu-workers", "gpu-workers"],
    )
    def test_a_stale_flag_a_restored_backup_carries_is_removed(self, settings_manager, updates, reason):
        # The flag is exactly "paused and no workers": one restored from an older settings.json.bak next to a pause
        # that isn't (or no pause at all) would resume the user's own pause on the next save.
        from media_preview_generator.upgrade import _migrate_to_v19
        from media_preview_generator.web.settings_manager import AUTO_PAUSED_KEY

        settings_manager.apply_changes(updates={**updates, AUTO_PAUSED_KEY: True})

        notes = _migrate_to_v19(settings_manager)

        assert settings_manager.get(AUTO_PAUSED_KEY) is None, reason
        assert settings_manager.processing_paused is updates["processing_paused"]
        assert notes == ["v19: removed a no-workers auto-pause flag the settings no longer match"]

    def test_a_gpu_with_no_saved_count_has_no_workers_for_this_step(self, settings_manager):
        # The step has always read it so; the worker groups built from such a file give the GPU one worker.
        from media_preview_generator.upgrade import _migrate_to_v19
        from media_preview_generator.web.settings_manager import AUTO_PAUSED_KEY

        gpus = [{"device": "/dev/dri/renderD128", "enabled": True}]
        settings_manager.apply_changes(
            updates={"processing_paused": True, "cpu_threads": 0, "gpu_config": gpus, AUTO_PAUSED_KEY: True}
        )

        assert _migrate_to_v19(settings_manager) == []
        assert settings_manager.get(AUTO_PAUSED_KEY) is True

    def test_the_schema_step_runs_once(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_schema
        from media_preview_generator.web.settings_manager import AUTO_PAUSED_KEY

        settings_manager.apply_changes(
            updates={
                "_schema_version": 18,
                "processing_paused": True,
                "cpu_threads": 0,
                "gpu_config": _GPU_NO_WORKERS,
            }
        )
        _migrate_schema(settings_manager)
        assert settings_manager.get("_schema_version") == CURRENT_SCHEMA_VERSION
        assert settings_manager.processing_auto_paused is False
        assert settings_manager.processing_pause_reasons == ["manual"]

        # An ambiguous pause stays manual through the full upgrade chain.
        settings_manager.processing_paused = True
        _migrate_schema(settings_manager)
        assert settings_manager.get(AUTO_PAUSED_KEY) is None


class TestMigrateToV23:
    """v23 drops ``max_concurrent_jobs``: workers decide how much runs at once."""

    def test_it_deletes_the_setting_and_says_so_in_plain_words(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_to_v23

        settings_manager.apply_changes(updates={"max_concurrent_jobs": 5, "cpu_threads": 2})

        notes = _migrate_to_v23(settings_manager)

        assert settings_manager.get("max_concurrent_jobs") is None
        assert settings_manager.get("cpu_threads") == 2
        assert notes and notes[0].startswith("v23:")

    def test_it_removes_a_flag_an_earlier_dev_build_left(self, settings_manager):
        from media_preview_generator.upgrade import DECIDE_AGAIN_KEY, _migrate_schema

        settings_manager.apply_changes(updates={"_schema_version": 17, DECIDE_AGAIN_KEY: True})
        _migrate_schema(settings_manager)
        assert settings_manager.get(DECIDE_AGAIN_KEY) is None

    def test_it_changes_nothing_when_the_setting_is_already_gone(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_to_v23

        assert _migrate_to_v23(settings_manager) == []

    def test_the_upgrade_stamps_the_version_and_tells_the_user(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_schema

        settings_manager.apply_changes(updates={"_schema_version": 22, "max_concurrent_jobs": 3})

        _migrate_schema(settings_manager)

        assert settings_manager.get("_schema_version") == CURRENT_SCHEMA_VERSION
        assert settings_manager.get("max_concurrent_jobs") is None
        assert settings_manager.get("_pending_migration_notice")["notes"] == [_USER_FACING_NOTES[23]]


def _agent_of(settings_manager, index: int) -> dict:
    return settings_manager.get("media_servers")[index]["markers"]["plex"]["agent"]


class TestMigrateToV24:
    """v24 moves every Plex helper's address and key into a ``nodes`` record the server points at."""

    HELPER = {"enabled": True, "url": "http://helper.lan:9494/", "token": "helper-key"}

    def test_an_enabled_helper_becomes_a_node_and_the_server_points_at_it(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_to_v24

        settings_manager.apply_changes(updates={"media_servers": [_plex_entry("p1", "Home", self.HELPER)]})

        notes = _migrate_to_v24(settings_manager)

        nodes = settings_manager.get("nodes")
        assert len(nodes) == 1
        node = nodes[0]
        assert (node["name"], node["url"], node["key"], node["enabled"]) == (
            "Plex helper (Home)",
            "http://helper.lan:9494",
            "helper-key",
            True,
        )
        assert node["node_uid"] is None and node["path_mappings"] == [] and node["added_at"]
        # The address and key live only on the node now: the server keeps no copy of the old key.
        assert _agent_of(settings_manager, 0) == {"enabled": True, "node_id": node["id"]}
        assert settings_manager.nodes_revision == 1
        assert notes and notes[0].startswith("v24:")

    def test_a_disabled_helper_with_an_address_keeps_its_node_switched_off(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_to_v24

        agent = {**self.HELPER, "enabled": False}
        settings_manager.apply_changes(updates={"media_servers": [_plex_entry("p1", "Home", agent)]})

        _migrate_to_v24(settings_manager)

        node = settings_manager.get("nodes")[0]
        assert node["enabled"] is False
        assert _agent_of(settings_manager, 0) == {"enabled": False, "node_id": node["id"]}

    @pytest.mark.parametrize(
        "agent",
        [{"enabled": False, "url": "", "token": ""}, {"enabled": False, "url": "http://x:1", "token": ""}],
        ids=["no-address", "no-key"],
    )
    def test_a_block_without_a_helper_points_at_no_node(self, settings_manager, agent):
        from media_preview_generator.upgrade import _migrate_to_v24

        settings_manager.apply_changes(updates={"media_servers": [_plex_entry("p1", "Home", agent)]})

        assert _migrate_to_v24(settings_manager) == []
        assert settings_manager.get("nodes") is None
        assert _agent_of(settings_manager, 0) == {"enabled": False, "node_id": None}

    @pytest.mark.parametrize(
        "agent",
        [
            {"enabled": True, "url": "http://helper.lan:9494", "token": ""},
            {"enabled": True, "url": 9494, "token": "k"},
            {"enabled": True, "url": "plex-host:9494", "token": "k"},
        ],
        ids=["no-key", "int-address", "no-scheme"],
    )
    def test_a_switched_on_helper_that_cant_be_moved_stays_on_with_no_node(self, settings_manager, agent, tmp_path):
        """Before the upgrade nothing was written through it; after it the server is refused "no node", never sent
        to this app's own copy of the Plex database, and a bad address can't lock the nodes list."""
        from media_preview_generator.markers.publishers.plex_remote import AGENT_NO_NODE, RemotePlexDb, plex_database
        from media_preview_generator.markers.settings import load_server
        from media_preview_generator.nodes.settings import default_record
        from media_preview_generator.upgrade import _migrate_to_v24

        settings_manager.apply_changes(updates={"media_servers": [_plex_entry("p1", "Home", agent)]})

        _migrate_to_v24(settings_manager)

        assert settings_manager.get("nodes") is None
        assert _agent_of(settings_manager, 0) == {"enabled": True, "node_id": None}
        settings = load_server(settings_manager.get("media_servers")[0]["markers"], "plex")
        db = plex_database(settings, path_provider=lambda: str(tmp_path / "plex.db"), label="Home")
        assert isinstance(db, RemotePlexDb) and db._client.refusal().agent_state == AGENT_NO_NODE
        settings_manager.update_nodes([default_record(name="NUC", url="http://nuc:9494", key="node-key")])
        assert [n["name"] for n in settings_manager.nodes] == ["NUC"]

    def test_a_switched_on_helper_with_no_address_keeps_using_this_apps_copy(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_to_v24

        agent = {"enabled": True, "url": "", "token": "k"}
        settings_manager.apply_changes(updates={"media_servers": [_plex_entry("p1", "Home", agent)]})

        _migrate_to_v24(settings_manager)

        assert _agent_of(settings_manager, 0) == {"enabled": False, "node_id": None}

    def test_a_switched_on_helper_stays_on_whatever_intro_and_credits_says(self, settings_manager):
        """Chapter thumbnails went through a switched-on helper with Intro & Credits off (5.1.0's own docs), so
        its node stays on: off, chapters would be refused "turned off on the Nodes page" after the upgrade."""
        from media_preview_generator.upgrade import _migrate_to_v24

        entry = _plex_entry("p1", "Home", self.HELPER)
        entry["markers"]["enabled"] = False
        settings_manager.apply_changes(updates={"media_servers": [entry]})

        _migrate_to_v24(settings_manager)

        node = settings_manager.get("nodes")[0]
        assert node["enabled"] is True
        assert _agent_of(settings_manager, 0) == {"enabled": True, "node_id": node["id"]}

    def test_a_helper_only_a_switched_off_server_used_becomes_a_node_turned_off(self, settings_manager):
        """5.1.0 never contacted a switched-off server's helper; turned on, the node was checked forever and shown
        red "Offline", used by that server."""
        from media_preview_generator.upgrade import _migrate_to_v24

        entry = _plex_entry("p1", "Old Plex", self.HELPER)
        entry["enabled"] = False
        settings_manager.apply_changes(updates={"media_servers": [entry]})

        _migrate_to_v24(settings_manager)

        node = settings_manager.get("nodes")[0]
        assert node["enabled"] is False
        # The server keeps its helper switch for when it is switched on again.
        assert _agent_of(settings_manager, 0) == {"enabled": True, "node_id": node["id"]}

    @pytest.mark.parametrize("off_first", [True, False])
    def test_a_helper_a_switched_on_server_also_used_stays_on(self, settings_manager, off_first):
        from media_preview_generator.upgrade import _migrate_to_v24

        old = _plex_entry("p1", "Old Plex", self.HELPER)
        old["enabled"] = False
        home = _plex_entry("p2", "Home", dict(self.HELPER))
        settings_manager.apply_changes(updates={"media_servers": [old, home] if off_first else [home, old]})

        _migrate_to_v24(settings_manager)

        (node,) = settings_manager.get("nodes")
        assert node["enabled"] is True

    def test_chapter_thumbnails_keep_going_through_a_helper_whose_intro_and_credits_is_off(self, settings_manager):
        from types import SimpleNamespace
        from unittest.mock import MagicMock, patch

        from media_preview_generator.markers.publishers import plex_chapters
        from media_preview_generator.markers.publishers.plex_remote import AgentClient
        from media_preview_generator.upgrade import _migrate_to_v24
        from media_preview_generator.web import settings_manager as sm_mod

        entry = _plex_entry("p1", "Home", self.HELPER)
        entry["markers"]["enabled"] = False
        entry["output"] = {"adapter": "plex_bundle", "plex_config_folder": "", "chapter_thumbnails": True}
        settings_manager.apply_changes(updates={"media_servers": [entry]})
        _migrate_to_v24(settings_manager)

        migrated = settings_manager.get("media_servers")[0]
        config = SimpleNamespace(markers=migrated["markers"], output=migrated["output"])
        sm_mod._settings_manager = settings_manager
        try:
            with patch.object(plex_chapters, "_server_identity", return_value=("machine", "1.43.4.1")):
                backend, *_ = plex_chapters._context(MagicMock(), config)
        finally:
            sm_mod.reset_settings_manager()
        assert isinstance(backend, AgentClient)

    def test_a_block_that_already_has_a_node_keeps_it_and_loses_its_old_address_and_key(self, settings_manager):
        """Called on a block that already has node_id, it drops url/token beside it and keeps the node; twice is a
        no-op. (Settings already at v24 never run it: _migrate_schema stops at the current schema.)"""
        from media_preview_generator.upgrade import _migrate_to_v24

        agent = {**self.HELPER, "node_id": "n-earlier"}
        settings_manager.apply_changes(updates={"media_servers": [_plex_entry("p1", "Home", agent)]})

        assert _migrate_to_v24(settings_manager) == []
        assert _agent_of(settings_manager, 0) == {"enabled": True, "node_id": "n-earlier"}
        assert settings_manager.get("nodes") is None
        before = settings_manager.get_all()
        assert _migrate_to_v24(settings_manager) == []
        assert settings_manager.get_all() == before

    def test_servers_without_a_markers_block_and_other_vendors_are_untouched(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_to_v24

        servers = [_plex_entry("p1", "Home", None), _plex_entry("j1", "JF", self.HELPER, server_type="jellyfin")]
        settings_manager.apply_changes(updates={"media_servers": servers})

        assert _migrate_to_v24(settings_manager) == []
        assert settings_manager.get("media_servers") == servers
        assert settings_manager.get("nodes") is None

    def test_two_servers_sharing_one_helper_share_one_node(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_to_v24

        servers = [
            _plex_entry("p1", "Home", {**self.HELPER, "enabled": False}),
            _plex_entry("p2", "Cabin", {**self.HELPER, "url": "http://helper.lan:9494"}),
            _plex_entry("p3", "Home", {"enabled": True, "url": "http://other:9494", "token": "other-key"}),
        ]
        settings_manager.apply_changes(updates={"media_servers": servers})

        _migrate_to_v24(settings_manager)

        nodes = settings_manager.get("nodes")
        assert [n["name"] for n in nodes] == ["Plex helper (Home)", "Plex helper (Home) 2"]
        # The shared node is on because one of its servers had it on.
        assert nodes[0]["enabled"] is True
        assert _agent_of(settings_manager, 0) == {"enabled": False, "node_id": nodes[0]["id"]}
        assert _agent_of(settings_manager, 1) == {"enabled": True, "node_id": nodes[0]["id"]}
        assert _agent_of(settings_manager, 2) == {"enabled": True, "node_id": nodes[1]["id"]}

    def test_a_second_run_changes_nothing(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_to_v24

        settings_manager.apply_changes(updates={"media_servers": [_plex_entry("p1", "Home", self.HELPER)]})
        _migrate_to_v24(settings_manager)
        before = settings_manager.get_all()

        assert _migrate_to_v24(settings_manager) == []
        assert settings_manager.get_all() == before

    def test_a_re_run_on_a_rolled_back_block_reuses_the_node_at_that_address(self, settings_manager):
        """A build from before nodes saved the server again (dropping node_id); the next upgrade reuses the node."""
        from media_preview_generator.upgrade import _migrate_to_v24

        settings_manager.apply_changes(updates={"media_servers": [_plex_entry("p1", "Home", self.HELPER)]})
        _migrate_to_v24(settings_manager)
        node_id = settings_manager.get("nodes")[0]["id"]
        settings_manager.apply_changes(updates={"media_servers": [_plex_entry("p1", "Home", self.HELPER)]})

        assert _migrate_to_v24(settings_manager) == []
        assert [n["id"] for n in settings_manager.get("nodes")] == [node_id]
        assert _agent_of(settings_manager, 0)["node_id"] == node_id

    def test_a_long_server_name_is_cut_so_the_node_name_fits(self, settings_manager):
        from media_preview_generator.nodes.settings import NAME_MAX_LEN, validate_nodes
        from media_preview_generator.upgrade import _migrate_to_v24

        long_name = "A" * 75 + " Plex"
        servers = [
            _plex_entry("p1", long_name, self.HELPER),
            _plex_entry("p2", long_name, {"enabled": True, "url": "http://other:9494", "token": "other-key"}),
        ]
        settings_manager.apply_changes(updates={"media_servers": servers})

        _migrate_to_v24(settings_manager)

        names = [n["name"] for n in settings_manager.get("nodes")]
        assert all(len(name) <= NAME_MAX_LEN for name in names)
        assert names[0].startswith("Plex helper (AAAA") and names[0].endswith("…)")
        assert names[1].endswith("…) 2") and len({n.casefold() for n in names}) == 2
        assert validate_nodes(settings_manager.get("nodes"))[1] == ""

    @pytest.mark.parametrize(
        ("server_names", "node_names"),
        [
            (["Casa \U0001f468‍\U0001f469‍\U0001f467"], ["Plex helper (Casa \U0001f468\U0001f469\U0001f467)"]),
            (["בית ‏Plex"], ["Plex helper (בית Plex)"]),
            (["Home\nPlex\tTV"], ["Plex helper (Home Plex TV)"]),
            (["​‎"], ["Plex helper (Plex)"]),
            (["Café", "Café"], ["Plex helper (Café)", "Plex helper (Café) 2"]),
            (["NUC", "ＮＵＣ"], ["Plex helper (NUC)", "Plex helper (ＮＵＣ) 2"]),
        ],
        ids=["zwj-emoji", "rtl-mark", "line-break-and-tab", "only-hidden", "cafe-two-ways", "full-width"],
    )
    def test_a_server_name_the_node_name_rules_refuse_still_makes_a_valid_node_name(
        self, settings_manager, server_names, node_names
    ):
        """A server's name takes any text; a node name the rules refuse made every later save of the node fail,
        the registry's record of the id the node reports included."""
        from media_preview_generator.nodes.settings import validate_nodes
        from media_preview_generator.upgrade import _migrate_to_v24

        servers = [
            _plex_entry(f"p{i}", name, {"enabled": True, "url": f"http://helper{i}.lan:9494", "token": "k"})
            for i, name in enumerate(server_names)
        ]
        settings_manager.apply_changes(updates={"media_servers": servers})

        _migrate_to_v24(settings_manager)

        nodes = settings_manager.get("nodes")
        assert [n["name"] for n in nodes] == node_names
        assert validate_nodes(nodes)[1] == ""

    def test_a_migrated_long_name_leaves_the_nodes_list_editable(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_to_v24

        settings_manager.apply_changes(updates={"media_servers": [_plex_entry("p1", "B" * 120, self.HELPER)]})
        _migrate_to_v24(settings_manager)

        nodes = settings_manager.nodes
        nodes[0]["enabled"] = False
        settings_manager.update_nodes(nodes)
        assert settings_manager.nodes[0]["enabled"] is False

    def test_the_migrated_settings_pass_node_validation_and_resolve_the_address(self, settings_manager):
        from media_preview_generator.markers.settings import load_server
        from media_preview_generator.nodes.settings import validate_nodes
        from media_preview_generator.upgrade import _migrate_to_v24
        from media_preview_generator.web import settings_manager as sm_mod

        settings_manager.apply_changes(updates={"media_servers": [_plex_entry("p1", "Home", self.HELPER)]})
        _migrate_to_v24(settings_manager)

        assert validate_nodes(settings_manager.get("nodes"))[1] == ""
        sm_mod._settings_manager = settings_manager
        try:
            loaded = load_server(settings_manager.get("media_servers")[0]["markers"], "plex")
        finally:
            sm_mod.reset_settings_manager()
        assert (loaded.agent_enabled, loaded.agent_url, loaded.agent_token) == (
            True,
            "http://helper.lan:9494",
            "helper-key",
        )

    def test_the_upgrade_moves_the_helper_to_a_node_and_tells_the_user(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_schema

        settings_manager.apply_changes(
            updates={"_schema_version": 23, "media_servers": [_plex_entry("p1", "Home", self.HELPER)]}
        )

        _migrate_schema(settings_manager)

        assert settings_manager.get("_schema_version") == CURRENT_SCHEMA_VERSION
        assert len(settings_manager.get("nodes")) == 1
        assert settings_manager.get("_pending_migration_notice")["notes"] == [_USER_FACING_NOTES[24]]


class TestUpgradedAutoPauseBecomesCapacityWaiting:
    """A proven no-workers pause becomes capacity waiting after upgrading."""

    TOKEN = "test-token-12345678"
    DRAIN = "media_preview_generator.jobs.start.start_pending_jobs"

    def test_saving_workers_after_the_upgrade_adds_a_cpu_group_without_restarting_jobs(self, tmp_path, monkeypatch):
        from media_preview_generator.web.app import create_app
        from media_preview_generator.web.settings_manager import get_settings_manager

        monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
        monkeypatch.setenv("WEB_AUTH_TOKEN", self.TOKEN)
        (tmp_path / "settings.json").write_text(
            json.dumps(
                {
                    "_schema_version": 18,
                    "_env_migrated": True,
                    "processing_paused": True,
                    "processing_auto_paused": True,
                    "cpu_threads": 0,
                    "gpu_config": _GPU_NO_WORKERS,
                }
            )
        )
        app = create_app(config_dir=str(tmp_path))
        assert get_settings_manager().processing_paused is False  # cleared by the upgrade, before any save

        with patch(self.DRAIN) as drain:
            response = app.test_client().post(
                "/api/settings", json={"cpu_threads": 2}, headers={"X-Auth-Token": self.TOKEN}
            )

        assert response.status_code == 200, response.get_data(as_text=True)
        assert get_settings_manager().processing_paused is False
        drain.assert_not_called()
        assert get_settings_manager().cpu_threads == 2
        assert any(
            m["resource"] == "cpu" and m["count"] == 2
            for g in get_settings_manager().worker_groups
            for m in g["members"]
        )

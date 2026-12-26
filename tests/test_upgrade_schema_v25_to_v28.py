"""Settings schema steps 25 to 28, and the worker group changes made with them."""

# ruff: noqa: F811 - imported fixtures

from typing import Any
from unittest.mock import MagicMock

import pytest

from media_preview_generator.upgrade import _USER_FACING_NOTES, CURRENT_SCHEMA_VERSION
from tests.helpers.upgrade_settings import _plex_entry, settings_manager, warnings_logged  # noqa: F401 - fixtures
from tests.markers.store_seeds import lock_marker


class TestMigrateToV25:
    """v25 seeds ``results_versions`` so no feature redoes a finished file on its own."""

    @pytest.fixture(autouse=True)
    def config_dir(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CONFIG_DIR", str(tmp_path / "not-this-settings-folder"))
        return tmp_path

    @staticmethod
    def _offers(settings_manager) -> dict:
        return {key: entry["offer"] for key, entry in settings_manager.get("results_versions").items()}

    @staticmethod
    def _store_with(config_dir, *answers):
        """A markers.db holding ``(source, version, locked)`` answers, one file each."""
        from media_preview_generator.markers.models import FileIdentity, Marker, MarkerType
        from media_preview_generator.markers.store import MarkerStore

        store = MarkerStore(str(config_dir / "markers.db"))
        for n, (source, version, locked) in enumerate(answers):
            path = config_dir / f"f{n}.mkv"
            path.write_bytes(b"z" * 10)
            stat = path.stat()
            rec = store.upsert_file(
                FileIdentity(str(path), stat.st_size, stat.st_mtime_ns), duration_ms=1_500_000, season_key=None,
                is_movie=True,
            )  # fmt: skip
            store.replace_evidence(rec.id, source, [], version=version)
            if locked:
                mtype = MarkerType.CREDITS if source.value == "credits_text" else MarkerType.INTRO
                lock_marker(store, rec.id, (Marker(mtype, 1_290_000, 1_500_000, (source.value,), locked=True),))
        store.close()

    def test_existing_install_gets_current_versions_and_no_offers(self, settings_manager):
        from media_preview_generator.results_versions.registry import FEATURES, current_version
        from media_preview_generator.upgrade import _migrate_to_v25

        settings_manager.apply_changes(
            updates={"_schema_version": 24, "media_servers": [_plex_entry("p1", "Home", None)]}
        )

        assert _migrate_to_v25(settings_manager) == []

        entries = settings_manager.get("results_versions")
        assert set(entries) == set(FEATURES)
        assert all(entries[key]["seen"] == list(current_version(key)) for key in FEATURES)
        assert set(self._offers(settings_manager).values()) == {None}
        assert all(entry["since"] and entry["redone"] is None for entry in entries.values())

    def test_stale_markers_store_makes_intro_credits_pending(self, settings_manager, config_dir):
        from media_preview_generator.markers.credits import detector_due
        from media_preview_generator.markers.models import Source
        from media_preview_generator.upgrade import _migrate_to_v25

        self._store_with(config_dir, (Source.CREDITS_TEXT, detector_due.CREDITS_TEXT_VERSION - 1, False))

        _migrate_to_v25(settings_manager)

        offers = self._offers(settings_manager)
        assert offers["intro_credits"] == "pending"
        assert {key: offer for key, offer in offers.items() if key != "intro_credits"} == dict.fromkeys(
            ("previews", "chapter_thumbnails", "loudness", "voice")
        )

    def test_locked_only_stale_answers_do_not_offer(self, settings_manager, config_dir):
        from media_preview_generator.markers.credits import detector_due
        from media_preview_generator.markers.models import Source
        from media_preview_generator.upgrade import _migrate_to_v25

        self._store_with(config_dir, (Source.CREDITS_TEXT, detector_due.CREDITS_TEXT_VERSION - 1, True))

        _migrate_to_v25(settings_manager)

        assert self._offers(settings_manager)["intro_credits"] is None

    def test_unreadable_markers_store_offers_nothing(self, settings_manager, config_dir):
        from media_preview_generator.upgrade import _migrate_to_v25

        (config_dir / "markers.db").write_bytes(b"not a database" * 100)

        _migrate_to_v25(settings_manager)

        assert set(self._offers(settings_manager).values()) == {None}

    def test_fresh_install_has_nothing_pending_and_creates_no_markers_db(self, settings_manager, config_dir):
        from media_preview_generator.upgrade import _migrate_schema

        _migrate_schema(settings_manager)

        assert settings_manager.get("_schema_version") == CURRENT_SCHEMA_VERSION
        assert set(self._offers(settings_manager).values()) == {None}
        assert not (config_dir / "markers.db").exists()

    def test_migration_is_idempotent_and_keeps_existing_entry(self, settings_manager, config_dir):
        from media_preview_generator.markers.credits import detector_due
        from media_preview_generator.markers.models import Source
        from media_preview_generator.upgrade import _migrate_to_v25

        kept = {"seen": [1], "since": "2026-01-01T00:00:00+00:00", "offer": "keep", "redone": None}
        settings_manager.apply_changes(updates={"results_versions": {"previews": kept}})
        self._store_with(config_dir, (Source.CREDITS_TEXT, detector_due.CREDITS_TEXT_VERSION - 1, False))

        _migrate_to_v25(settings_manager)
        first = settings_manager.get("results_versions")
        _migrate_to_v25(settings_manager)

        assert first["previews"] == kept
        assert first["intro_credits"]["offer"] == "pending"
        assert settings_manager.get("results_versions") == first

    def test_a_hand_edited_entry_is_replaced(self, settings_manager):
        from media_preview_generator.results_versions.registry import current_version
        from media_preview_generator.upgrade import _migrate_to_v25

        settings_manager.apply_changes(updates={"results_versions": {"loudness": "garbage"}})

        _migrate_to_v25(settings_manager)

        assert settings_manager.get("results_versions")["loudness"]["seen"] == list(current_version("loudness"))

    def test_the_upgrade_stamps_the_version_with_no_migration_card(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_schema

        settings_manager.apply_changes(updates={"_schema_version": 24})

        _migrate_schema(settings_manager)

        assert settings_manager.get("_schema_version") == CURRENT_SCHEMA_VERSION
        assert settings_manager.get("_pending_migration_notice") is None


def _server_with_libraries(server_type: str, libraries) -> dict:
    return {**_plex_entry(f"{server_type}-1", server_type, None, server_type), "libraries": libraries}


def _library(lib_id: str, kind, **extra) -> dict:
    return {"id": lib_id, "name": lib_id, "remote_paths": [], "kind": kind, **extra}


class TestMigrateToV26:
    """v26 switches off Plex photo libraries, whose Previews switch did nothing until now."""

    OLD = [_library("1", "movie", enabled=True), _library("5", "photo", enabled=True), _library("6", "photo")]

    @staticmethod
    def _enabled(settings_manager, index: int = 0) -> list:
        return [lib.get("enabled") for lib in settings_manager.get("media_servers")[index]["libraries"]]

    def test_plex_photo_libraries_are_switched_off_including_ones_with_no_switch_saved(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_to_v26

        settings_manager.apply_changes(updates={"media_servers": [_server_with_libraries("plex", self.OLD)]})

        notes = _migrate_to_v26(settings_manager)

        assert self._enabled(settings_manager) == [True, False, False]
        assert notes and notes[0].startswith("v26:")

    @pytest.mark.parametrize("server_type", ["Plex", " PLEX "])
    def test_a_hand_edited_server_type_counts_as_the_app_reads_it(self, settings_manager, server_type):
        from media_preview_generator.upgrade import _migrate_to_v26

        server = {**_server_with_libraries("plex", self.OLD), "type": server_type}
        settings_manager.apply_changes(updates={"media_servers": [server]})

        assert _migrate_to_v26(settings_manager)
        assert self._enabled(settings_manager) == [True, False, False]

    def test_an_already_migrated_file_is_left_alone(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_to_v26

        servers = [_server_with_libraries("plex", [_library("5", "photo", enabled=False)])]
        settings_manager.apply_changes(updates={"media_servers": servers})

        assert _migrate_to_v26(settings_manager) == []
        assert settings_manager.get("media_servers") == servers

    @pytest.mark.parametrize("schema", [25, 26])
    def test_a_photo_library_saved_without_its_kind_is_off_once_plex_names_it(self, settings_manager, schema):
        """The file alone can't tell what such an entry is, whether this step runs now or ran before."""
        from media_preview_generator.servers.plex import PlexServer
        from media_preview_generator.servers.registry import server_config_from_dict
        from media_preview_generator.upgrade import _migrate_schema

        saved = [{"id": i, "name": i, "remote_paths": [], "enabled": True} for i in ("1", "5")]
        settings_manager.apply_changes(
            updates={"_schema_version": schema, "media_servers": [_server_with_libraries("plex", saved)]}
        )

        _migrate_schema(settings_manager)

        plex = PlexServer(server_config_from_dict(settings_manager.get("media_servers")[0]))
        plex._plex = MagicMock()
        plex._plex.library.sections.return_value = [
            MagicMock(key=1, title="Films", locations=[], METADATA_TYPE="movie"),
            MagicMock(key=5, title="Phone", locations=[], METADATA_TYPE="photo"),
        ]
        assert {lib.name: lib.enabled for lib in plex.list_libraries()} == {"Films": True, "Phone": False}

    @pytest.mark.parametrize("server_type", ["emby", "jellyfin"])
    def test_emby_and_jellyfin_are_untouched(self, settings_manager, server_type):
        from media_preview_generator.upgrade import _migrate_to_v26

        servers = [_server_with_libraries(server_type, self.OLD)]
        settings_manager.apply_changes(updates={"media_servers": servers})

        assert _migrate_to_v26(settings_manager) == []
        assert settings_manager.get("media_servers") == servers

    @pytest.mark.parametrize("libraries", [None, "garbage", 3, ["garbage", None], [], {}])
    def test_missing_or_odd_libraries_are_left_as_they_are(self, settings_manager, libraries):
        from media_preview_generator.upgrade import _migrate_to_v26

        servers = [_server_with_libraries("plex", libraries), "garbage"]
        settings_manager.apply_changes(updates={"media_servers": servers})

        assert _migrate_to_v26(settings_manager) == []
        assert settings_manager.get("media_servers") == servers

    def test_no_servers_is_nothing_to_do(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_to_v26

        assert _migrate_to_v26(settings_manager) == []

    def test_the_schema_step_runs_from_25_and_tells_the_user(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_schema

        settings_manager.apply_changes(
            updates={"_schema_version": 25, "media_servers": [_server_with_libraries("plex", self.OLD)]}
        )

        _migrate_schema(settings_manager)

        assert settings_manager.get("_schema_version") == CURRENT_SCHEMA_VERSION
        assert self._enabled(settings_manager) == [True, False, False]
        assert settings_manager.get("_pending_migration_notice")["notes"] == [_USER_FACING_NOTES[26]]


class TestMigrateToV27:
    """A Plex server that Setup's sign-in saved without its token gets the flat ``plex_token``."""

    @staticmethod
    def _plex(**extra):
        return {"id": "p", "type": "plex", "url": "http://p:32400", "auth": {}, **extra}

    def _run(self, settings_manager, servers, **flat):
        from media_preview_generator.upgrade import _migrate_to_v27

        settings_manager.apply_changes(updates={"media_servers": servers, **flat})
        _migrate_to_v27(settings_manager)
        return settings_manager.get("media_servers")

    @pytest.mark.parametrize("flat_url", [{}, {"plex_url": "http://p:32400/"}], ids=["no-address", "same-address"])
    def test_the_entry_gets_the_token(self, settings_manager, flat_url):
        (server,) = self._run(settings_manager, [self._plex()], plex_token="abc", **flat_url)

        assert server["auth"] == {"method": "token", "token": "abc"}

    @pytest.mark.parametrize(
        ("entry", "flat"),
        [
            ({"auth": {"token": "own"}}, {"plex_token": "abc"}),
            ({}, {"plex_token": "abc", "plex_url": "http://other:32400"}),
            ({"url": ""}, {"plex_token": "abc"}),
            ({"type": "emby"}, {"plex_token": "abc"}),
            ({}, {}),
        ],
        ids=["has-a-token", "another-address", "no-url", "not-plex", "no-flat-token"],
    )
    def test_nothing_is_copied(self, settings_manager, entry, flat):
        before = self._plex(**entry)

        (server,) = self._run(settings_manager, [dict(before)], **flat)

        assert server == before

    def test_no_entry_is_created(self, settings_manager):
        assert self._run(settings_manager, [], plex_token="abc") == []

    def test_an_install_already_at_26_is_repaired_once(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_schema, _migrate_to_v27

        settings_manager.apply_changes(
            updates={"_schema_version": 26, "media_servers": [self._plex()], "plex_token": "abc"}
        )

        _migrate_schema(settings_manager)

        assert settings_manager.get("_schema_version") == CURRENT_SCHEMA_VERSION
        assert settings_manager.get("media_servers")[0]["auth"] == {"method": "token", "token": "abc"}
        assert _migrate_to_v27(settings_manager) == []


class TestWorkerGroupUpgradeSavedCpuCount:
    @pytest.mark.parametrize("saved", [65, 80])
    def test_more_saved_cpu_workers_than_the_cap_become_one_full_group_and_a_warning(
        self, settings_manager, warnings_logged, saved
    ):
        from media_preview_generator.upgrade import run_migrations

        settings_manager.apply_changes({"_env_migrated": True, "_schema_version": 20, "cpu_threads": saved})

        run_migrations(settings_manager)

        assert settings_manager.get("_schema_version") == CURRENT_SCHEMA_VERSION
        members = [m for group in settings_manager.get("worker_groups") for m in group["members"]]
        assert [(m["resource"], m["count"]) for m in members] == [("cpu", 64)]
        assert f"The saved CPU worker count is {saved}, outside 0-64. Saved 64 instead." in warnings_logged

    @pytest.mark.parametrize("saved", ["four", None])
    def test_a_saved_cpu_count_that_is_not_a_number_becomes_one_worker_and_a_warning(
        self, settings_manager, warnings_logged, saved
    ):
        from media_preview_generator.upgrade import run_migrations

        settings_manager.apply_changes({"_env_migrated": True, "_schema_version": 20, "cpu_threads": saved})

        run_migrations(settings_manager)

        members = [m for group in settings_manager.get("worker_groups") for m in group["members"]]
        assert [(m["resource"], m["count"]) for m in members] == [("cpu", 1)]
        assert f"The saved CPU worker count is {saved!r}, not a number. Using 1 instead." in warnings_logged


class TestCpuFallbackFold:
    @pytest.mark.parametrize("fallback", [2, 8], ids=["smaller", "equal"])
    def test_a_fallback_no_larger_leaves_cpu_threads_alone(self, settings_manager, fallback):
        from media_preview_generator.upgrade import _migrate_to_v5

        settings_manager.apply_changes(updates={"cpu_threads": 8, "cpu_fallback_threads": fallback})

        assert _migrate_to_v5(settings_manager) == ["v5: removed obsolete cpu_fallback_threads key"]
        assert settings_manager.get("cpu_threads") == 8
        assert settings_manager.get("cpu_fallback_threads") is None


class TestMigrateToV28:
    """The preview width setting is gone: every server's ``output`` loses its ``width``."""

    @staticmethod
    def _server(server_id: str, output: Any) -> dict:
        return {"id": server_id, "type": "emby", "output": output}

    def test_every_servers_width_is_dropped_and_the_rest_of_output_kept(self, settings_manager):
        from media_preview_generator.upgrade import _CardNote, _migrate_to_v28

        settings_manager.apply_changes(
            updates={
                "media_servers": [
                    self._server("a", {"adapter": "emby_sidecar", "width": 480}),
                    self._server("b", {"width": 320, "save_with_media": False}),
                    self._server("c", {}),
                ]
            }
        )

        notes = _migrate_to_v28(settings_manager)

        assert [s["output"] for s in settings_manager.get("media_servers")] == [
            {"adapter": "emby_sidecar"},
            {"save_with_media": False},
            {},
        ]
        assert len(notes) == 1 and "480" in notes[0] and "320" in notes[0]
        assert isinstance(notes[0], _CardNote) and "delete them by hand" in notes[0]
        assert "made again" in notes[0] and "Setup Health" not in notes[0]
        assert _migrate_to_v28(settings_manager) == []

    def test_a_jellyfin_server_is_told_its_trickplay_widths_need_320(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_to_v28

        servers = [self._server("a", {"width": 480}), {"id": "j", "type": "jellyfin", "output": {}}]
        settings_manager.apply_changes(updates={"media_servers": servers})

        (note,) = _migrate_to_v28(settings_manager)

        assert "Jellyfin" in note and "Setup Health" in note

    @pytest.mark.parametrize("width", [320, "320", None, 0, ""], ids=["int", "text", "null", "zero", "blank"])
    def test_dropping_a_width_that_named_320_wide_files_says_nothing(self, settings_manager, width):
        from media_preview_generator.upgrade import _migrate_to_v28

        settings_manager.apply_changes(updates={"media_servers": [self._server("a", {"width": width})]})

        assert _migrate_to_v28(settings_manager) == []
        assert settings_manager.get("media_servers")[0]["output"] == {}

    @pytest.mark.parametrize(
        "servers",
        [None, "nope", [None, "x", {"id": "a"}, {"id": "b", "output": "x"}]],
        ids=["missing", "not-a-list", "hand-edited-entries"],
    )
    def test_settings_without_a_width_are_left_alone(self, settings_manager, servers):
        from media_preview_generator.upgrade import _migrate_to_v28

        if servers is not None:
            settings_manager.apply_changes(updates={"media_servers": servers})
        before = settings_manager.get("media_servers")

        assert _migrate_to_v28(settings_manager) == []
        assert settings_manager.get("media_servers") == before

    def test_an_install_at_27_runs_it(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_schema

        settings_manager.apply_changes(
            updates={"_schema_version": 27, "media_servers": [self._server("a", {"width": 640})]}
        )

        _migrate_schema(settings_manager)

        assert settings_manager.get("_schema_version") == CURRENT_SCHEMA_VERSION == 28
        assert settings_manager.get("media_servers")[0]["output"] == {}

    def test_settings_nothing_reads_are_deleted(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_to_v28

        entry = self._server("a", {"adapter": "plex_bundle", "webhook_enabled": True, "webhook_public_url": "http://x"})
        settings_manager.apply_changes(
            updates={
                "media_servers": [entry],
                "media_path": "/media",
                "plex_name": "Attic",
                "ffmpeg_threads": 8,
                "webhook_enabled": False,
            }
        )

        _migrate_to_v28(settings_manager)

        saved = settings_manager.get_all()
        assert [key for key in ("media_path", "plex_name", "ffmpeg_threads") if key in saved] == []
        assert saved["webhook_enabled"] is False, "the switch the webhooks read stays"
        assert saved["media_servers"][0]["output"] == {"adapter": "plex_bundle", "webhook_public_url": "http://x"}
        assert _migrate_to_v28(settings_manager) == []

    @pytest.mark.parametrize(
        ("stored", "used"),
        [
            ({"plex_bif_frame_interval": 5}, 5),
            ({"thumbnail_interval": 2, "plex_bif_frame_interval": 5}, 2),
            ({"thumbnail_interval": "", "plex_bif_frame_interval": "5"}, 5),
            ({"thumbnail_interval": "abc", "plex_bif_frame_interval": 5}, 5),
            ({"thumbnail_interval": 4}, 4),
            ({"plex_bif_frame_interval": "abc"}, 10),
            ({}, 10),
        ],
        ids=["old-only", "both-differ", "new-blank", "new-garbled", "new-only", "old-garbled", "neither"],
    )
    def test_one_interval_is_left_and_it_is_the_one_the_install_was_using(self, settings_manager, stored, used):
        from media_preview_generator.config import global_frame_interval
        from media_preview_generator.upgrade import _migrate_to_v28

        settings_manager.apply_changes(
            updates={"media_servers": [self._server("a", {"adapter": "emby_sidecar", "frame_interval": 7})], **stored}
        )

        _migrate_to_v28(settings_manager)

        assert global_frame_interval(settings_manager.get) == used
        assert settings_manager.get("plex_bif_frame_interval") is None
        assert settings_manager.get("media_servers")[0]["output"] == {"adapter": "emby_sidecar"}
        assert _migrate_to_v28(settings_manager) == []


class TestMigrateToV28FlatPlexKeys:
    """The single-server ``plex_*`` settings are gone: the Plex server's own entry is the only place they live."""

    _FLAT = {
        "plex_url": "http://plex:32400",
        "plex_token": "flat-token",
        "plex_verify_ssl": False,
        "plex_timeout": 90,
        "plex_config_folder": "/plex/config",
        "selected_libraries": ["1"],
        "plex_libraries": ["Movies"],
        "plex_library_ids": ["1"],
        "path_mappings": [{"plex_prefix": "/media", "local_prefix": "/mnt"}],
        "exclude_paths": [{"value": "/mnt/skip", "type": "path"}],
    }
    _SEEDS = ("plex_verify_ssl", "plex_config_folder", "path_mappings", "exclude_paths")

    @staticmethod
    def _plex(**over) -> dict:
        return {
            "id": "p",
            "type": "plex",
            "url": "http://plex:32400",
            "auth": {"token": "entry-token"},
            "output": {"adapter": "plex_bundle"},
            **over,
        }

    @staticmethod
    def _run(settings_manager, **stored) -> list[str]:
        from media_preview_generator.upgrade import _migrate_to_v28

        settings_manager.apply_changes(updates=stored)
        notes = _migrate_to_v28(settings_manager)
        assert _migrate_to_v28(settings_manager) == []
        return notes

    def test_every_flat_key_is_deleted_and_the_entry_keeps_its_own_values(self, settings_manager):
        entry = self._plex(output={"adapter": "plex_bundle", "plex_config_folder": "/own"})

        self._run(settings_manager, media_servers=[entry], **self._FLAT)

        assert [key for key in self._FLAT if settings_manager.get(key) is not None] == []
        assert settings_manager.get("media_servers") == [entry]
        assert settings_manager.get("setup_complete") is True

    @pytest.mark.parametrize(
        ("url", "token"),
        [("http://plex:32400/", "flat-token"), ("http://other:32400", None)],
        ids=["same-address", "another-address"],
    )
    def test_the_flat_token_goes_only_into_an_entry_at_its_address(self, settings_manager, url, token):
        self._run(settings_manager, media_servers=[self._plex(url=url, auth={})], **self._FLAT)

        assert settings_manager.get("media_servers")[0]["auth"].get("token") == token

    @pytest.mark.parametrize("flat", [{"plex_url": "http://plex:32400"}, {"plex_token": "t"}, {}])
    def test_a_flat_url_or_token_alone_does_not_finish_setup(self, settings_manager, flat):
        self._run(settings_manager, media_servers=[], **flat)

        assert not settings_manager.get("setup_complete")
        assert settings_manager.get("media_servers") == []

    def test_what_the_wizard_still_offers_is_kept_until_setup_is_finished(self, settings_manager):
        """An install seeded by ``PLEX_CONFIG_FOLDER`` and the path variables alone, with no server yet."""
        seeds = {key: self._FLAT[key] for key in self._SEEDS}

        self._run(settings_manager, media_servers=[], selected_libraries=["1"], **seeds)

        assert {key: settings_manager.get(key) for key in seeds} == seeds
        assert settings_manager.get("selected_libraries") is None

    def test_a_finished_install_with_no_server_keeps_none_of_them(self, settings_manager):
        notes = self._run(
            settings_manager, media_servers=[], setup_complete=True, **{key: self._FLAT[key] for key in self._SEEDS}
        )

        assert [key for key in self._FLAT if settings_manager.get(key) is not None] == []
        assert any("Folder mappings and excluded paths" in note for note in notes)

    def test_rules_no_server_holds_are_named_on_the_upgrade_card(self, settings_manager):
        from media_preview_generator.upgrade import _CardNote

        notes = self._run(settings_manager, media_servers=[self._plex(), self._plex(id="q")], **self._FLAT)

        assert [note for note in notes if isinstance(note, _CardNote)]

    @pytest.mark.parametrize(
        ("url", "auth", "said"),
        [
            ("http://other:32400", {}, True),
            ("http://plex:32400", {}, False),
            ("http://other:32400", {"token": "own"}, False),
        ],
        ids=["another-address", "same-address", "has-its-own"],
    )
    def test_a_sign_in_that_cannot_be_copied_is_named_on_the_card(self, settings_manager, url, auth, said):
        from media_preview_generator.upgrade import _CardNote

        notes = self._run(settings_manager, media_servers=[self._plex(url=url, auth=auth)], **self._FLAT)

        assert [isinstance(n, _CardNote) for n in notes if "Sign in to Plex again" in n] == ([True] if said else [])

    @pytest.mark.parametrize(
        ("output", "kept"),
        [
            ({}, "/plex/config"),
            ({"plex_config_folder": ""}, "/plex/config"),
            ({"plex_config_folder": "/own"}, "/own"),
        ],
        ids=["none", "blank", "its-own"],
    )
    def test_the_plex_folder_goes_onto_a_server_that_has_none(self, settings_manager, output, kept):
        self._run(settings_manager, media_servers=[self._plex(output=output)], **self._FLAT)

        assert settings_manager.get("media_servers")[0]["output"]["plex_config_folder"] == kept

    @pytest.mark.parametrize(
        ("flat_url", "url", "copied"),
        [
            ("http://plex:32400/", "http://plex:32400", True),
            (None, "http://plex:32400", True),
            ("http://plex:32400", "http://other:32400", False),
        ],
        ids=["same-address", "no-flat-address", "another-address"],
    )
    def test_the_plex_folder_goes_only_to_a_server_at_its_address(self, settings_manager, flat_url, url, copied):
        from media_preview_generator.upgrade import _CardNote

        flat = {"plex_config_folder": "/plex/config", **({"plex_url": flat_url} if flat_url else {})}

        notes = self._run(settings_manager, media_servers=[self._plex(url=url)], **flat)

        output = settings_manager.get("media_servers")[0]["output"]
        assert output.get("plex_config_folder") == ("/plex/config" if copied else None)
        said = [n for n in notes if isinstance(n, _CardNote) and "Plex config folder" in n]
        assert len(said) == (0 if copied else 1)

    def test_rules_a_server_already_holds_say_nothing(self, settings_manager):
        entry = self._plex(path_mappings=self._FLAT["path_mappings"], exclude_paths=self._FLAT["exclude_paths"])

        notes = self._run(settings_manager, media_servers=[entry], **self._FLAT)

        assert not [note for note in notes if "Folder mappings" in note]

    def test_the_old_mapping_pair_is_deleted_and_named_on_the_card(self, settings_manager):
        notes = self._run(
            settings_manager,
            media_servers=[self._plex()],
            plex_videos_path_mapping="/plex",
            plex_local_videos_path_mapping="/media",
        )

        assert settings_manager.get("plex_videos_path_mapping") is None
        assert settings_manager.get("plex_local_videos_path_mapping") is None
        assert any("Folder mappings and excluded paths" in note for note in notes)

    def test_the_old_mapping_pair_becomes_a_mapping_the_wizard_offers(self, settings_manager):
        self._run(
            settings_manager,
            media_servers=[],
            plex_videos_path_mapping="/plex",
            plex_local_videos_path_mapping="/media",
        )

        assert settings_manager.get("path_mappings") == [
            {"plex_prefix": "/plex", "local_prefix": "/media", "webhook_prefixes": []}
        ]
        assert settings_manager.get("plex_videos_path_mapping") is None


class TestMigrateToV28PlexWebhookKeys:
    """The old global webhook address moves onto the Plex server; the old on/off switch nothing reads goes."""

    @staticmethod
    def _run(settings_manager, servers, url):
        from media_preview_generator.upgrade import _migrate_to_v28

        settings_manager.apply_changes(
            updates={"media_servers": servers, "plex_webhook_public_url": url, "plex_webhook_enabled": True}
        )
        _migrate_to_v28(settings_manager)
        assert settings_manager.get("plex_webhook_public_url") is None
        assert settings_manager.get("plex_webhook_enabled") is None
        return settings_manager.get("media_servers")

    def test_the_address_moves_onto_the_first_plex_server(self, settings_manager):
        servers = [{"id": "e", "type": "emby"}, {"id": "p", "type": "plex"}]

        saved = self._run(settings_manager, servers, " http://app/api/webhooks/incoming ")

        assert saved == [
            {"id": "e", "type": "emby"},
            {"id": "p", "type": "plex", "output": {"webhook_public_url": "http://app/api/webhooks/incoming"}},
        ]

    def test_a_server_that_has_an_address_keeps_it(self, settings_manager):
        servers = [{"id": "p", "type": "plex", "output": {"webhook_public_url": "http://own"}}]

        assert self._run(settings_manager, servers, "http://old") == servers

    def test_without_a_plex_server_the_keys_are_only_dropped(self, settings_manager):
        assert self._run(settings_manager, [{"id": "e", "type": "emby"}], "http://old") == [{"id": "e", "type": "emby"}]

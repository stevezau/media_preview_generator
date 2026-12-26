"""``run_migrations`` as a whole: fresh installs, interrupted upgrades and hand-edited settings."""

# ruff: noqa: F811 - imported fixtures

import json
import re
from pathlib import Path
from unittest.mock import patch

import pytest

from media_preview_generator.upgrade import _USER_FACING_NOTES, CURRENT_SCHEMA_VERSION
from tests.helpers.upgrade_settings import settings_manager  # noqa: F401 - fixtures


class TestRunMigrations:
    """Tests for the top-level run_migrations entry point."""

    def test_calls_env_and_schema_migrations(self, settings_manager, monkeypatch):
        """run_migrations runs both env-var and schema migrations end-to-end.

        We assert real side effects from each phase:
          * env-migrate phase imported PLEX_URL and PLEX_TOKEN,
          * schema-migrate phase bumped _schema_version to the current value,
          * v7 phase synthesised a media_servers entry from the legacy plex_url.
        Just checking the boolean flags would let a regression that runs
        env-migrate but skips schema-migrate (or vice versa) pass silently.
        """
        from media_preview_generator.upgrade import run_migrations

        monkeypatch.setenv("PLEX_URL", "http://plex:32400")
        monkeypatch.setenv("PLEX_TOKEN", "tok")
        run_migrations(settings_manager)

        assert settings_manager.get("_env_migrated") is True
        assert settings_manager.get("_schema_version") == CURRENT_SCHEMA_VERSION
        # v7 schema-migration side effect: media_servers got synthesised from legacy keys.
        servers = settings_manager.get("media_servers")
        assert isinstance(servers, list) and len(servers) == 1
        assert servers[0]["url"] == "http://plex:32400"
        assert servers[0]["auth"]["token"] == "tok"
        assert servers[0]["type"] == "plex"
        # v11 schema-migration side effect: frame_reuse defaults seeded.
        assert settings_manager.get("frame_reuse") is not None


class TestSeedLastSeenVersionForUpgraders:
    """B1 — make the 'What's New' modal fire for users coming from a build
    that pre-dates ``last_seen_version`` tracking (added in 3.5.0).

    The api_system whats-new endpoint silently sets the key to current on
    first call when missing — fine for a fresh install, broken for an
    upgrader (they get no changelog despite a real version jump). This
    upgrade-time hook seeds ``"0.0.0"`` for upgraders so the modal fires.
    """

    def test_upgrader_with_plex_url_gets_sentinel(self, settings_manager):
        """Pre-3.5.0 install with plex_url + no last_seen_version → seeded '0.0.0'."""
        from media_preview_generator.upgrade import run_migrations

        settings_manager.set("plex_url", "http://plex:32400")
        settings_manager.set("plex_token", "tok")
        # Crucially: last_seen_version is NOT set (the bug trigger).
        assert settings_manager.get("last_seen_version") is None

        run_migrations(settings_manager)

        assert settings_manager.get("last_seen_version") == "0.0.0"

    def test_upgrader_with_only_setup_complete_gets_sentinel(self, settings_manager):
        """setup_complete on its own is enough signal — wizard finished at some point."""
        from media_preview_generator.upgrade import run_migrations

        settings_manager.set("setup_complete", True)
        # No plex_url, no media_servers — but the wizard ran.
        assert settings_manager.get("last_seen_version") is None

        run_migrations(settings_manager)

        assert settings_manager.get("last_seen_version") == "0.0.0"

    def test_existing_last_seen_version_preserved(self, settings_manager):
        """A user already on 3.5.0+ keeps their tracked value untouched."""
        from media_preview_generator.upgrade import run_migrations

        settings_manager.set("plex_url", "http://plex:32400")
        settings_manager.set("last_seen_version", "3.7.4")

        run_migrations(settings_manager)

        assert settings_manager.get("last_seen_version") == "3.7.4"

    def test_fresh_install_not_seeded(self, settings_manager):
        """Empty settings (no user data) → leave last_seen_version unset.

        The api_system whats-new endpoint handles fresh installs correctly by
        silently writing the current version on first dashboard load. Seeding
        the sentinel here would cause a fresh install to get a 'What's New'
        modal showing every release ever — wrong UX.
        """
        from media_preview_generator.upgrade import run_migrations

        run_migrations(settings_manager)

        assert settings_manager.get("last_seen_version") is None

    def test_idempotent_across_repeat_runs(self, settings_manager):
        """A second run_migrations call doesn't re-seed or overwrite."""
        from media_preview_generator.upgrade import run_migrations

        settings_manager.set("plex_url", "http://plex:32400")
        run_migrations(settings_manager)
        assert settings_manager.get("last_seen_version") == "0.0.0"

        # Simulate the user dismissing the modal — last_seen_version moves forward.
        settings_manager.set("last_seen_version", "4.0.0")
        run_migrations(settings_manager)

        # The hook does NOT clobber a present value, even if it's been moved on.
        assert settings_manager.get("last_seen_version") == "4.0.0"

    def test_upgrader_with_media_servers_only_gets_sentinel(self, settings_manager):
        """Multi-server fixture (no legacy plex_*) but missing last_seen_version →
        still detected as upgrader. Covers users on a v7+ build that somehow
        lost the key (e.g. hand-edited settings.json, wiped notification flag)."""
        from media_preview_generator.upgrade import run_migrations

        settings_manager.set(
            "media_servers",
            [{"id": "plex-default", "type": "plex", "name": "Plex", "enabled": True}],
        )

        run_migrations(settings_manager)

        assert settings_manager.get("last_seen_version") == "0.0.0"


class TestMigrationNoticeUserFacingSplit:
    """The dashboard's "Settings migrated" card must render the user-facing
    summary strings from ``_USER_FACING_NOTES``, not the developer-facing
    per-note log strings returned by each ``_migrate_to_vN``.

    The dev strings ("v7: synthesised media_servers[0] from legacy
    plex_* settings") were leaking into the user notification before this
    split. For a major release that fires on every 3.7.5 upgrader, the
    first impression cannot be schema jargon.
    """

    def test_v7_v11_emit_friendly_user_strings_not_log_strings(self, settings_manager):
        """Full migration chain on a 3.7.5-shaped settings.json must save
        the friendly copy in ``_pending_migration_notice.notes``, never the
        dev log strings."""
        from media_preview_generator.upgrade import _migrate_schema

        settings_manager.apply_changes(
            updates={
                "_schema_version": 6,
                "plex_url": "http://plex:32400",
                "plex_token": "tok",
            }
        )
        _migrate_schema(settings_manager)

        notice = settings_manager.get("_pending_migration_notice")
        assert isinstance(notice, dict)
        notes = notice.get("notes") or []
        # Exact friendly notes catch raw developer strings or duplicate notes.
        assert notes == [_USER_FACING_NOTES[v] for v in (7, 11, 21)]

    def test_v13_emits_friendly_user_string(self, settings_manager):
        """Starting at v12 with a drifted per-server frame_interval, the v13
        migration must emit the friendly summary copy ("now applies to every
        server consistently") and never leak the dev ``v13: aligned N
        server(s)...`` log string into the dashboard notice.

        Same shape as the v7+v11 test above, scoped to v13's contract."""
        from media_preview_generator.upgrade import _migrate_schema

        # Start at v12 so v7..v12 are all skipped and only v13 fires.
        # Drift: thumbnail_interval=5 globally, Plex entry stuck at 10.
        settings_manager.apply_changes(
            updates={
                "_schema_version": 12,
                "thumbnail_interval": 5,
                "media_servers": [
                    {
                        "id": "abc123",
                        "type": "plex",
                        "name": "Plex",
                        "enabled": True,
                        "url": "http://plex:32400",
                        "auth": {"token": "tok"},
                        "output": {"frame_interval": 10},  # stale
                    },
                ],
            }
        )
        _migrate_schema(settings_manager)

        notice = settings_manager.get("_pending_migration_notice") or {}
        notes = notice.get("notes") or []
        assert notes == [_USER_FACING_NOTES[13], _USER_FACING_NOTES[21]]

    def test_unmapped_migration_produces_no_user_note(self, settings_manager):
        """A migration without a ``_USER_FACING_NOTES`` entry must be silent
        in the dashboard, not leak its dev log copy. Guards against a future
        migration that forgets to add a user message."""
        from media_preview_generator import upgrade as upgrade_mod

        original = upgrade_mod._USER_FACING_NOTES
        try:
            upgrade_mod._USER_FACING_NOTES = {7: original[7]}  # drop v11
            settings_manager.apply_changes(
                updates={
                    "_schema_version": 6,
                    "plex_url": "http://plex:32400",
                    "plex_token": "tok",
                }
            )
            upgrade_mod._migrate_schema(settings_manager)
        finally:
            upgrade_mod._USER_FACING_NOTES = original

        notice = settings_manager.get("_pending_migration_notice") or {}
        notes = notice.get("notes") or []
        # Exactly one user-facing note (v7's, since v11 was unmapped).
        # Pinning the count is the real invariant: any leak — dev string,
        # accidental dupe, anything — produces a count != 1.
        assert len(notes) == 1, f"expected 1 user note (v7 only), got {len(notes)}: {notes}"
        assert "Jellyfin or Emby next to Plex" in notes[0], f"v7 user note missing: {notes}"


def test_the_upgrade_card_notes_carry_no_step_prefix_or_key_name():
    for note in _USER_FACING_NOTES.values():
        assert not re.match(r"v\d+:", note), note
        assert not re.search(r"\b[a-z0-9]+_[a-z0-9_]+\b", note), note


class TestIterScheduleRecords:
    """``_iter_schedule_records`` is the guard against the shape bug that made
    both v12's and v14's rewrites silent no-ops on real installs."""

    @pytest.mark.parametrize(
        ("data", "expected_ids"),
        [
            ({"schedules": {"a": {"id": "a"}, "b": {"id": "b"}}}, ["a", "b"]),  # production shape
            ({"schedules": [{"id": "a"}]}, ["a"]),  # legacy/hand-written
            ({"schedules": {}}, []),
            ({"schedules": []}, []),
            ({"schedules": None}, []),
            ({}, []),
            ([], []),
            ("nope", []),
            ({"schedules": {"a": "not-a-record"}}, []),
            ({"schedules": ["not-a-record"]}, []),
        ],
    )
    def test_shape_matrix(self, data, expected_ids):
        from media_preview_generator.upgrade import _iter_schedule_records

        assert [r["id"] for r in _iter_schedule_records(data)] == expected_ids

    def test_records_are_returned_by_reference(self):
        """Callers mutate in place and re-dump; a copy would silently drop
        every edit."""
        from media_preview_generator.upgrade import _iter_schedule_records

        data = {"schedules": {"a": {"id": "a", "priority": 2}}}
        _iter_schedule_records(data)[0]["priority"] = None

        assert data["schedules"]["a"]["priority"] is None


class TestFreshInstallNotice:
    def test_a_brand_new_install_gets_no_settings_migrated_card(self, tmp_path):
        from media_preview_generator.upgrade import run_migrations
        from media_preview_generator.web.settings_manager import SettingsManager

        sm = SettingsManager(config_dir=str(tmp_path))
        run_migrations(sm)

        assert sm.get("_schema_version") == CURRENT_SCHEMA_VERSION
        assert sm.get("_pending_migration_notice") is None

    def test_an_install_upgraded_from_an_older_version_still_gets_the_card(self, tmp_path):
        from media_preview_generator.upgrade import run_migrations
        from media_preview_generator.web.settings_manager import SettingsManager

        (tmp_path / "settings.json").write_text(json.dumps({"_schema_version": 20, "cpu_threads": 2}))
        sm = SettingsManager(config_dir=str(tmp_path))
        run_migrations(sm)

        assert sm.get("_pending_migration_notice")["from"] == 20

    def test_an_install_set_up_with_environment_variables_only_still_gets_the_card(self, tmp_path, monkeypatch):
        from media_preview_generator.upgrade import run_migrations
        from media_preview_generator.web.settings_manager import SettingsManager

        # Before settings.json existed the app was set up with env vars alone: no file, but a real Plex setup.
        monkeypatch.setenv("PLEX_URL", "http://plex.lan:32400")
        monkeypatch.setenv("PLEX_TOKEN", "abc123token")
        sm = SettingsManager(config_dir=str(tmp_path))
        run_migrations(sm)

        assert sm.get("media_servers")[0]["url"] == "http://plex.lan:32400"
        notice = sm.get("_pending_migration_notice")
        assert notice and any("Jellyfin or Emby next to Plex" in note for note in notice["notes"])
        # What's New already treats it as an upgrade; the card now agrees.
        assert sm.get("last_seen_version") == "0.0.0"


class TestInterruptedUpgrade:
    def test_the_next_start_keeps_the_first_copy_and_its_notes(self, tmp_path):
        from media_preview_generator import upgrade
        from media_preview_generator.web.settings_manager import SettingsManager

        seeded = {"_schema_version": 22, "max_concurrent_jobs": 3}
        (tmp_path / "settings.json").write_text(json.dumps(seeded))
        sm = SettingsManager(config_dir=str(tmp_path))

        with patch.object(upgrade, "_migrate_to_v25", side_effect=KeyboardInterrupt), pytest.raises(KeyboardInterrupt):
            upgrade._migrate_schema(sm)
        restarted = SettingsManager(config_dir=str(tmp_path))
        upgrade._migrate_schema(restarted)

        notice = restarted.get("_pending_migration_notice")
        assert json.loads(Path(notice["backup"]).read_text()) == seeded
        assert upgrade._newest_pre_upgrade_copy(str(restarted.settings_file)) == notice["backup"]
        assert len(upgrade._pre_upgrade_copies(str(restarted.settings_file))) == 1
        assert _USER_FACING_NOTES[23] in notice["notes"]
        assert restarted.get(upgrade._UPGRADE_IN_PROGRESS_KEY) is None

    def test_settings_changed_on_the_older_build_in_between_are_copied_too_and_the_card_names_both(self, tmp_path):
        from media_preview_generator import upgrade
        from media_preview_generator.web.notifications import _build_schema_migration_notification
        from media_preview_generator.web.settings_manager import SettingsManager

        seeded = {"_schema_version": 22, "max_concurrent_jobs": 3}
        path = tmp_path / "settings.json"
        path.write_text(json.dumps(seeded))
        sm = SettingsManager(config_dir=str(tmp_path))
        with patch.object(upgrade, "_migrate_to_v25", side_effect=KeyboardInterrupt), pytest.raises(KeyboardInterrupt):
            upgrade._migrate_schema(sm)

        # The older build keeps what it doesn't know and saves the user's change.
        changed = {**json.loads(path.read_text()), "log_level": "DEBUG"}
        # Cut off between two steps. Cut off inside one, what differs may be that step's half-written work.
        del changed[upgrade._UPGRADE_IN_PROGRESS_KEY]["half_done"]
        path.write_text(json.dumps(changed))
        restarted = SettingsManager(config_dir=str(tmp_path))
        upgrade._migrate_schema(restarted)

        notice = restarted.get("_pending_migration_notice")
        assert json.loads(Path(notice["earlier_backup"]).read_text()) == seeded
        assert json.loads(Path(notice["backup"]).read_text()) == changed
        with patch("media_preview_generator.web.settings_manager.get_settings_manager", return_value=restarted):
            body = _build_schema_migration_notification()["body_html"]
        assert notice["backup"] in body and notice["earlier_backup"] in body

    @pytest.mark.parametrize("cut_offs", [1, 2], ids=["once", "again-before-that-step"])
    def test_a_step_cut_off_halfway_keeps_the_first_copy_and_takes_no_other(self, tmp_path, cut_offs):
        """What a half-run step wrote isn't the settings from before the upgrade."""
        from media_preview_generator import upgrade
        from media_preview_generator.web.settings_manager import SettingsManager

        seeded = {"_schema_version": 22, "max_concurrent_jobs": 3}
        (tmp_path / "settings.json").write_text(json.dumps(seeded))

        def half_a_step(sm):
            sm.set("half_written", True)
            raise KeyboardInterrupt

        with patch.object(upgrade, "_migrate_to_v25", half_a_step), pytest.raises(KeyboardInterrupt):
            upgrade._migrate_schema(SettingsManager(config_dir=str(tmp_path)))
        if cut_offs == 2:
            with (
                patch.object(upgrade, "_migrate_to_v23", side_effect=KeyboardInterrupt),
                pytest.raises(KeyboardInterrupt),
            ):
                upgrade._migrate_schema(SettingsManager(config_dir=str(tmp_path)))
        restarted = SettingsManager(config_dir=str(tmp_path))
        upgrade._migrate_schema(restarted)

        notice = restarted.get("_pending_migration_notice")
        assert json.loads(Path(notice["backup"]).read_text()) == seeded
        assert "earlier_backup" not in notice
        assert len(upgrade._pre_upgrade_copies(str(restarted.settings_file))) == 1
        assert restarted.get(upgrade._UPGRADE_IN_PROGRESS_KEY) is None


class TestWrongTypedSettings:
    """A settings.json edited by hand must not stop the app from starting."""

    _PLEX = {"id": "plex-default", "type": "plex", "name": "Plex", "url": "http://p:32400"}

    @pytest.mark.parametrize(
        "bad",
        [
            {"_schema_version": "24"},
            {"_schema_version": None},
            {"recently_added_enabled": True, "recently_added_lookback_hours": "x"},
            {"plex_url": 5, "plex_token": ["t"]},
            {"plex_url": "http://p", "plex_timeout": "60s"},
            {"plex_url": "http://p", "thumbnail_interval": "10s", "path_mappings": 3},
            {"plex_url": "http://p", "plex_bif_frame_interval": {}},
            {"media_servers": 3},
            {"media_servers": ["x"]},
            {"media_servers": [{**_PLEX, "path_mappings": [{"plex_prefix": 5, "webhook_prefixes": 2}]}]},
            {"media_servers": [{**_PLEX, "exclude_paths": [{"value": 5}], "path_mappings": 4}]},
            {"media_servers": [{**_PLEX, "output": "x"}], "thumbnail_interval": 5},
            {"media_servers": [{**_PLEX, "output": {"webhook_public_url": 5}}]},
            {"media_servers": [_PLEX], "path_mappings": "x", "exclude_paths": 7},
            {"_pending_migration_notice": "x"},
            {"_pending_migration_notice": {"notes": 4}},
            {"_schema_version": 20, "cpu_threads": "four", "gpu_config": 3},
            {"_schema_version": 20, "processing_pause_reasons": [["manual"]]},
            {"_schema_version": 23, "nodes": 4, "nodes_revision": None, "media_servers": [
                {**_PLEX, "markers": {"plex": {"agent": {"url": "http://h:9", "token": "k", "enabled": True}}}}
            ]},
            {"_unfinished_steps": "x", "_v14_retry_attempts": "x", "_upgrade_in_progress": 3},
            {"_schema_version": 20, "worker_groups": "x", "gpu_config": 3},
            {"_schema_version": 20, "worker_groups": [
                {"id": "g", "name": "G", "members": [{"id": "m1", "resource": "cpu", "count": 1, "job_types": ["x"]}]}
            ]},
        ],
    )  # fmt: skip
    def test_the_whole_upgrade_finishes(self, tmp_path, bad):
        from media_preview_generator.upgrade import run_migrations
        from media_preview_generator.web.settings_manager import SettingsManager

        (tmp_path / "settings.json").write_text(json.dumps({"_env_migrated": True, **bad}))
        sm = SettingsManager(config_dir=str(tmp_path))

        run_migrations(sm)

        assert sm.get("_schema_version") == CURRENT_SCHEMA_VERSION

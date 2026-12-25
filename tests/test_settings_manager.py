"""
Tests for the SettingsManager class.

Tests persistent settings storage and configuration status.
"""

import copy
import json
from pathlib import Path

import pytest


class TestSettingsManager:
    """Tests for SettingsManager."""

    @pytest.fixture
    def temp_config_dir(self, tmp_path):
        """Create a temporary config directory."""
        return str(tmp_path)

    @pytest.fixture
    def settings_manager(self, temp_config_dir):
        """Create a SettingsManager with temporary directory."""
        from media_preview_generator.web.settings_manager import SettingsManager

        return SettingsManager(config_dir=temp_config_dir)

    def test_init_creates_empty_settings(self, settings_manager):
        """Test that init creates empty settings when no file exists."""
        assert settings_manager.get_all() == {}

    def test_set_and_get(self, settings_manager):
        """Test setting and getting a value."""
        settings_manager.set("test_key", "test_value")
        assert settings_manager.get("test_key") == "test_value"

    def test_get_with_default(self, settings_manager):
        """Test get with default value."""
        assert settings_manager.get("nonexistent", "default") == "default"

    def test_update_multiple(self, settings_manager):
        """Test updating multiple settings at once."""
        settings_manager.update({"key1": "value1", "key2": "value2", "key3": 123})
        assert settings_manager.get("key1") == "value1"
        assert settings_manager.get("key2") == "value2"
        assert settings_manager.get("key3") == 123

    def test_persistence(self, temp_config_dir):
        """Test that settings persist across instances."""
        from media_preview_generator.web.settings_manager import SettingsManager

        # Create manager and set value
        manager1 = SettingsManager(config_dir=temp_config_dir)
        manager1.set("persistent_key", "persistent_value")

        # Create new manager and verify value persists
        manager2 = SettingsManager(config_dir=temp_config_dir)
        assert manager2.get("persistent_key") == "persistent_value"

    def test_settings_file_created(self, settings_manager, temp_config_dir):
        """Test that settings file is created on save."""
        settings_manager.set("test", "value")
        settings_file = Path(temp_config_dir) / "settings.json"
        assert settings_file.exists()

        with open(settings_file) as f:
            data = json.load(f)
        assert data["test"] == "value"


class TestLoadFailedFlag:
    def test_reload_clears_load_failed_once_the_file_is_valid(self, tmp_path):
        from media_preview_generator.web.settings_manager import SettingsManager

        (tmp_path / "settings.json").write_text("{not json")
        manager = SettingsManager(config_dir=str(tmp_path))
        assert manager._load_failed is True

        (tmp_path / "settings.json").write_text("{}")
        manager.reload()
        assert manager._load_failed is False


class TestUnreadableSettingsMessage:
    """The log names the backup to put back when settings.json can't be read."""

    @staticmethod
    def _load_error(config_dir) -> str:
        from loguru import logger

        from media_preview_generator.web.settings_manager import SettingsManager

        (config_dir / "settings.json").write_text("{not json")
        lines: list[str] = []
        sink = logger.add(lambda m: lines.append(m.record["message"]), level="ERROR")
        try:
            SettingsManager(config_dir=str(config_dir))
        finally:
            logger.remove(sink)
        (line,) = lines
        return line

    def test_names_the_newest_backup_that_can_be_read(self, tmp_path):
        (tmp_path / "settings.json.20261201-000000.bak").write_text("{}")
        newest_readable = tmp_path / "settings.json.20261202-000000.bak"
        newest_readable.write_text("{}")
        (tmp_path / "settings.json.20261203-000000.bak").write_text('{"cut short')
        (tmp_path / "settings.json.bak").write_text("{}")  # written by an old app version

        line = self._load_error(tmp_path)

        assert f"A backup is at {newest_readable} (mv it to {tmp_path / 'settings.json'}" in line

    def test_names_the_old_versions_backup_when_there_is_no_other(self, tmp_path):
        (tmp_path / "settings.json.bak").write_text("{}")

        assert f"A backup is at {tmp_path / 'settings.json.bak'} " in self._load_error(tmp_path)

    def test_names_none_when_no_backup_can_be_read(self, tmp_path):
        (tmp_path / "settings.json.20261203-000000.bak").write_text("[]")

        assert "A backup is at" not in self._load_error(tmp_path)


class TestAFailedSaveChangesNothing:
    """The user is told the save failed, so the app must not act on the value, nor write it with the next save."""

    SAVED = {
        "kept": 1,
        "dismissed_notifications": ["old"],
        "gpu_config": [{"device": "/a", "enabled": True, "workers": 1}],
    }
    SETUP_STATE = {"step": 2, "data": {"name": "Home"}}

    @pytest.mark.parametrize(
        ("write", "error"),
        [
            pytest.param(lambda sm: sm.set("kept", 2), OSError, id="set"),
            pytest.param(lambda sm: sm.update({"kept": 2, "gpu_threads": 4}), OSError, id="update"),
            pytest.param(lambda sm: sm.update({"kept": 2, "gpu_threads": "abc"}), ValueError, id="update-bad-value"),
            pytest.param(lambda sm: sm.apply_changes({"new": 2}, ["kept"]), OSError, id="apply_changes"),
            pytest.param(lambda sm: sm.dismiss_notification_permanent("new"), OSError, id="dismiss-notification"),
            pytest.param(lambda sm: sm.reset_dismissed_notifications(), OSError, id="reset-dismissed"),
            pytest.param(lambda sm: sm.set_setup_state(3, {"name": "Other"}), OSError, id="setup-state"),
        ],
    )
    def test_memory_and_the_next_save_hold_the_previous_values(self, tmp_path, monkeypatch, write, error):
        from media_preview_generator.web.settings_manager import SettingsManager

        def disk_full(*args, **kwargs):
            raise OSError("No space left on device")

        sm = SettingsManager(config_dir=str(tmp_path))
        sm.apply_changes(updates=copy.deepcopy(self.SAVED))
        sm.set_setup_state(**self.SETUP_STATE)

        with monkeypatch.context() as patched:
            patched.setattr("media_preview_generator.utils.atomic_json_save_with_backup", disk_full)
            with pytest.raises(error):
                write(sm)

        assert sm.get_all() == self.SAVED
        assert sm.get_setup_state() == self.SETUP_STATE
        sm.set("unrelated", True)
        assert json.loads((tmp_path / "settings.json").read_text()) == {**self.SAVED, "unrelated": True}
        assert json.loads((tmp_path / "setup_state.json").read_text()) == self.SETUP_STATE


class TestSettingsManagerProperties:
    """Tests for SettingsManager property methods."""

    @pytest.fixture
    def settings_manager(self, tmp_path):
        """Create a SettingsManager with temporary directory."""
        from media_preview_generator.web.settings_manager import SettingsManager

        return SettingsManager(config_dir=str(tmp_path))

    def test_plex_url_property(self, settings_manager):
        """Test plex_url property."""
        settings_manager.set("plex_url", "http://localhost:32400")
        assert settings_manager.plex_url == "http://localhost:32400"

    def test_plex_token_property(self, settings_manager):
        """Test plex_token property."""
        settings_manager.plex_token = "test-token-123"
        assert settings_manager.plex_token == "test-token-123"

    def test_plex_verify_ssl_defaults_true(self, settings_manager):
        """Test plex_verify_ssl defaults to True when unset."""
        assert settings_manager.plex_verify_ssl is True

    def test_plex_verify_ssl_saved_true(self, settings_manager):
        """Test plex_verify_ssl persists True across a reload."""
        from media_preview_generator.web.settings_manager import SettingsManager

        settings_manager.set("plex_verify_ssl", True)
        assert SettingsManager(config_dir=str(settings_manager.config_dir)).plex_verify_ssl is True

    def test_plex_verify_ssl_saved_false(self, settings_manager):
        """Test plex_verify_ssl persists False across a reload (default is True)."""
        from media_preview_generator.web.settings_manager import SettingsManager

        settings_manager.set("plex_verify_ssl", False)
        assert settings_manager.plex_verify_ssl is False
        assert SettingsManager(config_dir=str(settings_manager.config_dir)).plex_verify_ssl is False

    def test_cpu_threads_default_when_missing(self, settings_manager):
        """Test cpu_threads defaults to 1 when key is not set."""
        assert settings_manager.cpu_threads == 1

    def test_cpu_threads_zero_preserved(self, settings_manager):
        """Test cpu_threads=0 is preserved (issue #142)."""
        settings_manager.cpu_threads = 0
        assert settings_manager.cpu_threads == 0
        from media_preview_generator.web.settings_manager import SettingsManager

        sm2 = SettingsManager(config_dir=str(settings_manager.config_dir))
        assert sm2.cpu_threads == 0

    def test_thumbnail_interval_property(self, settings_manager):
        """Test thumbnail_interval property."""
        settings_manager.set("thumbnail_interval", 5)
        assert settings_manager.thumbnail_interval == 5

    @pytest.mark.parametrize(
        ("saved", "seconds"),
        [
            ({"thumbnail_interval": 5}, 5),
            ({"plex_bif_frame_interval": 7}, 7),
            ({"thumbnail_interval": "10s"}, 10),
            ({"thumbnail_interval": 0}, 10),
            ({}, 10),
        ],
        ids=["saved", "old-key", "not-a-number", "zero", "unset"],
    )
    def test_thumbnail_interval_follows_the_rule_extraction_uses(self, settings_manager, monkeypatch, saved, seconds):
        monkeypatch.delenv("PLEX_BIF_FRAME_INTERVAL", raising=False)
        settings_manager.apply_changes(updates=saved)

        assert settings_manager.thumbnail_interval == seconds

    @pytest.mark.parametrize("workers", ["two", None, [2]], ids=["text", "null", "list"])
    def test_a_hand_written_worker_count_that_isnt_a_number_counts_as_none(self, settings_manager, workers):
        from media_preview_generator.config.validation import thread_totals_from_ui_settings

        gpus = [{"device": "/a", "workers": workers}, {"device": "/b", "workers": "3"}]
        settings_manager.apply_changes(updates={"gpu_config": gpus})

        assert settings_manager.gpu_threads == 3
        assert thread_totals_from_ui_settings({"gpu_config": gpus, "cpu_threads": 0}) == (3, 0)


class TestGpuConfig:
    """Tests for gpu_config property and computed gpu_threads."""

    @pytest.fixture
    def settings_manager(self, tmp_path):
        from media_preview_generator.web.settings_manager import SettingsManager

        return SettingsManager(config_dir=str(tmp_path))

    def test_gpu_config_returns_the_saved_list(self, settings_manager):
        config = [
            {
                "device": "/dev/dri/renderD128",
                "name": "GPU 0",
                "type": "vaapi",
                "enabled": True,
                "workers": 2,
                "ffmpeg_threads": 4,
            },
        ]
        settings_manager.set("gpu_config", config)
        assert settings_manager.gpu_config == config

    def test_gpu_threads_computed_from_gpu_config(self, settings_manager):
        """Test gpu_threads is the sum of workers across enabled GPUs."""
        settings_manager.set(
            "gpu_config",
            [
                {
                    "device": "/dev/gpu0",
                    "name": "GPU 0",
                    "type": "vaapi",
                    "enabled": True,
                    "workers": 3,
                    "ffmpeg_threads": 2,
                },
                {
                    "device": "/dev/gpu1",
                    "name": "GPU 1",
                    "type": "vaapi",
                    "enabled": True,
                    "workers": 2,
                    "ffmpeg_threads": 2,
                },
                {
                    "device": "/dev/gpu2",
                    "name": "GPU 2",
                    "type": "vaapi",
                    "enabled": False,
                    "workers": 5,
                    "ffmpeg_threads": 2,
                },
            ],
        )
        assert settings_manager.gpu_threads == 5

    @pytest.mark.parametrize(
        ("total", "gpus", "expected"),
        [
            pytest.param(4, [(True, 1), (True, 1)], [2, 2], id="even-split"),
            pytest.param(5, [(True, 0), (True, 0)], [3, 2], id="remainder-to-the-first"),
            pytest.param(5, [(True, 0), (True, 0), (False, 7)], [3, 2, 7], id="disabled-gpu-left-alone"),
            pytest.param(2, [(True, 0), (True, 0), (True, 0)], [1, 1, 0], id="fewer-workers-than-gpus"),
            pytest.param("6", [(True, 0), (True, 0)], [3, 3], id="string-from-the-web-form"),
            pytest.param(0, [(True, 3), (True, 2)], [0, 0], id="zero"),
        ],
    )
    def test_a_gpu_threads_update_is_spread_across_enabled_gpus(self, settings_manager, total, gpus, expected):
        from media_preview_generator.web.settings_manager import SettingsManager

        settings_manager.set(
            "gpu_config",
            [{"device": f"/dev/gpu{i}", "enabled": on, "workers": n} for i, (on, n) in enumerate(gpus)],
        )

        settings_manager.update({"gpu_threads": total})

        saved = SettingsManager(config_dir=str(settings_manager.config_dir))
        assert [e["workers"] for e in saved.gpu_config] == expected
        assert saved.gpu_threads == int(total)

    def test_a_gpu_threads_update_does_nothing_when_no_gpu_is_enabled(self, settings_manager):
        settings_manager.set(
            "gpu_config",
            [
                {
                    "device": "/dev/gpu0",
                    "name": "GPU 0",
                    "type": "vaapi",
                    "enabled": False,
                    "workers": 0,
                    "ffmpeg_threads": 2,
                },
            ],
        )
        settings_manager.update({"gpu_threads": 4})
        assert settings_manager.gpu_threads == 0

    def test_gpu_threads_zero_with_empty_config(self, settings_manager):
        """Test gpu_threads returns 0 when gpu_config is empty."""
        assert settings_manager.gpu_config == []
        assert settings_manager.gpu_threads == 0

    def test_update_spreads_gpu_threads_and_stores_the_other_keys(self, settings_manager):
        settings_manager.set(
            "gpu_config",
            [
                {
                    "device": "/dev/gpu0",
                    "name": "GPU 0",
                    "type": "vaapi",
                    "enabled": True,
                    "workers": 1,
                    "ffmpeg_threads": 2,
                },
            ],
        )
        settings_manager.update({"gpu_threads": 3, "cpu_threads": 2})
        assert settings_manager.gpu_threads == 3
        assert settings_manager.cpu_threads == 2


class TestSettingsManagerConfigStatus:
    """Tests for configuration status methods."""

    @pytest.fixture
    def settings_manager(self, tmp_path):
        from media_preview_generator.web.settings_manager import SettingsManager

        return SettingsManager(config_dir=str(tmp_path))

    def test_is_configured_false_when_empty(self, settings_manager):
        """Test is_configured returns False when not configured."""
        assert settings_manager.is_configured() is False

    def test_is_configured_true_when_set(self, settings_manager):
        """Test is_configured returns True when plex_url and plex_token are set."""
        settings_manager.set("plex_url", "http://localhost:32400")
        settings_manager.set("plex_token", "test-token")
        assert settings_manager.is_configured() is True

    def test_is_configured_true_for_jellyfin_only_install(self, settings_manager):
        """A Jellyfin server alone is enough: setup must not ask for Plex."""
        settings_manager.set(
            "media_servers",
            [
                {
                    "id": "jf-1",
                    "type": "jellyfin",
                    "name": "Home Jellyfin",
                    "url": "http://jf.local:8096",
                    "auth": {"method": "api_key", "api_key": "abc123"},
                    "enabled": True,
                }
            ],
        )
        assert settings_manager.is_configured() is True

    def test_is_configured_true_for_emby_only_install(self, settings_manager):
        """An Emby server alone is enough: setup must not ask for Plex."""
        settings_manager.set(
            "media_servers",
            [
                {
                    "id": "emby-1",
                    "type": "emby",
                    "name": "Home Emby",
                    "url": "http://emby.local:8096",
                    "auth": {"method": "api_key", "api_key": "xyz"},
                    "enabled": True,
                }
            ],
        )
        assert settings_manager.is_configured() is True

    def test_is_configured_false_when_only_disabled_servers(self, settings_manager):
        """A disabled server doesn't count, even with a URL and credentials."""
        settings_manager.set(
            "media_servers",
            [
                {
                    "id": "jf-1",
                    "type": "jellyfin",
                    "url": "http://jf.local:8096",
                    "auth": {"api_key": "x"},
                    "enabled": False,
                }
            ],
        )
        assert settings_manager.is_configured() is False

    def test_is_configured_false_when_emby_missing_api_key(self, settings_manager):
        """An Emby server without credentials doesn't count."""
        settings_manager.set(
            "media_servers",
            [
                {
                    "id": "emby-1",
                    "type": "emby",
                    "url": "http://emby.local:8096",
                    "auth": {},
                    "enabled": True,
                }
            ],
        )
        assert settings_manager.is_configured() is False

    def test_is_configured_false_when_jellyfin_missing_api_key(self, settings_manager):
        """A Jellyfin server without credentials doesn't count."""
        settings_manager.set(
            "media_servers",
            [
                {
                    "id": "jf-1",
                    "type": "jellyfin",
                    "url": "http://jf.local:8096",
                    "auth": {},
                    "enabled": True,
                }
            ],
        )
        assert settings_manager.is_configured() is False

    def test_is_configured_false_when_plex_missing_token(self, settings_manager):
        """A Plex server without a token doesn't count."""
        settings_manager.set(
            "media_servers",
            [
                {
                    "id": "plex-1",
                    "type": "plex",
                    "url": "http://plex.local:32400",
                    "auth": {},
                    "enabled": True,
                }
            ],
        )
        assert settings_manager.is_configured() is False

    def test_is_configured_true_when_one_of_many_is_well_configured(self, settings_manager):
        """One well-configured server is enough; a broken one beside it doesn't stop the app."""
        settings_manager.set(
            "media_servers",
            [
                {
                    "id": "emby-good",
                    "type": "emby",
                    "url": "http://emby.local:8096",
                    "auth": {"api_key": "valid-key"},
                    "enabled": True,
                },
                {
                    "id": "jf-broken",
                    "type": "jellyfin",
                    "url": "http://jf.local:8096",
                    "auth": {},
                    "enabled": True,
                },
            ],
        )
        assert settings_manager.is_configured() is True

    def test_is_plex_authenticated_false(self, settings_manager):
        """Test is_plex_authenticated returns False when no token."""
        assert settings_manager.is_plex_authenticated() is False

    def test_is_plex_authenticated_true(self, settings_manager):
        """Test is_plex_authenticated returns True when token set."""
        settings_manager.set("plex_token", "test-token")
        assert settings_manager.is_plex_authenticated() is True


class TestClientIdentifier:
    """Tests for client identifier management."""

    def test_get_client_identifier_generates_id(self, tmp_path):
        """get_client_identifier returns ``plex-preview-generator-`` followed by a version 4 UUID."""
        import re
        import uuid

        from media_preview_generator.web.settings_manager import SettingsManager

        manager = SettingsManager(config_dir=str(tmp_path))

        client_id = manager.get_client_identifier()
        prefix = "plex-preview-generator-"
        assert client_id.startswith(prefix), f"client_id must start with {prefix!r}; got {client_id!r}"
        # Full string must match the canonical UUID-suffixed shape.
        assert re.fullmatch(
            r"plex-preview-generator-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", client_id
        ), f"client_id must match 'plex-preview-generator-<uuid4>'; got {client_id!r}"
        # Suffix must parse as a real UUID (catches regression to a
        # truncated or non-uuid suffix that happens to match the regex).
        suffix = client_id[len(prefix) :]
        parsed = uuid.UUID(suffix)
        assert parsed.version == 4, (
            f"client_id suffix must be a UUID4 (version=4); got version={parsed.version} from {suffix!r}"
        )

    def test_client_identifier_persists(self, tmp_path):
        """Test that client identifier persists across instances."""
        from media_preview_generator.web.settings_manager import SettingsManager

        manager1 = SettingsManager(config_dir=str(tmp_path))
        client_id1 = manager1.get_client_identifier()

        manager2 = SettingsManager(config_dir=str(tmp_path))
        client_id2 = manager2.get_client_identifier()

        assert client_id1 == client_id2


class TestSetupState:
    """Tests for setup wizard state management."""

    @pytest.fixture
    def settings_manager(self, tmp_path):
        """Create a SettingsManager with temporary directory."""
        from media_preview_generator.web.settings_manager import SettingsManager

        return SettingsManager(config_dir=str(tmp_path))

    def test_get_setup_state_empty(self, settings_manager):
        """Test get_setup_state returns empty dict initially."""
        state = settings_manager.get_setup_state()
        assert state == {}

    def test_set_setup_state(self, settings_manager):
        """Test set_setup_state saves state."""
        settings_manager.set_setup_state(2, {"server": "test-server"})
        state = settings_manager.get_setup_state()
        assert state["step"] == 2
        assert state["data"]["server"] == "test-server"

    def test_get_setup_step(self, settings_manager):
        """Test get_setup_step returns current step."""
        assert settings_manager.get_setup_step() == 0  # Not started
        settings_manager.set_setup_state(3, {})
        assert settings_manager.get_setup_step() == 3

    def test_clear_setup_state(self, settings_manager, tmp_path):
        """Test clear_setup_state removes state."""
        settings_manager.set_setup_state(2, {"data": "test"})
        settings_manager.clear_setup_state()

        assert settings_manager.get_setup_state() == {}
        setup_file = Path(tmp_path) / "setup_state.json"
        assert not setup_file.exists()

    def test_complete_setup(self, settings_manager):
        """Test complete_setup marks setup as complete."""
        settings_manager.set_setup_state(4, {"final": "data"})
        settings_manager.complete_setup()

        assert settings_manager.is_setup_complete() is True
        assert settings_manager.get_setup_state() == {}

    @pytest.mark.parametrize(
        "content",
        ["[1]", "null", '"x"', '{"step": "2"}', '{"step": null}', '{"step": true}', '{"step": 2, "data": []}'],
    )
    def test_a_state_file_of_another_shape_reads_as_not_started(self, tmp_path, content):
        """Setup isn't finished here, so every page asks is_setup_complete, which compares the step with a number."""
        from media_preview_generator.web.settings_manager import SettingsManager

        (tmp_path / "setup_state.json").write_text(content)

        sm = SettingsManager(config_dir=str(tmp_path))

        assert sm.get_setup_state() == {}
        assert sm.get_setup_step() == 0
        assert sm.is_setup_complete() is False

    @pytest.mark.parametrize(("step", "data"), [("2", {}), (None, {}), (True, {}), (2, None), (2, [])])
    def test_a_state_of_another_shape_is_refused_and_not_kept(self, settings_manager, step, data):
        settings_manager.set_setup_state(1, {"server": "Home"})

        with pytest.raises(ValueError, match="setup_state.json"):
            settings_manager.set_setup_state(step, data)

        assert settings_manager.get_setup_state() == {"step": 1, "data": {"server": "Home"}}
        assert settings_manager.is_setup_complete() is False


class TestApplyChanges:
    """Tests for the apply_changes batch update method."""

    @pytest.fixture
    def settings_manager(self, tmp_path):
        from media_preview_generator.web.settings_manager import SettingsManager

        return SettingsManager(config_dir=str(tmp_path))

    def test_apply_updates_only(self, settings_manager):
        settings_manager.apply_changes(updates={"a": 1, "b": 2})
        assert settings_manager.get("a") == 1
        assert settings_manager.get("b") == 2

    def test_apply_deletes_only(self, settings_manager):
        settings_manager.set("x", 10)
        settings_manager.apply_changes(deletes=["x"])
        assert settings_manager.get("x") is None

    def test_apply_updates_and_deletes(self, settings_manager):
        settings_manager.set("old_key", "old_val")
        settings_manager.apply_changes(
            updates={"new_key": "new_val"},
            deletes=["old_key"],
        )
        assert settings_manager.get("new_key") == "new_val"
        assert settings_manager.get("old_key") is None

    def test_apply_noop(self, settings_manager):
        """apply_changes with no args saves without error."""
        settings_manager.set("keep", True)
        settings_manager.apply_changes()
        assert settings_manager.get("keep") is True

    def test_deleting_nonexistent_key_is_safe(self, settings_manager):
        settings_manager.apply_changes(deletes=["no_such_key"])
        assert settings_manager.get("no_such_key") is None


class TestGpuConfigEdgeCases:
    """Edge-case tests for GPU config handling."""

    @pytest.fixture
    def settings_manager(self, tmp_path):
        from media_preview_generator.web.settings_manager import SettingsManager

        return SettingsManager(config_dir=str(tmp_path))

    def test_gpu_config_none_returns_empty_list(self, settings_manager):
        """gpu_config returns [] when stored value is None."""
        settings_manager.set("gpu_config", None)
        assert settings_manager.gpu_config == []

    def test_gpu_config_non_list_returns_empty_list(self, settings_manager):
        """gpu_config returns [] when stored value is a string or int."""
        settings_manager.set("gpu_config", "invalid")
        assert settings_manager.gpu_config == []
        settings_manager.set("gpu_config", 42)
        assert settings_manager.gpu_config == []

    def test_gpu_config_filters_non_dict_entries(self, settings_manager):
        """gpu_config filters out non-dict entries in the list."""
        settings_manager.set(
            "gpu_config",
            [
                {"device": "cuda", "enabled": True, "workers": 1},
                "bad_entry",
                None,
                42,
                {"device": "vaapi", "enabled": False, "workers": 0},
            ],
        )
        result = settings_manager.gpu_config
        assert len(result) == 2
        assert result[0]["device"] == "cuda"
        assert result[1]["device"] == "vaapi"

    def test_gpu_threads_with_malformed_entries(self, settings_manager):
        """gpu_threads ignores non-dict entries in gpu_config."""
        settings_manager.set(
            "gpu_config",
            [
                {"device": "cuda", "enabled": True, "workers": 3},
                "not_a_dict",
                None,
            ],
        )
        assert settings_manager.gpu_threads == 3

    def test_gpu_threads_missing_workers_key(self, settings_manager):
        """gpu_threads defaults workers to 0 when key is missing."""
        settings_manager.set(
            "gpu_config",
            [{"device": "cuda", "enabled": True}],
        )
        assert settings_manager.gpu_threads == 0

    def test_distribute_gpu_threads_with_none_config(self, settings_manager):
        """A gpu_threads update does nothing when gpu_config is None."""
        settings_manager.set("gpu_config", None)
        settings_manager.update({"gpu_threads": 5})
        assert settings_manager.get("gpu_config") is None

    def test_distribute_gpu_threads_with_non_list_config(self, settings_manager):
        """A gpu_threads update does nothing when gpu_config is not a list."""
        settings_manager.set("gpu_config", "invalid")
        settings_manager.update({"gpu_threads": 5})
        assert settings_manager.get("gpu_config") == "invalid"

    def test_distribute_gpu_threads_with_malformed_entries(self, settings_manager):
        """A gpu_threads update drops non-dict entries."""
        settings_manager.set(
            "gpu_config",
            [
                {"device": "cuda", "enabled": True, "workers": 0},
                "not_a_dict",
                None,
            ],
        )
        settings_manager.update({"gpu_threads": 3})
        config = settings_manager.gpu_config
        assert len(config) == 1
        assert config[0]["workers"] == 3

    def test_update_does_not_mutate_caller_dict(self, settings_manager):
        """update() should not modify the dict passed to it."""
        settings_manager.set(
            "gpu_config",
            [
                {
                    "device": "cuda",
                    "type": "nvidia",
                    "name": "GPU",
                    "enabled": True,
                    "workers": 0,
                    "ffmpeg_threads": 2,
                },
            ],
        )
        payload = {"gpu_threads": 3, "cpu_threads": 2}
        settings_manager.update(payload)
        assert "gpu_threads" in payload
        assert payload["gpu_threads"] == 3


class TestSingletonInitDeadlockRegression:
    """``get_settings_manager`` holds a non-reentrant lock while it builds the manager, and the build can save.

    Repairing a hand-written node record saves ``settings.json``, and a save asks how many backups to keep. That
    question must not go through ``get_settings_manager``, or the app hangs at start with nothing in the log.
    """

    def test_building_the_singleton_does_not_deadlock_when_it_has_to_save(self, tmp_path):
        import threading

        from media_preview_generator.upgrade import _CURRENT_SCHEMA_VERSION
        from media_preview_generator.web.settings_manager import (
            get_settings_manager,
            reset_settings_manager,
        )

        node = {"name": "helper", "url": "http://helper:8765", "key": "k", "enabled": True}
        (tmp_path / "settings.json").write_text(
            json.dumps({"_schema_version": _CURRENT_SCHEMA_VERSION, "nodes": [node]})
        )
        reset_settings_manager()
        result: dict = {}

        thread = threading.Thread(
            target=lambda: result.update(manager=get_settings_manager(str(tmp_path))), daemon=True
        )
        thread.start()
        thread.join(timeout=5.0)

        # A hung thread still holds the lock, so reset_settings_manager would hang the test run with it.
        assert not thread.is_alive(), "get_settings_manager() did not return: a save during the build re-entered it"
        try:
            assert result["manager"].get("nodes")[0]["id"]
            assert json.loads((tmp_path / "settings.json").read_text())["nodes"][0]["id"]
        finally:
            reset_settings_manager()


class TestResolveFrameInterval:
    """Tests for ``config.resolve_frame_interval``, the read-side fallback.

    Lookup order under test:
      1. ``server_output["frame_interval"]`` -- per-server override wins when set.
      2. The global ``thumbnail_interval`` from the SettingsManager singleton.
      3. The documented 10s default.

    The fallback keeps the frame spacing written into a preview file equal to the spacing FFmpeg extracted at when a
    server entry has no ``output.frame_interval``.
    """

    @pytest.fixture(autouse=True)
    def _isolate(self, tmp_path, monkeypatch):
        from media_preview_generator.web.settings_manager import reset_settings_manager

        monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
        reset_settings_manager()
        yield
        reset_settings_manager()

    def test_returns_per_server_value_when_set(self):
        from media_preview_generator.config import resolve_frame_interval
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().update({"thumbnail_interval": 5})  # global is 5

        # Per-server explicitly set to 3 -- wins over global.
        assert resolve_frame_interval({"frame_interval": 3}) == 3

    def test_falls_back_to_global_when_per_server_missing(self):
        from media_preview_generator.config import resolve_frame_interval
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().update({"thumbnail_interval": 7})

        # Output dict has no frame_interval key -- must use global, not 10.
        assert resolve_frame_interval({"adapter": "jellyfin_trickplay"}) == 7

    def test_falls_back_to_global_when_output_is_none(self):
        from media_preview_generator.config import resolve_frame_interval
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().update({"thumbnail_interval": 4})

        assert resolve_frame_interval(None) == 4

    def test_rejects_non_int_per_server_value(self):
        """A garbage frame_interval (e.g. string from a hand-edit) must not poison
        the chain; we fall through to the global instead of crashing or returning
        a non-int."""
        from media_preview_generator.config import resolve_frame_interval
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().update({"thumbnail_interval": 6})

        assert resolve_frame_interval({"frame_interval": "not-a-number"}) == 6

    def test_rejects_zero_per_server_value(self):
        from media_preview_generator.config import resolve_frame_interval
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().update({"thumbnail_interval": 8})

        # 0 would cause divide-by-zero in fps = 1/interval; fall through.
        assert resolve_frame_interval({"frame_interval": 0}) == 8

    def test_final_fallback_to_ten_when_nothing_set(self):
        """No per-server override, no global setting -- documented 10s default."""
        from media_preview_generator.config import resolve_frame_interval

        # SettingsManager singleton was reset by the fixture; .get returns None.
        assert resolve_frame_interval({}) == 10
        assert resolve_frame_interval(None) == 10


def test_unchanged_pause_reason_writes_no_file_or_backup(tmp_path):
    from media_preview_generator.utils import timestamped_backups
    from media_preview_generator.web.settings_manager import SettingsManager

    sm = SettingsManager(str(tmp_path))
    assert sm.set_processing_pause_reason("quiet_hours", True) is True
    path = Path(sm.settings_file)
    content, mtime_ns = path.read_text(), path.stat().st_mtime_ns
    backups = timestamped_backups(str(path))

    for _ in range(3):
        assert sm.set_processing_pause_reason("quiet_hours", True) is False

    assert path.read_text() == content
    assert path.stat().st_mtime_ns == mtime_ns
    assert timestamped_backups(str(path)) == backups


def test_a_pause_change_logs_one_line_in_the_apps_own_words_and_a_repeat_none(tmp_path):
    from loguru import logger

    from media_preview_generator.web.settings_manager import SettingsManager

    sm = SettingsManager(str(tmp_path))
    lines: list[str] = []
    sink = logger.add(lambda m: lines.append(m.record["message"]), level="INFO")
    try:
        sm.set_processing_pause_reason("manual", True)
        sm.set_processing_pause_reason("manual", True)
        sm.set_processing_pause_reason("manual", False)
        sm.set_processing_pause_reason("quiet_hours", True)
        sm.set_processing_pause_reason("manual", True)
        sm.set_processing_pause_reason("quiet_hours", False)
        sm.set_processing_pause_reason("quiet_hours", True)
        sm.set_processing_pause_reason("manual", False)
        sm.set_processing_pause_reason("quiet_hours", False)
    finally:
        logger.remove(sink)

    assert [line for line in lines if "rocessing" in line] == [
        "Processing paused (Pause all)",
        "Processing resumed (Pause all ended)",
        "Processing paused (Pause schedule)",
        "Processing stays paused (Pause all; Pause schedule is still on)",
        "Processing stays paused (Pause schedule ended; Pause all is still on)",
        "Processing stays paused (Pause schedule; Pause all is still on)",
        "Processing stays paused (Pause all ended; Pause schedule is still on)",
        "Processing resumed (Pause schedule ended)",
    ]


class TestSettingsManagerWebhookMigration:
    """Loading settings moves the old global Plex webhook keys onto the Plex server."""

    def test_migration_moves_url_onto_plex_server(self, tmp_path):
        from media_preview_generator.web.settings_manager import SettingsManager

        cfg = tmp_path / "config"
        cfg.mkdir()
        (cfg / "settings.json").write_text(
            json.dumps(
                {
                    "plex_webhook_public_url": "http://legacy.example/api/webhooks/plex",
                    "plex_webhook_enabled": True,
                    "media_servers": [
                        {
                            "id": "plex-1",
                            "type": "plex",
                            "name": "Plex",
                            "enabled": True,
                            "url": "http://p:32400",
                            "auth": {},
                            "output": {"adapter": "plex_bundle"},
                        }
                    ],
                }
            )
        )

        sm = SettingsManager(config_dir=str(cfg))

        # Legacy keys gone
        assert sm.get("plex_webhook_public_url") is None
        assert sm.get("plex_webhook_enabled") is None
        # Migrated onto plex-1 output
        plex = sm.get("media_servers")[0]
        assert plex["output"]["webhook_public_url"] == "http://legacy.example/api/webhooks/plex"
        assert plex["output"]["webhook_enabled"] is True

    def test_migration_drops_keys_when_no_plex_server(self, tmp_path):
        from media_preview_generator.web.settings_manager import SettingsManager

        cfg = tmp_path / "config"
        cfg.mkdir()
        (cfg / "settings.json").write_text(
            json.dumps(
                {
                    "plex_webhook_public_url": "http://legacy/api/webhooks/plex",
                    "media_servers": [],
                }
            )
        )

        sm = SettingsManager(config_dir=str(cfg))
        assert sm.get("plex_webhook_public_url") is None
        assert sm.get("media_servers") == []

    @pytest.mark.parametrize(
        "saved",
        [
            {"plex_webhook_public_url": 7, "media_servers": [{"type": "plex"}]},
            {"plex_webhook_public_url": "http://old", "media_servers": 7},
            {"plex_webhook_enabled": True, "media_servers": "plex"},
            {"plex_webhook_public_url": "http://old", "media_servers": [{"type": "plex", "output": "text"}]},
        ],
        ids=["url-not-text", "servers-a-number", "servers-text", "output-text"],
    )
    def test_a_wrong_typed_value_never_stops_the_settings_loading(self, tmp_path, saved):
        from media_preview_generator.web.settings_manager import SettingsManager

        (tmp_path / "settings.json").write_text(json.dumps(saved))

        sm = SettingsManager(config_dir=str(tmp_path))

        assert not sm.load_failed
        assert sm.get("media_servers") is not None


def _group(group_id: str, **member) -> dict:
    return {
        "id": group_id,
        "name": group_id.title(),
        "members": [{"id": "m1", "resource": "cpu", "count": 2, "job_types": ["preview"], **member}],
    }


class TestHandWrittenWorkerGroups:
    """A group typed into settings.json wrongly is left out, so Settings still loads and it can be added again."""

    @staticmethod
    def _load(tmp_path, groups, **other):
        from loguru import logger

        from media_preview_generator.web.settings_manager import SettingsManager

        (tmp_path / "settings.json").write_text(json.dumps({"worker_groups": groups, **other}))
        warnings: list[str] = []
        sink = logger.add(lambda m: warnings.append(m.record["message"]), level="WARNING")
        try:
            sm = SettingsManager(config_dir=str(tmp_path))
        finally:
            logger.remove(sink)
        return sm, warnings

    @pytest.mark.parametrize(
        "bad",
        [_group("bad", count="2"), _group("good"), {"id": "bad", "name": "Bad"}, "text"],
        ids=["count-in-quotes", "duplicate-id", "no-members", "not-an-object"],
    )
    def test_only_the_bad_group_is_left_out_and_named(self, tmp_path, bad):
        sm, warnings = self._load(tmp_path, [_group("good"), bad, _group("other")])

        assert [g["id"] for g in sm.worker_groups] == ["good", "other"]
        assert sm.cpu_threads == 4
        (warning,) = warnings
        assert "Settings → Workers" in warning

    def test_a_group_that_takes_the_total_past_the_limit_is_left_out(self, tmp_path):
        groups = [_group(f"g{n}", count=32) for n in range(3)]

        sm, _ = self._load(tmp_path, groups)

        assert [g["id"] for g in sm.worker_groups] == ["g0", "g1"]

    def test_a_value_that_isnt_a_list_uses_the_old_worker_counts(self, tmp_path):
        sm, warnings = self._load(tmp_path, {"id": "g"}, cpu_threads=3)

        assert [(g["id"], sm.cpu_threads) for g in sm.worker_groups] == [("legacy-cpu", 3)]
        assert len(warnings) == 1

    def test_the_file_keeps_what_was_written_until_the_next_save(self, tmp_path):
        groups = [_group("bad", count="2")]

        sm, _ = self._load(tmp_path, groups)
        on_disk = json.loads((tmp_path / "settings.json").read_text())
        sm.set("unrelated", True)

        assert on_disk["worker_groups"] == groups
        assert json.loads((tmp_path / "settings.json").read_text())["worker_groups"] == []

    def test_a_valid_list_is_left_as_it_is_and_says_nothing(self, tmp_path):
        sm, warnings = self._load(tmp_path, [_group("good")])

        assert sm.get("worker_groups") == [_group("good")]
        assert warnings == []


def test_a_cache_that_fails_to_clear_is_not_reported_as_an_unsaved_setting(tmp_path, monkeypatch):
    from media_preview_generator.web.settings_manager import SettingsManager

    sm = SettingsManager(config_dir=str(tmp_path))

    def broken() -> None:
        raise AttributeError("no cache")

    monkeypatch.setattr("media_preview_generator.config.clear_config_cache", broken)

    with pytest.raises(AttributeError):
        sm.set("kept", 2)

    assert json.loads((tmp_path / "settings.json").read_text()) == {"kept": 2}
    assert sm.get("kept") == 2


def test_a_save_that_changes_nothing_writes_no_file_or_backup(tmp_path):
    from media_preview_generator.utils import timestamped_backups
    from media_preview_generator.web.settings_manager import SettingsManager

    sm = SettingsManager(str(tmp_path))
    sm.set("cpu_threads", 2)
    path = Path(sm.settings_file)
    mtime_ns, backups = path.stat().st_mtime_ns, timestamped_backups(str(path))

    sm.update({"cpu_threads": 2})

    assert path.stat().st_mtime_ns == mtime_ns
    assert timestamped_backups(str(path)) == backups


def test_a_value_memory_already_holds_is_written_when_the_file_differs(tmp_path):
    from media_preview_generator.web.settings_manager import SettingsManager

    sm = SettingsManager(str(tmp_path))
    sm.set("cpu_threads", 2)
    path = Path(sm.settings_file)
    path.write_text(json.dumps({"cpu_threads": 7}))

    sm.set("cpu_threads", 2)

    assert json.loads(path.read_text())["cpu_threads"] == 2

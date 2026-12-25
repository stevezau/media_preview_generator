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


class TestGpuThreadsUpdate:
    def test_gpu_threads_distribution_first_gpus_get_extras(self, tmp_path):
        from media_preview_generator.web.settings_manager import SettingsManager

        sm = SettingsManager(config_dir=str(tmp_path))
        sm.set(
            "gpu_config",
            [
                {"device": "/a", "enabled": True, "workers": 1, "ffmpeg_threads": 2},
                {"device": "/b", "enabled": True, "workers": 1, "ffmpeg_threads": 2},
            ],
        )
        sm.update({"gpu_threads": 3})
        assert [e["workers"] for e in sm.gpu_config] == [2, 1]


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

    def test_gpu_threads_property(self, settings_manager):
        """gpu_threads sums the enabled GPUs' workers; update() spreads a new total evenly, first GPUs taking the rest."""
        settings_manager.set(
            "gpu_config",
            [
                {
                    "device": "/dev/dri/renderD128",
                    "name": "GPU 0",
                    "type": "vaapi",
                    "enabled": True,
                    "workers": 1,
                    "ffmpeg_threads": 2,
                },
                {
                    "device": "/dev/dri/renderD129",
                    "name": "GPU 1",
                    "type": "vaapi",
                    "enabled": True,
                    "workers": 1,
                    "ffmpeg_threads": 2,
                },
            ],
        )
        settings_manager.update({"gpu_threads": 4})
        assert settings_manager.gpu_threads == 4
        # Even distribution: 4 // 2 = 2 each, remainder 0.
        per_gpu_workers = [entry.get("workers") for entry in settings_manager.gpu_config]
        assert per_gpu_workers == [2, 2], (
            f"gpu_threads=4 across 2 enabled GPUs must distribute evenly to [2, 2]; "
            f"got {per_gpu_workers!r}. Regression in the split."
        )

        # Round-robin remainder: 5 // 2 = 2 base, remainder 1 → first GPU gets +1.
        settings_manager.update({"gpu_threads": 5})
        assert settings_manager.gpu_threads == 5
        per_gpu_workers = [entry.get("workers") for entry in settings_manager.gpu_config]
        assert per_gpu_workers == [3, 2], (
            f"gpu_threads=5 across 2 enabled GPUs must distribute as [3, 2] (remainder to first); "
            f"got {per_gpu_workers!r}."
        )

        # The web form delivers strings.
        settings_manager.update({"gpu_threads": "6"})
        assert settings_manager.gpu_threads == 6
        per_gpu_workers = [entry.get("workers") for entry in settings_manager.gpu_config]
        assert per_gpu_workers == [3, 3], f"String '6' must coerce and distribute as [3, 3]; got {per_gpu_workers!r}."

    def test_plex_verify_ssl_defaults_true(self, settings_manager, monkeypatch):
        """Test plex_verify_ssl defaults to True when unset."""
        monkeypatch.delenv("PLEX_VERIFY_SSL", raising=False)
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

    def test_cpu_threads_default_when_missing(self, settings_manager, monkeypatch):
        """Test cpu_threads defaults to 1 when key is not set."""
        monkeypatch.delenv("CPU_THREADS", raising=False)
        assert settings_manager.cpu_threads == 1

    def test_gpu_threads_default_when_missing(self, settings_manager, monkeypatch):
        """Test gpu_threads defaults to 0 when gpu_config is empty."""
        monkeypatch.delenv("GPU_THREADS", raising=False)
        assert settings_manager.gpu_threads == 0

    def test_cpu_threads_zero_preserved(self, settings_manager):
        """Test cpu_threads=0 is preserved (issue #142)."""
        settings_manager.cpu_threads = 0
        assert settings_manager.cpu_threads == 0
        from media_preview_generator.web.settings_manager import SettingsManager

        sm2 = SettingsManager(config_dir=str(settings_manager.config_dir))
        assert sm2.cpu_threads == 0

    def test_gpu_threads_zero_preserved(self, settings_manager):
        """Test gpu_threads=0 overwrites a non-zero distribution and survives a reload."""
        settings_manager.set(
            "gpu_config",
            [
                {"device": "/dev/dri/renderD128", "name": "GPU 0", "type": "vaapi", "enabled": True, "workers": 3},
            ],
        )
        assert settings_manager.gpu_threads == 3
        settings_manager.update({"gpu_threads": 0})
        assert settings_manager.gpu_threads == 0
        from media_preview_generator.web.settings_manager import SettingsManager

        assert SettingsManager(config_dir=str(settings_manager.config_dir)).gpu_threads == 0

    def test_thumbnail_interval_property(self, settings_manager):
        """Test thumbnail_interval property."""
        settings_manager.set("thumbnail_interval", 5)
        assert settings_manager.thumbnail_interval == 5


class TestGpuConfig:
    """Tests for gpu_config property and computed gpu_threads."""

    @pytest.fixture
    def settings_manager(self, tmp_path, monkeypatch):
        from media_preview_generator.web.settings_manager import SettingsManager

        monkeypatch.delenv("GPU_THREADS", raising=False)
        monkeypatch.delenv("GPU_SELECTION", raising=False)
        monkeypatch.delenv("FFMPEG_THREADS", raising=False)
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

    def test_a_gpu_threads_update_is_spread_across_enabled_gpus_only(self, settings_manager):
        settings_manager.set(
            "gpu_config",
            [
                {
                    "device": "/dev/gpu0",
                    "name": "GPU 0",
                    "type": "vaapi",
                    "enabled": True,
                    "workers": 0,
                    "ffmpeg_threads": 2,
                },
                {
                    "device": "/dev/gpu1",
                    "name": "GPU 1",
                    "type": "vaapi",
                    "enabled": True,
                    "workers": 0,
                    "ffmpeg_threads": 2,
                },
                {
                    "device": "/dev/gpu2",
                    "name": "GPU 2",
                    "type": "vaapi",
                    "enabled": False,
                    "workers": 0,
                    "ffmpeg_threads": 2,
                },
            ],
        )
        settings_manager.update({"gpu_threads": 5})
        config = settings_manager.gpu_config
        enabled_workers = [e["workers"] for e in config if e["enabled"]]
        assert sum(enabled_workers) == 5
        assert enabled_workers == [3, 2]
        assert config[2]["workers"] == 0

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
    def settings_manager(self, tmp_path, monkeypatch):
        """Create a SettingsManager with clean environment."""
        from media_preview_generator.web.settings_manager import SettingsManager

        # Clear environment variables
        monkeypatch.delenv("PLEX_URL", raising=False)
        monkeypatch.delenv("PLEX_TOKEN", raising=False)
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
        """B1: a multi-server install with only Jellyfin (no Plex) must pass setup."""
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
        """B1: same for an Emby-only install."""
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
        """B1: disabled entries don't count — every enabled entry would have to pass."""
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
        """B1: an Emby/Jellyfin entry with no api_key isn't enough."""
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
        """Audit fix — original suite tested this for Emby only. Jellyfin
        has the same auth contract and the same misconfiguration mode;
        without a per-vendor cell it'd silently regress."""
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
        """Audit fix — same matrix gap for Plex. A Plex entry with no
        token is misconfigured and is_configured must reject."""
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
        # Plex authentication can also come from the legacy plex_token
        # setting, so don't seed that. is_configured should be False.
        assert settings_manager.is_configured() is False

    def test_is_configured_true_when_one_of_many_is_well_configured(self, settings_manager):
        """Audit fix — multi-vendor matrix. The actual contract (per
        ``is_configured``'s docstring) is "at least one enabled server
        passes." A mixed list with one good + one broken still returns
        True. This test pins that contract so a regression that flipped
        to "all must pass" wouldn't ship a UX downgrade silently."""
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
                    "auth": {},  # missing api_key — silently skipped
                    "enabled": True,
                },
            ],
        )
        assert settings_manager.is_configured() is True, (
            "is_configured contract: at least one enabled server must pass — "
            "the well-configured Emby above is enough; the broken Jellyfin is silently skipped"
        )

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

    def test_gpu_threads_with_none_gpu_config(self, settings_manager):
        """gpu_threads returns 0 when gpu_config is None."""
        settings_manager.set("gpu_config", None)
        assert settings_manager.gpu_threads == 0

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

    def test_distribute_fewer_threads_than_gpus(self, settings_manager):
        """2 threads across 3 enabled GPUs: first 2 get 1 each, third gets 0."""
        settings_manager.set(
            "gpu_config",
            [
                {
                    "device": "g0",
                    "type": "t",
                    "name": "G0",
                    "enabled": True,
                    "workers": 0,
                    "ffmpeg_threads": 2,
                },
                {
                    "device": "g1",
                    "type": "t",
                    "name": "G1",
                    "enabled": True,
                    "workers": 0,
                    "ffmpeg_threads": 2,
                },
                {
                    "device": "g2",
                    "type": "t",
                    "name": "G2",
                    "enabled": True,
                    "workers": 0,
                    "ffmpeg_threads": 2,
                },
            ],
        )
        settings_manager.update({"gpu_threads": 2})
        config = settings_manager.gpu_config
        workers = [e["workers"] for e in config]
        assert sum(workers) == 2
        assert workers == [1, 1, 0]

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
    """Lazy-init race guard for the get_settings_manager singleton.

    Pre-fix, ``utils._backup_retention`` called ``get_settings_manager()``
    while ``atomic_json_save_with_backup`` was being driven by the
    singleton's own ``__init__`` (via the ``plex_webhook_*`` migration in
    ``_load``). The outer call held ``_settings_lock`` (non-reentrant); the
    recursive call tried to acquire it again and deadlocked. Triggered on
    first boot for every user upgrading from 3.7.5 (which writes the
    legacy webhook keys), with no error in the logs — the worker just sat
    there. See ``utils._backup_retention`` /
    ``settings_manager._migrate_global_plex_webhook_to_per_server``.
    """

    def test_init_does_not_deadlock_with_legacy_webhook_keys(self, tmp_path):
        import threading

        from media_preview_generator.web.settings_manager import (
            get_settings_manager,
            reset_settings_manager,
        )

        settings_path = tmp_path / "settings.json"
        settings_path.write_text(
            json.dumps(
                {
                    "_schema_version": 6,
                    "plex_url": "http://plex:32400",
                    "plex_token": "fake-token",
                    "plex_webhook_enabled": True,
                    "plex_webhook_public_url": "https://example.com/webhook",
                }
            )
        )

        reset_settings_manager()
        result: dict = {}

        def init_in_thread() -> None:
            from media_preview_generator.upgrade import run_migrations

            sm = get_settings_manager(str(tmp_path))
            run_migrations(sm)
            result["settings"] = sm.get_all()

        t = threading.Thread(target=init_in_thread, daemon=True)
        t.start()
        t.join(timeout=5.0)
        try:
            if t.is_alive():
                pytest.fail(
                    "SettingsManager init deadlocked: get_settings_manager() did "
                    "not return within 5s with legacy plex_webhook_* keys in "
                    "settings.json. The recursive get_settings_manager() call "
                    "from utils._backup_retention re-entered the non-reentrant "
                    "_settings_lock. See utils.py:_backup_retention."
                )

            settings = result["settings"]
            assert "plex_webhook_enabled" not in settings and "plex_webhook_public_url" not in settings
            assert settings["media_servers"][0]["output"]["webhook_public_url"] == "https://example.com/webhook"
        finally:
            reset_settings_manager()


class TestResolveFrameInterval:
    """Tests for ``config.resolve_frame_interval`` -- the read-side fallback (#238).

    Lookup order under test:
      1. ``server_output["frame_interval"]`` -- per-server override wins when set.
      2. The global ``thumbnail_interval`` from the SettingsManager singleton.
      3. The documented 10s default.

    The helper is what stops the BIF multiplier from disagreeing with FFmpeg's
    extraction cadence when a server entry is missing ``output.frame_interval``
    -- the configuration the user's own settings exhibited live for Jellyfin
    and Emby (see plan write-up).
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
    """Settings load migrates legacy global Plex webhook keys onto the Plex server."""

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

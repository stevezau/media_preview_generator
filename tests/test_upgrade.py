"""Tests for the upgrade/migration system.

Tests env var migration, schema migrations, and GPU config building.
"""

import json
import re
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.upgrade import _USER_FACING_NOTES, CURRENT_SCHEMA_VERSION
from tests.helpers.bell import silence_bell_sources
from tests.markers.store_seeds import lock_marker

_ONE_GPU = [("nvidia", "/dev/nvidia0", {"name": "RTX 4090"})]

#: "the config key is absent entirely", distinct from ``config: null``.
_MISSING = object()


@pytest.fixture
def settings_manager(tmp_path, monkeypatch):
    """Create a SettingsManager with clean environment."""
    from media_preview_generator.web.settings_manager import SettingsManager

    monkeypatch.delenv("GPU_THREADS", raising=False)
    monkeypatch.delenv("GPU_SELECTION", raising=False)
    monkeypatch.delenv("FFMPEG_THREADS", raising=False)
    monkeypatch.delenv("PLEX_URL", raising=False)
    monkeypatch.delenv("PLEX_TOKEN", raising=False)
    monkeypatch.delenv("PLEX_LIBRARIES", raising=False)
    monkeypatch.delenv("PLEX_VIDEOS_PATH_MAPPING", raising=False)
    monkeypatch.delenv("PLEX_LOCAL_VIDEOS_PATH_MAPPING", raising=False)
    return SettingsManager(config_dir=str(tmp_path))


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


class TestEnvVarMigration:
    """Tests for environment variable migration."""

    def test_migrates_plex_url(self, settings_manager, monkeypatch):
        from media_preview_generator.upgrade import _migrate_env_vars

        monkeypatch.setenv("PLEX_URL", "http://plex:32400")
        _migrate_env_vars(settings_manager)
        assert settings_manager.get("plex_url") == "http://plex:32400"

    def test_migrates_int_values(self, settings_manager, monkeypatch):
        from media_preview_generator.upgrade import _migrate_env_vars

        monkeypatch.setenv("CPU_THREADS", "4")
        _migrate_env_vars(settings_manager)
        assert settings_manager.get("cpu_threads") == 4

    def test_migrates_bool_values(self, settings_manager, monkeypatch):
        from media_preview_generator.upgrade import _migrate_env_vars

        monkeypatch.setenv("PLEX_VERIFY_SSL", "false")
        _migrate_env_vars(settings_manager)
        assert settings_manager.get("plex_verify_ssl") is False

    def test_skips_existing_keys(self, settings_manager, monkeypatch):
        from media_preview_generator.upgrade import _migrate_env_vars

        settings_manager.set("plex_url", "http://existing:32400")
        monkeypatch.setenv("PLEX_URL", "http://new:32400")
        _migrate_env_vars(settings_manager)
        assert settings_manager.get("plex_url") == "http://existing:32400"

    def test_runs_only_once(self, settings_manager, monkeypatch):
        from media_preview_generator.upgrade import _migrate_env_vars

        monkeypatch.setenv("PLEX_URL", "http://first:32400")
        _migrate_env_vars(settings_manager)
        assert settings_manager.get("plex_url") == "http://first:32400"

        monkeypatch.setenv("PLEX_URL", "http://second:32400")
        _migrate_env_vars(settings_manager)
        assert settings_manager.get("plex_url") == "http://first:32400"

    def test_sets_env_migrated_flag(self, settings_manager, monkeypatch):
        from media_preview_generator.upgrade import _migrate_env_vars

        _migrate_env_vars(settings_manager)
        assert settings_manager.get("_env_migrated") is True

    def test_migrates_libraries(self, settings_manager, monkeypatch):
        from media_preview_generator.upgrade import _migrate_env_vars

        monkeypatch.setenv("PLEX_LIBRARIES", "Movies, TV Shows")
        _migrate_env_vars(settings_manager)
        assert settings_manager.get("selected_libraries") == ["Movies", "TV Shows"]


class TestEnvVarMigrationExtended:
    """Additional coverage for _migrate_env_vars edge cases."""

    def test_invalid_int_env_var_logged(self, settings_manager, monkeypatch, warnings_logged):
        """Invalid int env var is skipped with a warning, not a crash."""
        from media_preview_generator.upgrade import _migrate_env_vars

        monkeypatch.setenv("CPU_THREADS", "not_a_number")
        _migrate_env_vars(settings_manager)
        assert settings_manager.get("cpu_threads") is None
        assert settings_manager.get("_env_migrated") is True
        assert warnings_logged == [
            "Could not import the CPU_THREADS environment variable (value 'not_a_number' isn't a whole number). "
            "Other settings migrated normally: only this one was skipped. "
            "Set the value in Settings instead, then remove the env var."
        ]

    def test_gpu_config_migrated_from_env(self, settings_manager, monkeypatch):
        """gpu_config is built from GPU env vars during env migration."""
        from media_preview_generator.upgrade import _migrate_env_vars

        monkeypatch.setenv("GPU_THREADS", "2")
        detected = [("nvidia", "cuda", {"name": "RTX 4090"})]
        with patch(
            "media_preview_generator.gpu.detect.detect_all_gpus",
            return_value=detected,
        ):
            _migrate_env_vars(settings_manager)
        config = settings_manager.get("gpu_config")
        assert config is not None
        assert len(config) == 1
        assert config[0]["workers"] == 2

    def test_path_mappings_migrated_from_env(self, settings_manager, monkeypatch):
        """path_mappings are built from legacy env vars during env migration."""
        from media_preview_generator.upgrade import _migrate_env_vars

        monkeypatch.setenv("PLEX_VIDEOS_PATH_MAPPING", "/plex/media")
        monkeypatch.setenv("PLEX_LOCAL_VIDEOS_PATH_MAPPING", "/local/media")
        _migrate_env_vars(settings_manager)
        mappings = settings_manager.get("path_mappings")
        assert mappings is not None
        assert len(mappings) == 1
        assert mappings[0]["plex_prefix"] == "/plex/media"

    def test_a_removed_env_var_is_warned_about_and_not_saved(self, settings_manager, monkeypatch, warnings_logged):
        from media_preview_generator.upgrade import _migrate_env_vars

        monkeypatch.setenv("SORT_BY", "name")
        monkeypatch.setenv("NICE_LEVEL", "5")
        _migrate_env_vars(settings_manager)

        assert settings_manager.get("_env_migrated") is True
        assert warnings_logged == [
            f"Environment variable {name} is deprecated and ignored. Use the Settings page in the web UI instead."
            for name in ("SORT_BY", "NICE_LEVEL")
        ]


@pytest.fixture
def warnings_logged():
    """Messages logged at WARNING or above while the test runs."""
    from loguru import logger

    messages: list[str] = []
    handler_id = logger.add(lambda m: messages.append(m.record["message"]), level="WARNING")
    yield messages
    logger.remove(handler_id)


class TestSeededCpuThreadsClamped:
    """Seeding cpu_threads keeps it within 0-MAX_CPU_THREADS; load_config refuses anything outside."""

    @pytest.mark.parametrize(("raw", "saved"), [("80", 64), ("-3", 0)], ids=["above-max", "negative"])
    def test_env_seed_outside_range_is_clamped_and_logged(
        self, settings_manager, monkeypatch, warnings_logged, raw, saved
    ):
        from media_preview_generator.upgrade import _migrate_env_vars

        monkeypatch.setenv("CPU_THREADS", raw)
        _migrate_env_vars(settings_manager)

        assert settings_manager.get("cpu_threads") == saved
        assert warnings_logged == [
            f"The CPU_THREADS environment variable is {raw}, outside 0-64. Saved {saved} instead."
        ]

    def test_env_seed_at_the_maximum_is_kept(self, settings_manager, monkeypatch, warnings_logged):
        from media_preview_generator.upgrade import _migrate_env_vars

        monkeypatch.setenv("CPU_THREADS", "64")
        _migrate_env_vars(settings_manager)

        assert settings_manager.get("cpu_threads") == 64
        assert warnings_logged == []

    def test_v5_fold_above_max_is_clamped_and_logged(self, settings_manager, warnings_logged):
        from media_preview_generator.upgrade import _migrate_to_v5

        settings_manager.apply_changes({"cpu_threads": 1, "cpu_fallback_threads": 80})
        notes = _migrate_to_v5(settings_manager)

        assert settings_manager.get("cpu_threads") == 64
        assert settings_manager.get("cpu_fallback_threads") is None
        assert "v5: folded cpu_fallback_threads=80 into cpu_threads=64 (was 1)" in notes
        assert warnings_logged == ["The old cpu_fallback_threads setting is 80, outside 0-64. Saved 64 instead."]

    def test_v5_fold_within_range_is_kept(self, settings_manager, warnings_logged):
        from media_preview_generator.upgrade import _migrate_to_v5

        settings_manager.apply_changes({"cpu_threads": 1, "cpu_fallback_threads": 8})
        notes = _migrate_to_v5(settings_manager)

        assert settings_manager.get("cpu_threads") == 8
        assert "v5: folded cpu_fallback_threads=8 into cpu_threads=8 (was 1)" in notes
        assert warnings_logged == []


class TestBuildGpuConfigFromEnv:
    """Tests for _build_gpu_config_from_env helper."""

    def test_returns_none_when_no_env_vars(self, monkeypatch):
        from media_preview_generator.upgrade import _build_gpu_config_from_env

        monkeypatch.delenv("GPU_THREADS", raising=False)
        monkeypatch.delenv("GPU_SELECTION", raising=False)
        monkeypatch.delenv("FFMPEG_THREADS", raising=False)
        result = _build_gpu_config_from_env()
        assert result is None

    def test_builds_config_with_gpu_threads(self, monkeypatch):
        from media_preview_generator.upgrade import _build_gpu_config_from_env

        monkeypatch.setenv("GPU_THREADS", "2")
        detected = [
            ("vaapi", "/dev/dri/renderD128", {"name": "Intel GPU"}),
            ("vaapi", "/dev/dri/renderD129", {"name": "AMD GPU"}),
        ]
        with patch(
            "media_preview_generator.gpu.detect.detect_all_gpus",
            return_value=detected,
        ):
            result = _build_gpu_config_from_env()
        assert result is not None
        assert len(result) == 2
        assert all(entry["enabled"] for entry in result)
        total_workers = sum(e["workers"] for e in result)
        assert total_workers == 2

    def test_gpu_selection_disables_unselected(self, monkeypatch):
        from media_preview_generator.upgrade import _build_gpu_config_from_env

        monkeypatch.setenv("GPU_THREADS", "1")
        monkeypatch.setenv("GPU_SELECTION", "0")
        detected = [
            ("vaapi", "/dev/dri/renderD128", {"name": "Intel GPU"}),
            ("vaapi", "/dev/dri/renderD129", {"name": "AMD GPU"}),
        ]
        with patch(
            "media_preview_generator.gpu.detect.detect_all_gpus",
            return_value=detected,
        ):
            result = _build_gpu_config_from_env()
        assert result is not None
        assert result[0]["enabled"] is True
        assert result[1]["enabled"] is False

    def test_ffmpeg_threads_propagated(self, monkeypatch):
        from media_preview_generator.upgrade import _build_gpu_config_from_env

        monkeypatch.setenv("GPU_THREADS", "1")
        monkeypatch.setenv("FFMPEG_THREADS", "4")
        detected = [("nvidia", "/dev/nvidia0", {"name": "RTX 4090"})]
        with patch(
            "media_preview_generator.gpu.detect.detect_all_gpus",
            return_value=detected,
        ):
            result = _build_gpu_config_from_env()
        assert result[0]["ffmpeg_threads"] == 4

    def test_returns_empty_when_no_gpus_detected(self, monkeypatch):
        from media_preview_generator.upgrade import _build_gpu_config_from_env

        monkeypatch.setenv("GPU_THREADS", "2")
        with patch(
            "media_preview_generator.gpu.detect.detect_all_gpus",
            return_value=[],
        ):
            result = _build_gpu_config_from_env()
        assert result == []


class TestMigrateSchema:
    """Tests for settings schema migration (gpu_threads -> gpu_config)."""

    def test_noop_when_already_at_current_version(self, settings_manager):
        """Migration is skipped when _schema_version is current."""
        from media_preview_generator.upgrade import _migrate_schema

        settings_manager.set("_schema_version", CURRENT_SCHEMA_VERSION)
        settings_manager.set("gpu_threads", 4)
        _migrate_schema(settings_manager)
        assert settings_manager.get("gpu_threads") == 4
        assert settings_manager.get("_schema_version") == CURRENT_SCHEMA_VERSION

    def test_refuses_when_disk_schema_is_newer_than_binary(self, settings_manager):
        """A settings.json from a newer release must refuse to start.

        Silent acceptance would drop unknown fields on the next save — the
        exact failure mode that wiped jobs.json on the tag-drift incident.
        """
        from media_preview_generator.upgrade import SchemaDowngradeError, _migrate_schema

        settings_manager.set("_schema_version", CURRENT_SCHEMA_VERSION + 5)
        with pytest.raises(SchemaDowngradeError) as exc_info:
            _migrate_schema(settings_manager)
        msg = str(exc_info.value)
        assert "Refusing to start" in msg
        assert ".bak" in msg  # always points users at the recovery file
        # The upgrade copy is settings.json.pre-v<N>.bak; saves write settings.json.<timestamp>.bak. A bare
        # settings.json.bak is never created, so don't name it.
        assert f"{settings_manager.settings_file}.pre-v<N>.bak" in msg
        assert f"{settings_manager.settings_file}.<timestamp>.bak" in msg
        assert f"{settings_manager.settings_file}.bak" not in msg

    def test_refusal_names_the_newest_pre_upgrade_copy_on_disk(self, settings_manager):
        import os

        from media_preview_generator.upgrade import SchemaDowngradeError, _migrate_schema

        live = str(settings_manager.settings_file)
        for age, name in enumerate(["pre-v24.20261015-120000.bak", "pre-v24.bak", "pre-v23.bak"]):
            Path(f"{live}.{name}").write_text("{}")
            os.utime(f"{live}.{name}", (1_700_000_000 - age * 60, 1_700_000_000 - age * 60))
        settings_manager.set("_schema_version", CURRENT_SCHEMA_VERSION + 1)

        with pytest.raises(SchemaDowngradeError) as exc_info:
            _migrate_schema(settings_manager)

        assert f"the copy taken just before the latest upgrade is {live}.pre-v24.20261015-120000.bak;" in str(
            exc_info.value
        )

    def test_builds_gpu_config_from_flat_gpu_threads(self, settings_manager):
        """Flat gpu_threads is converted to per-GPU gpu_config."""
        from media_preview_generator.upgrade import _migrate_schema

        settings_manager.set("gpu_threads", 3)
        settings_manager.set("ffmpeg_threads", 4)

        detected = [
            ("nvidia", "/dev/nvidia0", {"name": "RTX 4090"}),
            ("nvidia", "/dev/nvidia1", {"name": "RTX 3090"}),
        ]
        with patch(
            "media_preview_generator.gpu.detect.detect_all_gpus",
            return_value=detected,
        ):
            _migrate_schema(settings_manager)

        config = settings_manager.gpu_config
        assert len(config) == 2
        assert config[0]["name"] == "RTX 4090"
        assert config[1]["name"] == "RTX 3090"
        assert all(e["enabled"] for e in config)
        assert sum(e["workers"] for e in config) == 3
        assert all(e["ffmpeg_threads"] == 4 for e in config)

        assert settings_manager.get("gpu_threads") is None
        assert settings_manager.get("ffmpeg_threads") is None
        assert settings_manager.get("_schema_version") == CURRENT_SCHEMA_VERSION

    def test_removes_stale_keys_without_gpu_config(self, settings_manager):
        """Stale flat keys are removed even when no GPUs are detected."""
        from media_preview_generator.upgrade import _migrate_schema

        settings_manager.set("gpu_threads", 2)
        settings_manager.set("ffmpeg_threads", 3)

        with patch(
            "media_preview_generator.gpu.detect.detect_all_gpus",
            return_value=[],
        ):
            _migrate_schema(settings_manager)

        assert settings_manager.get("gpu_threads") is None
        assert settings_manager.get("ffmpeg_threads") is None
        assert settings_manager.gpu_config == []
        assert settings_manager.get("_schema_version") == CURRENT_SCHEMA_VERSION

    def test_preserves_existing_gpu_config(self, settings_manager):
        """Existing gpu_config is not overwritten by migration."""
        from media_preview_generator.upgrade import _migrate_schema

        existing = [
            {
                "device": "/dev/nvidia0",
                "name": "RTX 4090",
                "type": "nvidia",
                "enabled": True,
                "workers": 2,
                "ffmpeg_threads": 3,
            }
        ]
        settings_manager.set("gpu_config", existing)
        settings_manager.set("gpu_threads", 99)

        with patch("media_preview_generator.gpu.detect.detect_all_gpus", return_value=_ONE_GPU):
            _migrate_schema(settings_manager)

        assert settings_manager.gpu_config == existing
        assert settings_manager.get("gpu_threads") is None

    def test_no_flat_keys_noop(self, settings_manager):
        """Migration is a no-op when no flat keys or gpu_config exist."""
        from media_preview_generator.upgrade import _migrate_schema

        _migrate_schema(settings_manager)

        assert settings_manager.gpu_config == []
        assert settings_manager.get("_schema_version") == CURRENT_SCHEMA_VERSION

    def test_idempotent(self, settings_manager):
        """Running migration twice does not change the result."""
        from media_preview_generator.upgrade import _migrate_schema

        settings_manager.set("gpu_threads", 2)
        detected = [("nvidia", "/dev/nvidia0", {"name": "GPU"})]

        with patch(
            "media_preview_generator.gpu.detect.detect_all_gpus",
            return_value=detected,
        ):
            _migrate_schema(settings_manager)

        config_after_first = settings_manager.gpu_config.copy()
        _migrate_schema(settings_manager)

        assert settings_manager.gpu_config == config_after_first


class TestMigrateSchemaEdgeCases:
    """Edge-case tests for schema migration. A GPU is detected throughout: without one, nothing is ever built."""

    @pytest.fixture(autouse=True)
    def _one_gpu(self):
        with patch("media_preview_generator.gpu.detect.detect_all_gpus", return_value=_ONE_GPU):
            yield

    @pytest.mark.parametrize(
        ("gpu_threads", "ffmpeg_threads"),
        [("abc", 2), (2, "not_a_number")],
        ids=["gpu_threads", "ffmpeg_threads"],
    )
    def test_an_invalid_thread_count_builds_no_gpu_config_and_warns(
        self, settings_manager, warnings_logged, gpu_threads, ffmpeg_threads
    ):
        from media_preview_generator.upgrade import _migrate_schema

        settings_manager.set("gpu_threads", gpu_threads)
        settings_manager.set("ffmpeg_threads", ffmpeg_threads)
        _migrate_schema(settings_manager)

        assert settings_manager.gpu_config == []
        assert settings_manager.get("gpu_threads") is None
        assert settings_manager.get("ffmpeg_threads") is None
        assert settings_manager.get("_schema_version") == CURRENT_SCHEMA_VERSION
        (warning,) = warnings_logged
        assert f"(gpu_threads={gpu_threads!r}, ffmpeg_threads={ffmpeg_threads!r}) aren't valid numbers" in warning

    def test_gpu_config_empty_list_not_overwritten(self, settings_manager):
        """gpu_config=[] is not overwritten (it means user cleared config)."""
        from media_preview_generator.upgrade import _migrate_schema

        settings_manager.set("gpu_config", [])
        settings_manager.set("gpu_threads", 4)
        _migrate_schema(settings_manager)
        assert settings_manager.gpu_config == []
        assert settings_manager.get("gpu_threads") is None

    def test_gpu_threads_zero_skips_config_build(self, settings_manager):
        """gpu_threads=0 removes stale keys but doesn't build gpu_config."""
        from media_preview_generator.upgrade import _migrate_schema

        settings_manager.set("gpu_threads", 0)
        _migrate_schema(settings_manager)
        assert settings_manager.gpu_config == []
        assert settings_manager.get("gpu_threads") is None


class TestBuildGpuConfigFromEnvEdgeCases:
    """Edge-case tests for _build_gpu_config_from_env."""

    def test_invalid_gpu_threads_env_uses_default(self, monkeypatch):
        from media_preview_generator.upgrade import _build_gpu_config_from_env

        monkeypatch.setenv("GPU_THREADS", "not_a_number")
        detected = [("nvidia", "cuda", {"name": "GPU"})]
        with patch(
            "media_preview_generator.gpu.detect.detect_all_gpus",
            return_value=detected,
        ):
            result = _build_gpu_config_from_env()
        assert result is not None
        assert result[0]["workers"] == 1

    def test_invalid_ffmpeg_threads_env_uses_default(self, monkeypatch):
        from media_preview_generator.upgrade import _build_gpu_config_from_env

        monkeypatch.setenv("GPU_THREADS", "1")
        monkeypatch.setenv("FFMPEG_THREADS", "xyz")
        detected = [("nvidia", "cuda", {"name": "GPU"})]
        with patch(
            "media_preview_generator.gpu.detect.detect_all_gpus",
            return_value=detected,
        ):
            result = _build_gpu_config_from_env()
        assert result is not None
        assert result[0]["ffmpeg_threads"] == 2

    def test_gpu_selection_out_of_range_indices(self, monkeypatch):
        """GPU_SELECTION with out-of-range index doesn't crash."""
        from media_preview_generator.upgrade import _build_gpu_config_from_env

        monkeypatch.setenv("GPU_THREADS", "1")
        monkeypatch.setenv("GPU_SELECTION", "0,999")
        detected = [("nvidia", "cuda", {"name": "GPU"})]
        with patch(
            "media_preview_generator.gpu.detect.detect_all_gpus",
            return_value=detected,
        ):
            result = _build_gpu_config_from_env()
        assert result is not None
        assert result[0]["enabled"] is True

    def test_gpu_detection_exception_returns_empty(self, monkeypatch):
        """When detect_all_gpus raises, returns empty list."""
        from media_preview_generator.upgrade import _build_gpu_config_from_env

        monkeypatch.setenv("GPU_THREADS", "1")
        with patch(
            "media_preview_generator.gpu.detect.detect_all_gpus",
            side_effect=RuntimeError("detection failed"),
        ):
            result = _build_gpu_config_from_env()
        assert result == []

    def test_gpu_threads_zero_disables_all(self, monkeypatch):
        """GPU_THREADS=0 sets all GPUs to enabled=False with workers=0."""
        from media_preview_generator.upgrade import _build_gpu_config_from_env

        monkeypatch.setenv("GPU_THREADS", "0")
        detected = [("nvidia", "cuda", {"name": "GPU"})]
        with patch(
            "media_preview_generator.gpu.detect.detect_all_gpus",
            return_value=detected,
        ):
            result = _build_gpu_config_from_env()
        assert result[0]["enabled"] is False
        assert result[0]["workers"] == 0

    def test_gpu_selection_non_numeric_falls_back_to_all(self, monkeypatch):
        """Non-numeric GPU_SELECTION enables all GPUs."""
        from media_preview_generator.upgrade import _build_gpu_config_from_env

        monkeypatch.setenv("GPU_THREADS", "1")
        monkeypatch.setenv("GPU_SELECTION", "first,second")
        detected = [
            ("nvidia", "cuda:0", {"name": "GPU A"}),
            ("nvidia", "cuda:1", {"name": "GPU B"}),
        ]
        with patch(
            "media_preview_generator.gpu.detect.detect_all_gpus",
            return_value=detected,
        ):
            result = _build_gpu_config_from_env()
        assert all(e["enabled"] for e in result)

    def test_gpu_selection_no_matching_indices_falls_back(self, monkeypatch):
        """GPU_SELECTION with only out-of-range indices enables all GPUs."""
        from media_preview_generator.upgrade import _build_gpu_config_from_env

        monkeypatch.setenv("GPU_THREADS", "2")
        monkeypatch.setenv("GPU_SELECTION", "99,100")
        detected = [("nvidia", "cuda", {"name": "GPU"})]
        with patch(
            "media_preview_generator.gpu.detect.detect_all_gpus",
            return_value=detected,
        ):
            result = _build_gpu_config_from_env()
        assert result[0]["enabled"] is True
        assert result[0]["workers"] == 2

    def test_remainder_distributed_across_gpus(self, monkeypatch):
        """5 threads across 2 GPUs: first gets 3, second gets 2."""
        from media_preview_generator.upgrade import _build_gpu_config_from_env

        monkeypatch.setenv("GPU_THREADS", "5")
        detected = [
            ("nvidia", "cuda:0", {"name": "GPU A"}),
            ("nvidia", "cuda:1", {"name": "GPU B"}),
        ]
        with patch(
            "media_preview_generator.gpu.detect.detect_all_gpus",
            return_value=detected,
        ):
            result = _build_gpu_config_from_env()
        assert result[0]["workers"] == 3
        assert result[1]["workers"] == 2
        assert sum(e["workers"] for e in result) == 5

    def test_only_ffmpeg_threads_set_triggers_migration(self, monkeypatch):
        """Setting only FFMPEG_THREADS triggers GPU config build."""
        from media_preview_generator.upgrade import _build_gpu_config_from_env

        monkeypatch.delenv("GPU_THREADS", raising=False)
        monkeypatch.delenv("GPU_SELECTION", raising=False)
        monkeypatch.setenv("FFMPEG_THREADS", "4")
        detected = [("nvidia", "cuda", {"name": "GPU"})]
        with patch(
            "media_preview_generator.gpu.detect.detect_all_gpus",
            return_value=detected,
        ):
            result = _build_gpu_config_from_env()
        assert result is not None
        assert result[0]["ffmpeg_threads"] == 4
        assert result[0]["workers"] == 1


class TestBuildPathMappingsFromEnv:
    """Tests for _build_path_mappings_from_env helper."""

    def test_returns_none_when_no_env_vars(self, monkeypatch):
        from media_preview_generator.upgrade import _build_path_mappings_from_env

        monkeypatch.delenv("PLEX_VIDEOS_PATH_MAPPING", raising=False)
        monkeypatch.delenv("PLEX_LOCAL_VIDEOS_PATH_MAPPING", raising=False)
        result = _build_path_mappings_from_env()
        assert result is None

    def test_builds_mappings(self, monkeypatch):
        from media_preview_generator.upgrade import _build_path_mappings_from_env

        monkeypatch.setenv("PLEX_VIDEOS_PATH_MAPPING", "/plex/media")
        monkeypatch.setenv("PLEX_LOCAL_VIDEOS_PATH_MAPPING", "/local/media")
        result = _build_path_mappings_from_env()
        assert result is not None
        assert len(result) == 1
        assert result[0]["plex_prefix"] == "/plex/media"
        assert result[0]["local_prefix"] == "/local/media"
        assert result[0]["webhook_prefixes"] == []

    @pytest.mark.parametrize("name", ["PLEX_VIDEOS_PATH_MAPPING", "PLEX_LOCAL_VIDEOS_PATH_MAPPING"])
    def test_one_var_alone_saves_nothing_and_says_so(self, monkeypatch, warnings_logged, name):
        from media_preview_generator.upgrade import _build_path_mappings_from_env

        monkeypatch.delenv("PLEX_VIDEOS_PATH_MAPPING", raising=False)
        monkeypatch.delenv("PLEX_LOCAL_VIDEOS_PATH_MAPPING", raising=False)
        monkeypatch.setenv(name, "/plex/media")

        assert _build_path_mappings_from_env() is None
        assert len(warnings_logged) == 1
        assert "Only one of" in warnings_logged[0]

    @pytest.mark.parametrize(
        ("plex", "local", "warned"),
        [("/a;/b;/c", "/x;/y", True), ("/a", "/x;/y", True), ("/a;/b", "/x", False), ("/a;/b", "/x;/y", False)],
        ids=["three-to-two", "one-to-two", "mergefs", "paired"],
    )
    def test_counts_that_cannot_be_paired_are_warned_about(self, monkeypatch, warnings_logged, plex, local, warned):
        from media_preview_generator.upgrade import _build_path_mappings_from_env

        monkeypatch.setenv("PLEX_VIDEOS_PATH_MAPPING", plex)
        monkeypatch.setenv("PLEX_LOCAL_VIDEOS_PATH_MAPPING", local)
        result = _build_path_mappings_from_env()

        assert [m["plex_prefix"] for m in result] == plex.split(";")[: 1 if warned else None]
        assert ["different number of paths" in m for m in warnings_logged] == ([True] if warned else [])


class TestMigrateToV2Extended:
    """Additional edge-case tests for _migrate_to_v2."""

    def test_gpu_detection_exception_still_removes_stale_keys(self, settings_manager):
        """If GPU detection fails, stale keys are still cleaned up."""
        from media_preview_generator.upgrade import _migrate_to_v2

        settings_manager.set("gpu_threads", 4)
        settings_manager.set("ffmpeg_threads", 2)
        with patch(
            "media_preview_generator.gpu.detect.detect_all_gpus",
            side_effect=RuntimeError("no driver"),
        ):
            notes = _migrate_to_v2(settings_manager)
        assert settings_manager.get("gpu_threads") is None
        assert settings_manager.get("ffmpeg_threads") is None
        assert any("removed stale keys" in n for n in notes)

    def test_worker_remainder_distribution(self, settings_manager):
        """5 threads across 3 GPUs: 2+2+1 with remainder going to first GPUs."""
        from media_preview_generator.upgrade import _migrate_to_v2

        settings_manager.set("gpu_threads", 5)
        settings_manager.set("ffmpeg_threads", 2)
        detected = [
            ("nvidia", "/dev/nvidia0", {"name": "GPU A"}),
            ("nvidia", "/dev/nvidia1", {"name": "GPU B"}),
            ("nvidia", "/dev/nvidia2", {"name": "GPU C"}),
        ]
        with patch(
            "media_preview_generator.gpu.detect.detect_all_gpus",
            return_value=detected,
        ):
            _migrate_to_v2(settings_manager)
        config = settings_manager.gpu_config
        workers = [e["workers"] for e in config]
        assert sum(workers) == 5
        assert workers == [2, 2, 1]

    def test_gpu_name_fallback(self, settings_manager):
        """GPU without a 'name' in gpu_info uses type-based fallback."""
        from media_preview_generator.upgrade import _migrate_to_v2

        settings_manager.set("gpu_threads", 1)
        detected = [("vaapi", "/dev/dri/renderD128", {})]
        with patch(
            "media_preview_generator.gpu.detect.detect_all_gpus",
            return_value=detected,
        ):
            _migrate_to_v2(settings_manager)
        config = settings_manager.gpu_config
        assert config[0]["name"] == "vaapi GPU"


# ============================================================================
# v4: Recently Added scanner → schedule-type migration
# ============================================================================


@pytest.fixture
def _fresh_schedule_manager(settings_manager):
    """The config folder the v4 migration makes its schedules in; no schedule manager is left from another test."""
    return str(settings_manager.config_dir)


class TestMigrateToV4:
    """Tests for the v4 legacy-settings → schedule-entry migration."""

    def test_no_op_when_legacy_keys_absent(self, settings_manager, _fresh_schedule_manager):
        """Fresh installs with no legacy keys should not create any schedules."""
        from media_preview_generator.upgrade import _migrate_to_v4
        from media_preview_generator.web.scheduler import get_schedule_manager

        notes = _migrate_to_v4(settings_manager)
        assert notes == []
        manager = get_schedule_manager(config_dir=_fresh_schedule_manager)
        assert manager.get_all_schedules() == []

    def test_converts_enabled_scanner_to_schedule(self, settings_manager, _fresh_schedule_manager):
        """Legacy recently_added_enabled=True creates an equivalent schedule."""
        from media_preview_generator.upgrade import _migrate_to_v4
        from media_preview_generator.web.scheduler import get_schedule_manager

        settings_manager.apply_changes(
            updates={
                "recently_added_enabled": True,
                "recently_added_interval_minutes": 5,
                "recently_added_lookback_hours": 12,
                "recently_added_libraries": [],
            }
        )

        notes = _migrate_to_v4(settings_manager)

        manager = get_schedule_manager(config_dir=_fresh_schedule_manager)
        schedules = manager.get_all_schedules()
        assert len(schedules) == 1
        sched = schedules[0]
        assert sched["name"] == "Recently Added Scanner"
        assert sched["trigger_type"] == "interval"
        assert sched["trigger_value"] == "5"
        assert sched["library_id"] is None
        assert sched["config"]["job_type"] == "recently_added"
        assert sched["config"]["lookback_hours"] == 12
        # Legacy keys removed
        for key in [
            "recently_added_enabled",
            "recently_added_interval_minutes",
            "recently_added_lookback_hours",
            "recently_added_libraries",
        ]:
            assert settings_manager.get(key) is None
        assert any("v4: created" in n for n in notes)

    @pytest.mark.parametrize(("error", "warnings"), [("JobLookupError", 0), ("RuntimeError", 1)])
    def test_only_a_missing_old_system_job_is_ignored(
        self, settings_manager, _fresh_schedule_manager, loguru_caplog, error, warnings
    ):
        from apscheduler.jobstores.base import JobLookupError

        from media_preview_generator.upgrade import _migrate_to_v4
        from media_preview_generator.web.scheduler import get_schedule_manager

        raised = JobLookupError("system_recently_added_scan") if error == "JobLookupError" else RuntimeError("locked")
        settings_manager.apply_changes(updates={"recently_added_enabled": True})
        manager = get_schedule_manager(config_dir=_fresh_schedule_manager)

        real_remove = manager.scheduler.remove_job

        def remove_job(job_id, *args, **kwargs):
            if job_id == "system_recently_added_scan":
                raise raised
            return real_remove(job_id, *args, **kwargs)

        with patch.object(manager.scheduler, "remove_job", side_effect=remove_job):
            _migrate_to_v4(settings_manager)

        assert len([r for r in loguru_caplog.records if r.levelname == "WARNING"]) == warnings
        assert len(manager.get_all_schedules()) == 1
        assert settings_manager.get("recently_added_enabled") is None

    def test_no_schedule_when_scanner_was_disabled(self, settings_manager, _fresh_schedule_manager):
        """Legacy keys present but disabled → legacy keys still cleaned up, no schedule."""
        from media_preview_generator.upgrade import _migrate_to_v4
        from media_preview_generator.web.scheduler import get_schedule_manager

        settings_manager.apply_changes(
            updates={
                "recently_added_enabled": False,
                "recently_added_interval_minutes": 15,
                "recently_added_lookback_hours": 24,
                "recently_added_libraries": [],
            }
        )

        _migrate_to_v4(settings_manager)

        manager = get_schedule_manager(config_dir=_fresh_schedule_manager)
        assert manager.get_all_schedules() == []
        assert settings_manager.get("recently_added_enabled") is None
        assert settings_manager.get("recently_added_interval_minutes") is None

    def test_creates_one_schedule_per_library_override(self, settings_manager, _fresh_schedule_manager):
        """A non-empty recently_added_libraries list creates one schedule per entry."""
        from media_preview_generator.upgrade import _migrate_to_v4
        from media_preview_generator.web.scheduler import get_schedule_manager

        settings_manager.apply_changes(
            updates={
                "recently_added_enabled": True,
                "recently_added_interval_minutes": 30,
                "recently_added_lookback_hours": 6,
                "recently_added_libraries": ["1", "2"],
            }
        )

        _migrate_to_v4(settings_manager)

        manager = get_schedule_manager(config_dir=_fresh_schedule_manager)
        schedules = manager.get_all_schedules()
        assert len(schedules) == 2
        for sched in schedules:
            assert sched["config"]["job_type"] == "recently_added"
            assert sched["config"]["lookback_hours"] == 6
            assert sched["trigger_value"] == "30"
        library_ids = {s["library_id"] for s in schedules}
        assert library_ids == {"1", "2"}

    @pytest.mark.parametrize("libraries", [[], ["1", "TV Shows"]], ids=["all-libraries", "per-library"])
    def test_restoring_a_settings_file_from_before_v4_adds_no_second_scanner(
        self, settings_manager, _fresh_schedule_manager, libraries
    ):
        """A 2.x backup restored over an install that already made its scanner schedules (the upgrade from 2.x)
        runs v4 again: the schedules it would make are already there, renamed or retimed or not."""
        from media_preview_generator.upgrade import _migrate_to_v4
        from media_preview_generator.web.scheduler import get_schedule_manager

        legacy = {
            "recently_added_enabled": True,
            "recently_added_interval_minutes": 15,
            "recently_added_lookback_hours": 24,
            "recently_added_libraries": libraries,
        }
        settings_manager.apply_changes(updates=legacy)
        _migrate_to_v4(settings_manager)
        manager = get_schedule_manager(config_dir=_fresh_schedule_manager)
        first = manager.get_all_schedules()
        manager.update_schedule(first[0]["id"], name="My scanner", interval_minutes=60)

        settings_manager.apply_changes(updates=legacy)
        notes = _migrate_to_v4(settings_manager)

        assert sorted(s["id"] for s in manager.get_all_schedules()) == sorted(s["id"] for s in first)
        assert settings_manager.get("recently_added_enabled") is None
        assert not any("created" in n for n in notes)

    def test_restoring_over_a_scanner_moved_to_one_library_adds_no_all_libraries_one(
        self, settings_manager, _fresh_schedule_manager
    ):
        """The all-libraries scanner v4 made, since pointed at one library, is still the scanner it would make."""
        from media_preview_generator.upgrade import _migrate_to_v4
        from media_preview_generator.web.scheduler import get_schedule_manager

        legacy = {"recently_added_enabled": True, "recently_added_libraries": []}
        settings_manager.apply_changes(updates=legacy)
        _migrate_to_v4(settings_manager)
        manager = get_schedule_manager(config_dir=_fresh_schedule_manager)
        first = manager.get_all_schedules()
        manager.update_schedule(first[0]["id"], library_id="3", library_name="Movies")

        settings_manager.apply_changes(updates=legacy)
        notes = _migrate_to_v4(settings_manager)

        assert [s["id"] for s in manager.get_all_schedules()] == [first[0]["id"]]
        assert not any("created" in n for n in notes)

    def test_a_scanner_for_another_library_is_still_made(self, settings_manager, _fresh_schedule_manager):
        from media_preview_generator.upgrade import _migrate_to_v4
        from media_preview_generator.web.scheduler import get_schedule_manager

        manager = get_schedule_manager(config_dir=_fresh_schedule_manager)
        manager.create_schedule(
            name="Movies scanner",
            interval_minutes=15,
            library_id="1",
            library_name="",
            config={"job_type": "recently_added", "lookback_hours": 24},
            enabled=True,
        )
        settings_manager.apply_changes(updates={"recently_added_enabled": True, "recently_added_libraries": ["2"]})

        _migrate_to_v4(settings_manager)

        assert sorted(s["library_id"] for s in manager.get_all_schedules()) == ["1", "2"]

    @pytest.mark.parametrize("existing", ["all-libraries", "retargeted"])
    def test_restoring_a_library_list_counts_a_scanner_that_still_covers_it(
        self, settings_manager, _fresh_schedule_manager, existing
    ):
        """A restored 2.x file with a library list runs v4 again. A Recently Added schedule for every library covers
        each library on the list, and so do the ones v4 made for them after they were pointed at other libraries."""
        from media_preview_generator.upgrade import _migrate_to_v4
        from media_preview_generator.web.scheduler import get_schedule_manager

        legacy = {
            "recently_added_enabled": True,
            "recently_added_interval_minutes": 15,
            "recently_added_lookback_hours": 24,
            "recently_added_libraries": ["1", "TV Shows"],
        }
        manager = get_schedule_manager(config_dir=_fresh_schedule_manager)
        if existing == "all-libraries":
            manager.create_schedule(
                name="Every library",
                interval_minutes=30,
                library_id=None,
                library_name="",
                config={"job_type": "recently_added", "lookback_hours": 24},
                enabled=True,
            )
        else:
            settings_manager.apply_changes(updates=legacy)
            _migrate_to_v4(settings_manager)
            for schedule in manager.get_all_schedules():
                manager.update_schedule(schedule["id"], library_id="7", library_name="Kids")
        first = manager.get_all_schedules()

        settings_manager.apply_changes(updates=legacy)
        notes = _migrate_to_v4(settings_manager)

        assert sorted(s["id"] for s in manager.get_all_schedules()) == sorted(s["id"] for s in first)
        assert settings_manager.get("recently_added_enabled") is None
        assert not any("created" in n for n in notes), notes


class TestMigrateToV6:
    """Tests for the v6 migration that strips stale generic 'cuda' gpu_config entries."""

    def test_no_op_when_gpu_config_missing(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_to_v6

        assert _migrate_to_v6(settings_manager) == []

    def test_no_op_when_no_stale_cuda_entry(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_to_v6

        settings_manager.set(
            "gpu_config",
            [
                {"device": "cuda:0", "name": "NVIDIA", "type": "NVIDIA", "enabled": True, "workers": 1},
                {"device": "/dev/dri/renderD128", "name": "AMD", "type": "AMD", "enabled": True, "workers": 1},
            ],
        )

        notes = _migrate_to_v6(settings_manager)
        assert notes == []
        assert len(settings_manager.get("gpu_config")) == 2

    def test_strips_legacy_cuda_entry(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_to_v6

        settings_manager.set(
            "gpu_config",
            [
                {"device": "cuda", "name": "NVIDIA GeForce RTX 3090", "type": "NVIDIA", "enabled": True, "workers": 2},
                {"device": "/dev/dri/renderD128", "name": "AMD", "type": "AMD", "enabled": True, "workers": 1},
            ],
        )

        notes = _migrate_to_v6(settings_manager)

        assert len(notes) == 1
        assert "removed 1" in notes[0]
        remaining = settings_manager.get("gpu_config")
        assert len(remaining) == 1
        assert remaining[0]["device"] == "/dev/dri/renderD128"

    def test_leaves_indexed_cuda_entries_untouched(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_to_v6

        settings_manager.set(
            "gpu_config",
            [
                {"device": "cuda:0", "type": "NVIDIA", "enabled": True, "workers": 1},
                {"device": "cuda:1", "type": "NVIDIA", "enabled": True, "workers": 1},
            ],
        )

        notes = _migrate_to_v6(settings_manager)
        assert notes == []
        devices = [e["device"] for e in settings_manager.get("gpu_config")]
        assert devices == ["cuda:0", "cuda:1"]


# ============================================================================
# v7: Synthesise media_servers[] from legacy plex_* keys
# ============================================================================


class TestMigrateToV7:
    """Tests for the v7 multi-media-server schema migration."""

    # What 3.7.5's own POST /api/settings left (generated by running 3.7.5's code; token replaced).
    FROM_3_7_5 = {
        "_env_migrated": True,
        "plex_webhook_enabled": True,
        "plex_webhook_public_url": "https://previews.example.com",
        "_schema_version": 6,
        "plex_config_folder": "/plex/Library/Application Support/Plex Media Server",
        "plex_local_videos_path_mapping": "/media",
        "plex_name": "Home Plex",
        "plex_token": "p" * 20,
        "plex_url": "http://plex:32400",
        "plex_videos_path_mapping": "/media",
        "cpu_threads": 3,
        "thumbnail_interval": 5,
        "thumbnail_quality": 3,
        "webhook_delay": 30,
        "webhook_enabled": True,
        "webhook_secret": "hook-secret-123456",
        "setup_complete": True,
    }

    def _upgrade_from_3_7_5(self, tmp_path):
        from media_preview_generator.upgrade import run_migrations
        from media_preview_generator.web.settings_manager import SettingsManager

        (tmp_path / "settings.json").write_text(json.dumps(self.FROM_3_7_5))
        sm = SettingsManager(config_dir=str(tmp_path))
        run_migrations(sm)
        return sm

    def test_the_plex_direct_webhook_of_a_3_7_install_moves_onto_its_plex_server(self, tmp_path):
        sm = self._upgrade_from_3_7_5(tmp_path)

        (plex,) = [s for s in sm.get("media_servers") if s["type"] == "plex"]
        assert plex["output"]["webhook_public_url"] == "https://previews.example.com"
        assert sm.get("plex_webhook_enabled") is None and sm.get("plex_webhook_public_url") is None

    @pytest.mark.parametrize(("saved", "timeout"), [({}, 60), ({"plex_timeout": 90}, 90)], ids=["none", "saved"])
    def test_the_plex_server_keeps_a_saved_timeout_and_otherwise_gets_the_default(
        self, settings_manager, saved, timeout
    ):
        from media_preview_generator.upgrade import _migrate_to_v7

        settings_manager.apply_changes(updates={"plex_url": "http://p:32400", "plex_token": "t", **saved})

        _migrate_to_v7(settings_manager)

        assert [s["timeout"] for s in settings_manager.get("media_servers")] == [timeout]

    def test_a_plex_server_id_given_to_the_migrations_is_the_one_v7_gives_the_plex_server(self, tmp_path):
        """A restore passes the live Plex server's id, so a restored 3.x file's server keeps the id it has."""
        from media_preview_generator.upgrade import run_migrations
        from media_preview_generator.web.settings_manager import SettingsManager

        (tmp_path / "settings.json").write_text(json.dumps(self.FROM_3_7_5))
        sm = SettingsManager(config_dir=str(tmp_path))

        run_migrations(sm, plex_server_id="live-plex-id")

        assert [s["id"] for s in sm.get("media_servers")] == ["live-plex-id"]

    def test_the_pre_upgrade_copy_of_a_3_7_install_is_the_file_3_7_wrote(self, tmp_path):
        self._upgrade_from_3_7_5(tmp_path)

        assert json.loads((tmp_path / "settings.json.pre-v6.bak").read_text()) == self.FROM_3_7_5

    def test_a_fresh_install_drops_the_plex_direct_webhook_keys(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_to_v7

        settings_manager.apply_changes(updates={"plex_webhook_public_url": "https://x.example"})

        _migrate_to_v7(settings_manager)

        assert settings_manager.get("plex_webhook_public_url") is None

    def test_fresh_install_writes_empty_array(self, settings_manager):
        """No plex_url/token → media_servers initialised to []."""
        from media_preview_generator.upgrade import _migrate_to_v7

        notes = _migrate_to_v7(settings_manager)

        assert settings_manager.get("media_servers") == []
        assert any("empty media_servers" in n for n in notes)

    def test_synthesises_single_plex_entry_from_legacy_settings(self, settings_manager):
        """Existing single-Plex deployment → one media_servers entry."""
        from media_preview_generator.upgrade import _migrate_to_v7

        settings_manager.apply_changes(
            updates={
                "plex_url": "http://plex:32400",
                "plex_token": "secret-token",
                "plex_verify_ssl": False,
                "plex_timeout": 90,
                "plex_libraries": ["Movies", "TV Shows"],
                "plex_config_folder": "/config/plex",
                "plex_bif_frame_interval": 5,
                "path_mappings": [{"plex_prefix": "/media", "local_prefix": "/data"}],
            }
        )

        notes = _migrate_to_v7(settings_manager)

        servers = settings_manager.get("media_servers")
        assert isinstance(servers, list) and len(servers) == 1
        entry = servers[0]
        # v12 retired the hard-coded ``plex-default`` slug: the synthesised
        # entry now gets a UUID matching the shape of every other server
        # added through the multi-server flow.
        assert isinstance(entry["id"], str)
        assert len(entry["id"]) == 32, f"v7-synthesised id should be a uuid4 hex; got {entry['id']!r}"
        # Sanity: it's a valid hex uuid (raises ValueError otherwise).
        import uuid as _uuid

        _uuid.UUID(hex=entry["id"])
        assert entry["type"] == "plex"
        assert entry["enabled"] is True
        assert entry["url"] == "http://plex:32400"
        assert entry["verify_ssl"] is False
        assert entry["timeout"] == 90
        assert entry["auth"] == {"method": "token", "token": "secret-token"}
        assert entry["output"]["adapter"] == "plex_bundle"
        assert entry["output"]["plex_config_folder"] == "/config/plex"
        assert entry["path_mappings"] == [{"plex_prefix": "/media", "local_prefix": "/data"}]
        # Two enabled libraries derived from plex_libraries
        names = [lib["name"] for lib in entry["libraries"]]
        assert names == ["Movies", "TV Shows"]
        assert all(lib["enabled"] is True for lib in entry["libraries"])
        assert any("synthesised" in n for n in notes)

    def test_prefers_plex_library_ids_over_titles(self, settings_manager):
        """When both id and title lists are set, ids win (matches existing filter logic)."""
        from media_preview_generator.upgrade import _migrate_to_v7

        settings_manager.apply_changes(
            updates={
                "plex_url": "http://plex:32400",
                "plex_token": "t",
                "plex_libraries": ["Movies"],
                "plex_library_ids": ["1", "2"],
            }
        )

        _migrate_to_v7(settings_manager)
        servers = settings_manager.get("media_servers")
        ids = [lib["id"] for lib in servers[0]["libraries"]]
        assert ids == ["1", "2"]

    def test_no_op_when_media_servers_already_present(self, settings_manager):
        """Re-running the migration must not overwrite an existing array."""
        from media_preview_generator.upgrade import _migrate_to_v7

        original = [{"id": "custom-id", "type": "plex", "name": "Custom"}]
        settings_manager.set("media_servers", original)

        notes = _migrate_to_v7(settings_manager)

        assert notes == []
        assert settings_manager.get("media_servers") == original

    def test_legacy_plex_keys_remain_after_migration(self, settings_manager):
        """v7 is additive — legacy plex_* keys must keep working for now."""
        from media_preview_generator.upgrade import _migrate_to_v7

        settings_manager.apply_changes(
            updates={
                "plex_url": "http://plex:32400",
                "plex_token": "t",
            }
        )

        _migrate_to_v7(settings_manager)

        assert settings_manager.get("plex_url") == "http://plex:32400"
        assert settings_manager.get("plex_token") == "t"


class TestMigrateToV8:
    """Tests for the v8 schema migration: move global path_mappings/exclude_paths into media_servers[0]."""

    def test_no_globals_no_op(self, settings_manager):
        """Nothing to migrate → empty notes list, schema versions unchanged otherwise."""
        from media_preview_generator.upgrade import _migrate_to_v8

        settings_manager.apply_changes(updates={"media_servers": [{"id": "plex-default", "type": "plex"}]})
        notes = _migrate_to_v8(settings_manager)
        assert notes == []

    def test_empty_media_servers_keeps_globals_at_top_level(self, settings_manager):
        """Plex-less install (media_servers: []) — keep globals; warn so user knows to assign once a server is added."""
        from media_preview_generator.upgrade import _migrate_to_v8

        settings_manager.apply_changes(
            updates={
                "media_servers": [],
                "path_mappings": [{"plex_prefix": "/media", "local_prefix": "/data"}],
                "exclude_paths": [{"value": "/x", "type": "path"}],
            }
        )
        notes = _migrate_to_v8(settings_manager)
        assert any("no media_servers configured yet" in n for n in notes)
        assert settings_manager.get("path_mappings") == [{"plex_prefix": "/media", "local_prefix": "/data"}]
        assert settings_manager.get("exclude_paths") == [{"value": "/x", "type": "path"}]

    def test_multiple_servers_keeps_globals_with_warning(self, settings_manager):
        """When >1 server is configured, ambiguity → keep at top level + warn user to assign explicitly."""
        from media_preview_generator.upgrade import _migrate_to_v8

        settings_manager.apply_changes(
            updates={
                "media_servers": [
                    {"id": "plex", "type": "plex", "name": "Plex"},
                    {"id": "emby", "type": "emby", "name": "Emby"},
                ],
                "path_mappings": [{"plex_prefix": "/m", "local_prefix": "/l"}],
                "exclude_paths": [{"value": "/x", "type": "path"}],
            }
        )
        notes = _migrate_to_v8(settings_manager)
        assert any("2 servers configured" in n for n in notes)
        assert settings_manager.get("path_mappings") == [{"plex_prefix": "/m", "local_prefix": "/l"}]
        assert settings_manager.get("exclude_paths") == [{"value": "/x", "type": "path"}]
        # Per-server lists left untouched.
        servers = settings_manager.get("media_servers")
        assert servers[0].get("path_mappings", []) == []
        assert servers[1].get("path_mappings", []) == []

    def test_single_plex_server_inherits_globals(self, settings_manager):
        """The common case: single-Plex install — both lists move into media_servers[0]."""
        from media_preview_generator.upgrade import _migrate_to_v8

        settings_manager.apply_changes(
            updates={
                "media_servers": [
                    {"id": "plex-default", "type": "plex", "name": "Plex", "path_mappings": [], "exclude_paths": []}
                ],
                "path_mappings": [{"plex_prefix": "/media", "local_prefix": "/data"}],
                "exclude_paths": [{"value": "/data/Trailers/", "type": "path"}],
            }
        )
        notes = _migrate_to_v8(settings_manager)

        servers = settings_manager.get("media_servers")
        assert servers[0]["path_mappings"] == [{"plex_prefix": "/media", "local_prefix": "/data"}]
        assert servers[0]["exclude_paths"] == [{"value": "/data/Trailers/", "type": "path"}]
        # Top-level keys deleted (no dual state).
        assert "path_mappings" not in settings_manager.get_all()
        assert "exclude_paths" not in settings_manager.get_all()
        assert any("moved global" in n for n in notes)

        # A second run finds nothing left to move, so nothing is appended twice.
        assert _migrate_to_v8(settings_manager) == []
        assert settings_manager.get("media_servers") == servers

    def test_single_non_plex_server_also_inherits(self, settings_manager):
        """If Plex was deleted and only Emby remains, the rules go to that single server."""
        from media_preview_generator.upgrade import _migrate_to_v8

        settings_manager.apply_changes(
            updates={
                "media_servers": [
                    {"id": "emby", "type": "emby", "name": "Emby", "path_mappings": [], "exclude_paths": []}
                ],
                "path_mappings": [{"plex_prefix": "/m", "local_prefix": "/l"}],
                "exclude_paths": [{"value": "/x", "type": "path"}],
            }
        )
        _migrate_to_v8(settings_manager)
        servers = settings_manager.get("media_servers")
        assert servers[0]["path_mappings"] == [{"plex_prefix": "/m", "local_prefix": "/l"}]
        assert servers[0]["exclude_paths"] == [{"value": "/x", "type": "path"}]

    def test_existing_per_server_rules_are_preserved_and_appended(self, settings_manager):
        """If media_servers[0] already has per-server rules, the global ones append to them (no overwrite)."""
        from media_preview_generator.upgrade import _migrate_to_v8

        settings_manager.apply_changes(
            updates={
                "media_servers": [
                    {
                        "id": "plex",
                        "type": "plex",
                        "name": "Plex",
                        "path_mappings": [{"plex_prefix": "/old", "local_prefix": "/local-old"}],
                        "exclude_paths": [{"value": "/old-excl", "type": "path"}],
                    }
                ],
                "path_mappings": [{"plex_prefix": "/new", "local_prefix": "/local-new"}],
                "exclude_paths": [{"value": "/new-excl", "type": "path"}],
            }
        )
        _migrate_to_v8(settings_manager)
        servers = settings_manager.get("media_servers")
        # v8 appends the global rules after the server's own (existing + list(global_path_mappings)), so both
        # the content and the order are pinned: a count of two would also pass with the existing rules replaced.
        assert servers[0]["path_mappings"] == [
            {"plex_prefix": "/old", "local_prefix": "/local-old"},
            {"plex_prefix": "/new", "local_prefix": "/local-new"},
        ], f"existing-first ordering broken: {servers[0]['path_mappings']!r}"
        assert servers[0]["exclude_paths"] == [
            {"value": "/old-excl", "type": "path"},
            {"value": "/new-excl", "type": "path"},
        ], f"existing-first ordering broken: {servers[0]['exclude_paths']!r}"

    def test_pre_v6_legacy_keys_cleaned_up(self, settings_manager):
        """plex_videos_path_mapping / plex_local_videos_path_mapping vestigial keys are dropped."""
        from media_preview_generator.upgrade import _migrate_to_v8

        settings_manager.apply_changes(
            updates={
                "media_servers": [{"id": "plex", "type": "plex", "name": "Plex"}],
                "plex_videos_path_mapping": "/p",
                "plex_local_videos_path_mapping": "/l",
            }
        )
        notes = _migrate_to_v8(settings_manager)
        assert "plex_videos_path_mapping" not in settings_manager.get_all()
        assert "plex_local_videos_path_mapping" not in settings_manager.get_all()
        assert any("pre-v6" in n for n in notes)


class TestMigrateToV9:
    """v9 dedupes per-server path_mappings + exclude_paths, cleaning up
    rows that the v7+v8 chain double-copied during the legacy → per-server
    migration.
    """

    def test_no_op_when_no_servers(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_to_v9

        notes = _migrate_to_v9(settings_manager)
        assert notes == []

    def test_dedupes_path_mappings_left_by_v7_v8_chain(self, settings_manager):
        """Real-world scenario: v7 copied 3 global rows into media_servers[0],
        v8 then concatenated the same 3 rows again. v9 collapses the 6 back
        down to 3, preserving order.
        """
        from media_preview_generator.upgrade import _migrate_to_v9

        rows = [
            {"plex_prefix": "/disk", "local_prefix": "/disk", "webhook_prefixes": []},
            {"plex_prefix": "/disk2", "local_prefix": "/disk2", "webhook_prefixes": []},
            {"plex_prefix": "/disk3", "local_prefix": "/disk3", "webhook_prefixes": []},
        ]
        settings_manager.apply_changes(
            updates={
                "media_servers": [{"id": "plex-default", "type": "plex", "name": "Plex", "path_mappings": rows + rows}]
            }
        )

        notes = _migrate_to_v9(settings_manager)

        servers = settings_manager.get("media_servers")
        assert len(servers[0]["path_mappings"]) == 3
        assert servers[0]["path_mappings"] == rows
        assert any("3 duplicate path_mapping" in n for n in notes)

    def test_dedupe_treats_different_webhook_aliases_as_distinct(self, settings_manager):
        """Two rows with the same plex/local prefixes but different
        webhook_prefixes are NOT duplicates — each one expands a different
        alias.
        """
        from media_preview_generator.upgrade import _migrate_to_v9

        rows = [
            {"plex_prefix": "/m", "local_prefix": "/l", "webhook_prefixes": ["/data"]},
            {"plex_prefix": "/m", "local_prefix": "/l", "webhook_prefixes": ["/mnt"]},
        ]
        settings_manager.apply_changes(
            updates={"media_servers": [{"id": "plex", "type": "plex", "path_mappings": rows}]}
        )

        _migrate_to_v9(settings_manager)
        servers = settings_manager.get("media_servers")
        assert len(servers[0]["path_mappings"]) == 2

    @pytest.mark.parametrize(
        "rows",
        [
            pytest.param(
                [
                    {"remote_prefix": "/disk", "local_prefix": "/data", "webhook_prefixes": []},
                    {"remote_prefix": "/disk2", "local_prefix": "/data", "webhook_prefixes": []},
                ],
                id="remote_prefix_only",
            ),
            pytest.param(
                [
                    {"plex_prefix": "/disk", "local_prefix": "/data", "webhook_prefixes": []},
                    {"plex_prefix": "/disk2", "local_prefix": "/data", "webhook_prefixes": []},
                ],
                id="plex_prefix_only",
            ),
            pytest.param(
                [
                    {"remote_prefix": "/disk", "plex_prefix": "/old", "local_prefix": "/data"},
                    {"remote_prefix": "/disk2", "plex_prefix": "/old", "local_prefix": "/data"},
                ],
                id="both_remote_wins",
            ),
        ],
    )
    def test_dedupe_keeps_rows_with_different_server_prefixes(self, settings_manager, rows):
        """Rows that share a local prefix but map different server prefixes are not duplicates."""
        from media_preview_generator.upgrade import _migrate_to_v9

        settings_manager.apply_changes(
            updates={"media_servers": [{"id": "plex", "type": "plex", "path_mappings": rows}]}
        )

        _migrate_to_v9(settings_manager)
        assert settings_manager.get("media_servers")[0]["path_mappings"] == rows

    def test_dedupe_collapses_same_prefix_written_under_either_key(self, settings_manager):
        """``remote_prefix`` and legacy ``plex_prefix`` name the same field, so these rows are duplicates."""
        from media_preview_generator.upgrade import _migrate_to_v9

        rows = [
            {"remote_prefix": "/m", "local_prefix": "/l", "webhook_prefixes": []},
            {"plex_prefix": "/m", "local_prefix": "/l", "webhook_prefixes": []},
        ]
        settings_manager.apply_changes(
            updates={"media_servers": [{"id": "plex", "type": "plex", "path_mappings": rows}]}
        )

        _migrate_to_v9(settings_manager)
        assert settings_manager.get("media_servers")[0]["path_mappings"] == rows[:1]

    def test_dedupe_collapses_same_remote_prefix_with_different_plex_prefix(self, settings_manager):
        """``remote_prefix`` wins, so rows that differ only in a shadowed ``plex_prefix`` map identically."""
        from media_preview_generator.upgrade import _migrate_to_v9

        rows = [
            {"remote_prefix": "/m", "plex_prefix": "/old-a", "local_prefix": "/l", "webhook_prefixes": []},
            {"remote_prefix": "/m", "plex_prefix": "/old-b", "local_prefix": "/l", "webhook_prefixes": []},
        ]
        settings_manager.apply_changes(
            updates={"media_servers": [{"id": "plex", "type": "plex", "path_mappings": rows}]}
        )

        _migrate_to_v9(settings_manager)
        assert settings_manager.get("media_servers")[0]["path_mappings"] == rows[:1]

    def test_dedupes_exclude_paths(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_to_v9

        ep = [
            {"value": "/data/Trailers/", "type": "path"},
            {"value": "/data/Trailers/", "type": "path"},
            {"value": "/data/Bonus/", "type": "path"},
        ]
        settings_manager.apply_changes(updates={"media_servers": [{"id": "plex", "type": "plex", "exclude_paths": ep}]})

        _migrate_to_v9(settings_manager)
        servers = settings_manager.get("media_servers")
        assert len(servers[0]["exclude_paths"]) == 2

    def test_idempotent(self, settings_manager):
        """Re-running v9 on a clean file is a no-op."""
        from media_preview_generator.upgrade import _migrate_to_v9

        rows = [{"plex_prefix": "/m", "local_prefix": "/l", "webhook_prefixes": []}]
        settings_manager.apply_changes(
            updates={"media_servers": [{"id": "plex", "type": "plex", "path_mappings": rows}]}
        )
        _migrate_to_v9(settings_manager)
        notes = _migrate_to_v9(settings_manager)
        assert notes == []
        servers = settings_manager.get("media_servers")
        assert len(servers[0]["path_mappings"]) == 1


class TestMigrateToV10:
    """v10 migrates legacy /api/webhooks/plex URLs to /api/webhooks/incoming
    and removes per-server output.webhook_secret keys (feature retired).
    """

    def test_no_op_when_no_servers(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_to_v10

        notes = _migrate_to_v10(settings_manager)
        assert notes == []

    def test_rewrites_legacy_plex_url_to_incoming(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_to_v10

        settings_manager.apply_changes(
            updates={
                "media_servers": [
                    {
                        "id": "plex-default",
                        "type": "plex",
                        "name": "Plex",
                        "output": {"webhook_public_url": "https://my-host/api/webhooks/plex"},
                    }
                ]
            }
        )

        notes = _migrate_to_v10(settings_manager)
        servers = settings_manager.get("media_servers")
        assert servers[0]["output"]["webhook_public_url"] == "https://my-host/api/webhooks/incoming"
        assert any("/incoming" in n for n in notes)

    def test_removes_per_server_webhook_secret(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_to_v10

        settings_manager.apply_changes(
            updates={
                "media_servers": [
                    {
                        "id": "plex-a",
                        "type": "plex",
                        "output": {"webhook_secret": "leftover-from-K6"},
                    }
                ]
            }
        )

        notes = _migrate_to_v10(settings_manager)
        servers = settings_manager.get("media_servers")
        assert "webhook_secret" not in (servers[0].get("output") or {})
        assert any("webhook_secret" in n for n in notes)

    def test_url_already_incoming_is_left_alone(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_to_v10

        settings_manager.apply_changes(
            updates={
                "media_servers": [
                    {
                        "id": "plex-a",
                        "type": "plex",
                        "output": {"webhook_public_url": "https://my-host/api/webhooks/incoming"},
                    }
                ]
            }
        )

        notes = _migrate_to_v10(settings_manager)
        assert notes == []
        servers = settings_manager.get("media_servers")
        assert servers[0]["output"]["webhook_public_url"] == "https://my-host/api/webhooks/incoming"

    def test_idempotent(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_to_v10

        settings_manager.apply_changes(
            updates={
                "media_servers": [
                    {
                        "id": "plex-a",
                        "type": "plex",
                        "output": {
                            "webhook_public_url": "https://my-host/api/webhooks/plex",
                            "webhook_secret": "x",
                        },
                    }
                ]
            }
        )
        _migrate_to_v10(settings_manager)
        notes = _migrate_to_v10(settings_manager)
        assert notes == []
        servers = settings_manager.get("media_servers")
        assert servers[0]["output"]["webhook_public_url"] == "https://my-host/api/webhooks/incoming"
        assert "webhook_secret" not in (servers[0].get("output") or {})


class TestLegacyPlexToMediaServer:
    """Tests for the public helper used by the v7 migration."""

    def test_returns_none_when_no_plex_configured(self, settings_manager):
        from media_preview_generator.servers.legacy import legacy_plex_to_media_server

        assert legacy_plex_to_media_server(settings_manager) is None

    def test_handles_token_only_install(self, settings_manager):
        """A token without a URL still produces an entry — user can fix the URL later."""
        from media_preview_generator.servers.legacy import legacy_plex_to_media_server

        settings_manager.set("plex_token", "t")
        entry = legacy_plex_to_media_server(settings_manager)
        assert entry is not None
        assert entry["auth"]["token"] == "t"
        assert entry["url"] == ""

    @pytest.mark.parametrize(("stored", "name"), [("Home Plex", "Home Plex"), ("  ", "Plex"), (None, "Plex")])
    def test_the_server_takes_the_name_3_x_stored(self, settings_manager, stored, name):
        from media_preview_generator.servers.legacy import legacy_plex_to_media_server

        settings_manager.apply_changes(updates={"plex_url": "http://x:32400", "plex_name": stored})

        assert legacy_plex_to_media_server(settings_manager)["name"] == name

    def test_falls_back_to_selected_libraries_key(self, settings_manager):
        """The env-migration helper writes to ``selected_libraries``; v7 must read it too."""
        from media_preview_generator.servers.legacy import legacy_plex_to_media_server

        settings_manager.apply_changes(
            updates={
                "plex_url": "http://x:32400",
                "plex_token": "t",
                "selected_libraries": ["Anime"],
            }
        )

        entry = legacy_plex_to_media_server(settings_manager)
        assert entry is not None
        names = [lib["name"] for lib in entry["libraries"]]
        assert names == ["Anime"]


class TestMigrateToV11:
    """v11 seeds the ``frame_reuse`` block so cross-server frame reuse is on
    by default with sane TTL + disk cap."""

    def test_seeds_defaults_when_missing(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_to_v11

        notes = _migrate_to_v11(settings_manager)
        assert any("frame_reuse" in n for n in notes)
        block = settings_manager.get("frame_reuse")
        assert block == {
            "enabled": True,
            "ttl_minutes": 60,
            "max_cache_disk_mb": 2048,
        }

    def test_idempotent_when_block_already_present(self, settings_manager):
        """User-customised values must survive re-running the migration."""
        from media_preview_generator.upgrade import _migrate_to_v11

        existing = {"enabled": False, "ttl_minutes": 5, "max_cache_disk_mb": 256}
        settings_manager.apply_changes(updates={"frame_reuse": existing})

        notes = _migrate_to_v11(settings_manager)
        assert notes == []
        assert settings_manager.get("frame_reuse") == existing


class TestMigrateToV12:
    """v12 renames the legacy ``plex-default`` slug to a UUID.

    Pre-v12 two code paths (v7 migration + Setup Wizard) hard-coded the
    string ``"plex-default"`` as the id of the first Plex entry. Every
    other server type — and any second Plex added via the UI — got a
    UUID from ``POST /api/servers``. The resulting per-server webhook
    URLs diverged in shape (``/server/plex-default`` vs
    ``/server/<32-hex>``). v12 collapses them onto a single shape, and
    rewrites the runtime references (jobs.db, schedules.json,
    webhook_history.json, plex bundle cache filename) so nothing
    dangles after the rename.
    """

    def _new_id_from(self, notes):
        # Note shape: "v12: renamed legacy 'plex-default' → <new_id> (…)"
        marker = "→ "
        for n in notes:
            if marker in n:
                tail = n.split(marker, 1)[1]
                return tail.split(" ", 1)[0]
        raise AssertionError(f"could not extract new id from notes: {notes!r}")

    def test_no_op_when_no_plex_default_entry(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_to_v12

        settings_manager.apply_changes(
            updates={
                "media_servers": [
                    {"id": "abcdef0123456789", "type": "plex", "name": "Plex"},
                    {"id": "fedcba9876543210", "type": "jellyfin", "name": "Jellyfin"},
                ]
            }
        )
        notes = _migrate_to_v12(settings_manager)
        assert notes == [], "migration must be a no-op when there's no legacy slug"
        ids = [s["id"] for s in settings_manager.get("media_servers")]
        assert ids == ["abcdef0123456789", "fedcba9876543210"]

    def test_renames_settings_json_entry(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_to_v12

        settings_manager.apply_changes(
            updates={
                "media_servers": [
                    {"id": "plex-default", "type": "plex", "name": "Plex"},
                    {"id": "fedcba9876543210", "type": "jellyfin", "name": "Jellyfin"},
                ]
            }
        )
        notes = _migrate_to_v12(settings_manager)
        new_id = self._new_id_from(notes)

        servers = settings_manager.get("media_servers")
        # Jellyfin entry untouched.
        assert servers[1]["id"] == "fedcba9876543210"
        # Plex entry renamed; rest of the entry preserved.
        assert servers[0]["id"] == new_id
        assert servers[0]["type"] == "plex"
        assert servers[0]["name"] == "Plex"
        # The new id is a valid uuid4 hex (32 lowercase hex chars).
        import uuid as _uuid

        assert len(new_id) == 32
        _uuid.UUID(hex=new_id)

    def test_does_not_rewrite_output_webhook_public_url(self, settings_manager):
        """Stored URL stays pointing at the OLD path so the Plex status
        probe's stored-URL fallback still finds the live plex.tv
        registration. Re-register on the Plex card pushes the new
        UUID-shaped URL upstream.
        """
        from media_preview_generator.upgrade import _migrate_to_v12

        settings_manager.apply_changes(
            updates={
                "media_servers": [
                    {
                        "id": "plex-default",
                        "type": "plex",
                        "name": "Plex",
                        "output": {
                            "adapter": "plex_bundle",
                            "webhook_public_url": "https://previews.example.com/api/webhooks/server/plex-default",
                        },
                    }
                ]
            }
        )
        _migrate_to_v12(settings_manager)
        url = settings_manager.get("media_servers")[0]["output"]["webhook_public_url"]
        assert url == "https://previews.example.com/api/webhooks/server/plex-default", (
            "stored URL MUST keep the old slug so the legacy-URL fallback probe still finds "
            "plex.tv's existing registration; Re-register updates it"
        )

    def test_closes_jobs_db_after_rewriting_it(self, settings_manager, monkeypatch):
        import sqlite3
        from pathlib import Path

        from media_preview_generator.upgrade import _migrate_to_v12

        settings_manager.apply_changes(updates={"media_servers": [{"id": "plex-default", "type": "plex"}]})
        jobs_db = Path(settings_manager.config_dir) / "jobs.db"
        with sqlite3.connect(jobs_db) as setup:
            setup.execute("CREATE TABLE jobs (id TEXT, server_id TEXT)")
        setup.close()
        opened: list[sqlite3.Connection] = []
        connect = sqlite3.connect

        def record(*args, **kwargs):
            opened.append(connect(*args, **kwargs))
            return opened[-1]

        monkeypatch.setattr(sqlite3, "connect", record)

        _migrate_to_v12(settings_manager)

        assert len(opened) == 1
        with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
            opened[0].execute("SELECT 1")

    def test_rewrites_jobs_db_server_id(self, settings_manager, tmp_path):
        """``UPDATE jobs SET server_id = <new_id> WHERE server_id = 'plex-default'``."""
        import sqlite3

        from media_preview_generator.upgrade import _migrate_to_v12

        jobs_db = tmp_path / "jobs.db"
        conn = sqlite3.connect(str(jobs_db))
        conn.execute("CREATE TABLE jobs (id TEXT, server_id TEXT)")
        conn.executemany(
            "INSERT INTO jobs VALUES (?, ?)",
            [("j1", "plex-default"), ("j2", "plex-default"), ("j3", "other-server"), ("j4", None)],
        )
        conn.commit()
        conn.close()

        settings_manager.apply_changes(updates={"media_servers": [{"id": "plex-default", "type": "plex"}]})
        notes = _migrate_to_v12(settings_manager)
        new_id = self._new_id_from(notes)

        conn = sqlite3.connect(str(jobs_db))
        rows = sorted(conn.execute("SELECT id, server_id FROM jobs").fetchall())
        conn.close()
        # j1 and j2 rewritten; j3 and j4 left alone.
        assert rows == [
            ("j1", new_id),
            ("j2", new_id),
            ("j3", "other-server"),
            ("j4", None),
        ]
        assert any("jobs.db: rewrote 2 rows" in n for n in notes)

    def test_rewrites_webhook_history_entries(self, settings_manager, tmp_path):
        from media_preview_generator.upgrade import _migrate_to_v12

        hist = tmp_path / "webhook_history.json"
        hist.write_text(
            json.dumps(
                [
                    {"id": "h1", "server_id": "plex-default", "kind": "plex"},
                    {"id": "h2", "server_id": "other-server", "kind": "jellyfin"},
                    {"id": "h3", "server_id": "plex-default", "kind": "plex"},
                ]
            )
        )

        settings_manager.apply_changes(updates={"media_servers": [{"id": "plex-default", "type": "plex"}]})
        notes = _migrate_to_v12(settings_manager)
        new_id = self._new_id_from(notes)

        rewritten = json.loads(hist.read_text())
        assert rewritten[0]["server_id"] == new_id
        assert rewritten[1]["server_id"] == "other-server"
        assert rewritten[2]["server_id"] == new_id
        assert any("webhook_history.json: rewrote 2 entries" in n for n in notes)

    def test_rewrites_schedules_json_entries(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_to_v12

        sched = TestMigrateToV14._write_via_manager(
            settings_manager.config_dir,
            [{"id": "s1", "server_id": "plex-default"}, {"id": "s2", "server_id": "other-server"}],
        )

        settings_manager.apply_changes(updates={"media_servers": [{"id": "plex-default", "type": "plex"}]})
        notes = _migrate_to_v12(settings_manager)
        new_id = self._new_id_from(notes)

        rewritten = json.loads(sched.read_text())["schedules"]
        assert {key: rec["server_id"] for key, rec in rewritten.items()} == {"s1": new_id, "s2": "other-server"}
        assert any("schedules.json: rewrote 1 entries" in n for n in notes)

    def test_renames_plex_bundle_cache_file(self, settings_manager, tmp_path):
        from media_preview_generator.upgrade import _migrate_to_v12

        old = tmp_path / "plex_bundle_cache_plex-default.json"
        old.write_text('{"cached": true}')
        settings_manager.apply_changes(updates={"media_servers": [{"id": "plex-default", "type": "plex"}]})
        notes = _migrate_to_v12(settings_manager)
        new_id = self._new_id_from(notes)

        assert not old.exists()
        renamed = tmp_path / f"plex_bundle_cache_{new_id}.json"
        assert renamed.exists()
        assert renamed.read_text() == '{"cached": true}'
        assert any("plex_bundle_cache: renamed" in n for n in notes)

    def test_runs_at_end_of_full_migration_chain(self, settings_manager):
        """Schema bump v11→v12 fires automatically on _migrate_schema."""
        from media_preview_generator.upgrade import _migrate_schema

        settings_manager.apply_changes(
            updates={
                "_schema_version": 11,
                "media_servers": [{"id": "plex-default", "type": "plex", "name": "Plex"}],
            }
        )
        _migrate_schema(settings_manager)
        assert settings_manager.get("_schema_version") == CURRENT_SCHEMA_VERSION
        assert settings_manager.get("media_servers")[0]["id"] != "plex-default"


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


class TestMigrateToV13:
    """Tests for the v13 frame_interval alignment migration (#238).

    The migration walks every server in ``media_servers`` and rewrites
    ``output.frame_interval`` to match the global ``thumbnail_interval``.
    It must heal three drift shapes the user's own settings exhibited:

      a) Stale per-server value (e.g. Plex output.frame_interval=10 while
         global has been changed to 2)
      b) Missing per-server value entirely (the Jellyfin/Emby case — output
         exists but has no frame_interval key, so reads fall back to 10)
      c) Missing output block entirely (no output key at all)

    And it must be a no-op when:
      d) Already aligned across all servers
      e) Global thumbnail_interval not set (nothing to align to)
      f) media_servers empty or absent
    """

    def test_aligns_stale_per_server_value(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_to_v13

        settings_manager.update(
            {
                "thumbnail_interval": 2,
                "media_servers": [
                    {
                        "id": "plex-1",
                        "type": "plex",
                        "output": {"frame_interval": 10},  # stale
                    },
                ],
            }
        )

        notes = _migrate_to_v13(settings_manager)

        servers = settings_manager.get("media_servers")
        assert servers[0]["output"]["frame_interval"] == 2
        assert any("v13: aligned 1 server" in n for n in notes), (
            f"migration must report alignment in its notes; got {notes!r}"
        )

    def test_fills_missing_frame_interval_key(self, settings_manager):
        """Output dict exists but ``frame_interval`` is missing entirely."""
        from media_preview_generator.upgrade import _migrate_to_v13

        settings_manager.update(
            {
                "thumbnail_interval": 5,
                "media_servers": [
                    {
                        "id": "jf-1",
                        "type": "jellyfin",
                        "output": {"adapter": "jellyfin_trickplay"},  # no frame_interval
                    },
                ],
            }
        )

        _migrate_to_v13(settings_manager)

        servers = settings_manager.get("media_servers")
        assert servers[0]["output"]["frame_interval"] == 5

    def test_creates_output_block_when_missing(self, settings_manager):
        """Entry with no output key at all gets one with frame_interval set."""
        from media_preview_generator.upgrade import _migrate_to_v13

        settings_manager.update(
            {
                "thumbnail_interval": 7,
                "media_servers": [
                    {
                        "id": "emby-1",
                        "type": "emby",
                        # NOTE: no "output" key at all.
                    },
                ],
            }
        )

        _migrate_to_v13(settings_manager)

        servers = settings_manager.get("media_servers")
        assert servers[0]["output"]["frame_interval"] == 7

    def test_handles_full_drift_matrix(self, settings_manager):
        """One server stale (Plex), one missing key (Jellyfin), one missing output (Emby)
        — the exact mix the user's live settings.json exhibited. All three heal to global."""
        from media_preview_generator.upgrade import _migrate_to_v13

        settings_manager.update(
            {
                "thumbnail_interval": 2,
                "media_servers": [
                    {"id": "plex-1", "type": "plex", "output": {"frame_interval": 10}},
                    {"id": "jf-1", "type": "jellyfin", "output": {"adapter": "jellyfin_trickplay"}},
                    {"id": "emby-1", "type": "emby"},
                ],
            }
        )

        notes = _migrate_to_v13(settings_manager)

        servers = settings_manager.get("media_servers")
        for entry in servers:
            actual = entry.get("output", {}).get("frame_interval")
            assert actual == 2, f"server {entry['id']!r}: expected 2, got {actual!r}"
        assert any("v13: aligned 3 server" in n for n in notes), (
            f"migration must report aligning all 3 servers; got {notes!r}"
        )

    def test_noop_when_already_aligned(self, settings_manager):
        """Idempotent on re-run — no notes, no settings.update churn."""
        from media_preview_generator.upgrade import _migrate_to_v13

        settings_manager.update(
            {
                "thumbnail_interval": 10,
                "media_servers": [
                    {"id": "plex-1", "type": "plex", "output": {"frame_interval": 10}},
                ],
            }
        )

        before = settings_manager.get("media_servers")
        notes = _migrate_to_v13(settings_manager)
        after = settings_manager.get("media_servers")

        assert notes == [], f"already-aligned migration must produce no notes; got {notes!r}"
        assert before == after, "no-op migration must not mutate media_servers"

    def test_noop_when_no_global_interval(self, settings_manager):
        """If neither ``thumbnail_interval`` nor ``plex_bif_frame_interval`` is set,
        leave per-server entries alone — the read-side fallback handles the default."""
        from media_preview_generator.upgrade import _migrate_to_v13

        settings_manager.update(
            {
                "media_servers": [
                    {"id": "plex-1", "type": "plex", "output": {"frame_interval": 10}},
                ],
            }
        )
        # Sanity: neither key is set
        assert settings_manager.get("thumbnail_interval") in (None, "")
        assert settings_manager.get("plex_bif_frame_interval") in (None, "")

        notes = _migrate_to_v13(settings_manager)

        assert notes == []
        servers = settings_manager.get("media_servers")
        assert servers[0]["output"]["frame_interval"] == 10  # unchanged

    def test_falls_back_to_legacy_plex_bif_frame_interval_key(self, settings_manager):
        """Old installs may only have ``plex_bif_frame_interval`` set, not the
        modern ``thumbnail_interval``. Migration must honour the legacy key."""
        from media_preview_generator.upgrade import _migrate_to_v13

        settings_manager.update(
            {
                "plex_bif_frame_interval": 3,
                "media_servers": [
                    {"id": "plex-1", "type": "plex", "output": {"frame_interval": 10}},
                ],
            }
        )

        _migrate_to_v13(settings_manager)

        servers = settings_manager.get("media_servers")
        assert servers[0]["output"]["frame_interval"] == 3

    def test_handles_empty_media_servers(self, settings_manager):
        """Empty list — no work, no error."""
        from media_preview_generator.upgrade import _migrate_to_v13

        settings_manager.update({"thumbnail_interval": 5, "media_servers": []})
        notes = _migrate_to_v13(settings_manager)
        assert notes == []


class TestMigrateToV14:
    """Tests for the v14 Recently-Added unpin migration (#285).

    Pre-#285 the schedule modal seeded ``'2'`` on open and posted
    ``parseInt(value, 10) || 2`` on save, so EVERY schedule on disk carries
    an explicit Normal — there was no way to express "no pin". The new
    ``incoming_job_priority`` setting only applies to sweeps whose stored
    priority is ``None``, so without this migration the feature is inert on
    every existing install.

    **The fixture writes the mapping shape on purpose.**
    ``ScheduleManager._save_schedules`` persists
    ``{"schedules": {<id>: <record>}}``. The first cut of these tests built
    a *list* — a shape nothing in the app ever writes — and all ten passed
    against a migration that iterated the dict's keys and rewrote nothing on
    any real install. Build the fixture through the real writer, or the
    tests pin the fixture instead of the product.

    The migration has to be narrow enough not to destroy real choices:
      a) recently_added + priority 2  -> unpinned (the seeded default)
      b) recently_added + priority 1 or 3 -> untouched (deliberate)
      c) full_library  + priority 2  -> untouched (Normal is already its
         effective default; rewriting churns the file and drops a pin)
      d) already-null / missing file / unreadable file / junk rows -> no-op
      e) gated on _schema_version so a post-upgrade re-pin to Normal is
         never silently undone on the next boot
    """

    @staticmethod
    def _sched(name, job_type, priority):
        rec = {
            "id": name,
            "name": name,
            "enabled": True,
            "priority": priority,
            "trigger_type": "interval",
            "trigger_value": "15",
            "config": {"job_type": job_type, "lookback_hours": 1},
        }
        if job_type is _MISSING:
            rec.pop("config")
        elif job_type is None:
            rec["config"] = None
        return rec

    @classmethod
    def _write_via_manager(cls, config_dir, records) -> Path:
        """Persist through ScheduleManager so the on-disk shape is the real one."""
        from media_preview_generator.web.scheduler import ScheduleManager

        manager = ScheduleManager(config_dir=str(config_dir), run_job_callback=None)
        manager._schedules = {r["id"]: r for r in records}
        manager._save_schedules()
        return Path(config_dir) / "schedules.json"

    @staticmethod
    def _read_by_id(path) -> dict:
        raw = json.loads(path.read_text())["schedules"]
        rows = raw.values() if isinstance(raw, dict) else raw
        return {r["id"]: r for r in rows if isinstance(r, dict)}

    def _run(self, settings_manager, records):
        from media_preview_generator.upgrade import _migrate_to_v14

        path = self._write_via_manager(settings_manager.config_dir, records)
        notes = _migrate_to_v14(settings_manager)
        return notes, self._read_by_id(path)

    def test_on_disk_shape_is_a_mapping_not_a_list(self, settings_manager):
        """Guard the assumption the rest of this class rests on.

        If ScheduleManager ever switches to a list, the migration's
        dict-handling branch stops being the one under test and these
        tests would quietly cover the wrong path.
        """
        path = self._write_via_manager(settings_manager.config_dir, [self._sched("sweep", "recently_added", 2)])
        assert isinstance(json.loads(path.read_text())["schedules"], dict)

    def test_unpins_seeded_normal_recently_added_schedule(self, settings_manager):
        notes, out = self._run(settings_manager, [self._sched("sweep", "recently_added", 2)])

        assert out["sweep"]["priority"] is None, (
            "A pre-#285 Recently Added sweep records Normal because the modal had no "
            "'no pin' option — not because the user chose Normal. Leaving it pinned means "
            "incoming_job_priority never applies and the feature is inert on every upgrade."
        )
        assert any("v14: unpinned 1 Recently Added schedule" in n for n in notes), notes

    def test_tolerates_the_legacy_list_shape(self, settings_manager):
        """Hand-edited and very old files may hold a list; still migrate them."""
        from media_preview_generator.upgrade import _migrate_to_v14

        path = Path(settings_manager.config_dir) / "schedules.json"
        path.write_text(json.dumps({"schedules": [self._sched("sweep", "recently_added", 2)]}))

        notes = _migrate_to_v14(settings_manager)

        assert self._read_by_id(path)["sweep"]["priority"] is None
        assert notes

    @pytest.mark.parametrize("deliberate", [1, 3])
    def test_leaves_deliberate_pins_alone(self, settings_manager, deliberate):
        """High and Low can only have come from a real choice."""
        notes, out = self._run(settings_manager, [self._sched("sweep", "recently_added", deliberate)])

        assert out["sweep"]["priority"] == deliberate
        assert notes == []

    def test_leaves_full_library_schedules_alone(self, settings_manager):
        """Full scans run at Normal pinned or not — and must NOT end up
        inheriting the High incoming priority, which would put them on the
        gate's reserved slot and cancel out the whole reservation."""
        notes, out = self._run(settings_manager, [self._sched("nightly", "full_library", 2)])

        assert out["nightly"]["priority"] == 2
        assert notes == []

    def test_mixed_file_only_rewrites_the_matching_rows(self, settings_manager):
        notes, out = self._run(
            settings_manager,
            [
                self._sched("sweep-a", "recently_added", 2),
                self._sched("sweep-b", "recently_added", 1),
                self._sched("nightly", "full_library", 2),
                self._sched("sweep-c", "recently_added", 2),
            ],
        )

        assert [out[k]["priority"] for k in ("sweep-a", "sweep-b", "nightly", "sweep-c")] == [None, 1, 2, None]
        assert any("unpinned 2 Recently Added schedule" in n for n in notes), notes

    @pytest.mark.parametrize("job_type", [None, _MISSING], ids=["config-is-null", "config-key-absent"])
    def test_rows_without_a_usable_config_are_skipped(self, settings_manager, job_type):
        """``config`` absent or explicitly null must not raise mid-boot.

        A row with no job_type defaults to full_library downstream, so
        leaving it pinned is also the correct outcome.
        """
        notes, out = self._run(settings_manager, [self._sched("odd", job_type, 2)])

        assert out["odd"]["priority"] == 2
        assert notes == []

    def test_non_dict_rows_are_skipped(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_to_v14

        path = Path(settings_manager.config_dir) / "schedules.json"
        path.write_text(
            json.dumps({"schedules": {"junk": "not-a-record", "ok": self._sched("ok", "recently_added", 2)}})
        )

        notes = _migrate_to_v14(settings_manager)

        assert self._read_by_id(path)["ok"]["priority"] is None
        assert notes

    def test_row_without_a_priority_key_is_skipped(self, settings_manager):
        rec = self._sched("sweep", "recently_added", 2)
        rec.pop("priority")
        notes, out = self._run(settings_manager, [rec])

        assert "priority" not in out["sweep"]
        assert notes == []

    @pytest.mark.parametrize("payload", ["[]", '"nope"', "{}", '{"schedules": null}'])
    def test_unexpected_top_level_json_is_a_no_op(self, settings_manager, payload):
        from media_preview_generator.upgrade import _migrate_to_v14

        (Path(settings_manager.config_dir) / "schedules.json").write_text(payload)

        assert _migrate_to_v14(settings_manager) == []

    def test_already_unpinned_is_a_no_op(self, settings_manager):
        notes, out = self._run(settings_manager, [self._sched("sweep", "recently_added", None)])

        assert out["sweep"]["priority"] is None
        assert notes == [], "a second run must not re-announce a migration that changed nothing"

    def test_missing_schedules_file_is_a_no_op(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_to_v14

        assert _migrate_to_v14(settings_manager) == []

    def test_unreadable_schedules_file_does_not_break_startup(self, settings_manager):
        """A corrupt schedules.json must not stop the app from booting, and the step stays unfinished."""
        from media_preview_generator.upgrade import _migrate_to_v14, _StepUnfinished

        (Path(settings_manager.config_dir) / "schedules.json").write_text("{not json")

        with pytest.raises(_StepUnfinished):
            _migrate_to_v14(settings_manager)

    def test_read_failure_is_retried_on_the_next_start(self, settings_manager):
        """The read path retries too, not just the write path."""
        from media_preview_generator.upgrade import _UNFINISHED_STEPS_KEY, _migrate_schema

        settings_manager.apply_changes(updates={"_schema_version": 13})
        path = Path(settings_manager.config_dir) / "schedules.json"
        path.write_text("{not json")

        _migrate_schema(settings_manager)
        assert settings_manager.get(_UNFINISHED_STEPS_KEY) == {"14": 1}
        assert settings_manager.get("_schema_version") == CURRENT_SCHEMA_VERSION

        # The user restores the file; the next boot must pick it up despite
        # the version gate already being closed.
        self._write_via_manager(settings_manager.config_dir, [self._sched("sweep", "recently_added", 2)])
        _migrate_schema(settings_manager)

        assert self._read_by_id(path)["sweep"]["priority"] is None
        assert settings_manager.get(_UNFINISHED_STEPS_KEY) is None

    def test_pending_retry_with_the_file_gone_settles_instead_of_looping(self, settings_manager):
        """A pending retry + no schedules.json must stop retrying, or every boot rewrites settings.json and rotates the
        user's pre-upgrade backups out of config_backup_keep. The count an earlier build stored is honoured."""
        from media_preview_generator.upgrade import _UNFINISHED_STEPS_KEY, _V14_RETRY_KEY, _migrate_schema

        settings_manager.apply_changes(updates={"_schema_version": CURRENT_SCHEMA_VERSION, _V14_RETRY_KEY: 1})

        _migrate_schema(settings_manager)

        assert settings_manager.get(_V14_RETRY_KEY) is None
        assert settings_manager.get(_UNFINISHED_STEPS_KEY) is None

    def test_retries_are_bounded(self, settings_manager):
        """A permanently unreadable file must stop being retried: each attempt costs a write and a backup rotation."""
        from media_preview_generator.upgrade import _MAX_STEP_ATTEMPTS, _UNFINISHED_STEPS_KEY, _migrate_schema

        settings_manager.apply_changes(updates={"_schema_version": 13})
        (Path(settings_manager.config_dir) / "schedules.json").write_text("{not json")

        for _ in range(_MAX_STEP_ATTEMPTS + 2):
            _migrate_schema(settings_manager)

        assert settings_manager.get(_UNFINISHED_STEPS_KEY) == {"14": _MAX_STEP_ATTEMPTS}

    def test_write_failure_is_retried_on_the_next_start(self, settings_manager):
        """One transient IO error must not forfeit the migration forever.

        The schema version is bumped after the migration runs, so without a
        retry marker a single failed write leaves the install permanently
        inert with nothing but a log line to show for it.
        """
        from media_preview_generator.upgrade import _UNFINISHED_STEPS_KEY, _migrate_schema

        settings_manager.apply_changes(updates={"_schema_version": 13})
        path = self._write_via_manager(settings_manager.config_dir, [self._sched("sweep", "recently_added", 2)])

        # Fail ONLY the schedules write: settings.json goes through the same
        # helper, and blanket-patching it breaks the sm.set() the failure
        # handler itself makes (the OSError then escapes and aborts boot,
        # which is the opposite of what this test is asserting).
        from media_preview_generator import utils as utils_mod

        real_save = utils_mod.atomic_json_save_with_backup

        def fail_schedules_only(filepath, data, **kwargs):
            if str(filepath).endswith("schedules.json"):
                raise OSError("disk full")
            return real_save(filepath, data, **kwargs)

        with patch.object(utils_mod, "atomic_json_save_with_backup", side_effect=fail_schedules_only):
            _migrate_schema(settings_manager)

        assert self._read_by_id(path)["sweep"]["priority"] == 2, "nothing should have been written"
        assert settings_manager.get(_UNFINISHED_STEPS_KEY) == {"14": 1}
        assert settings_manager.get("_schema_version") == CURRENT_SCHEMA_VERSION

        # Next boot: the version gate says "done", the retry marker says otherwise.
        _migrate_schema(settings_manager)

        assert self._read_by_id(path)["sweep"]["priority"] is None
        assert settings_manager.get(_UNFINISHED_STEPS_KEY) is None

        # The first boot wrote a notice for the steps that did run; the retry adds v14's note to it and keeps its
        # version move, rather than claiming a move from the current version to itself.
        notice = settings_manager.get("_pending_migration_notice")
        assert (notice["from"], notice["to"]) == (13, CURRENT_SCHEMA_VERSION), notice
        assert notice["notes"] == [_USER_FACING_NOTES[21], _USER_FACING_NOTES[14]]

    def test_a_retry_boot_with_no_unread_notice_claims_no_version_move(self, settings_manager):
        from media_preview_generator.upgrade import _V14_RETRY_KEY, _migrate_schema

        settings_manager.apply_changes(updates={"_schema_version": CURRENT_SCHEMA_VERSION, _V14_RETRY_KEY: 1})
        self._write_via_manager(settings_manager.config_dir, [self._sched("sweep", "recently_added", 2)])

        _migrate_schema(settings_manager)

        notice = settings_manager.get("_pending_migration_notice")
        assert "from" not in notice and "to" not in notice, notice
        assert notice["notes"] == [_USER_FACING_NOTES[14]]

    def test_schema_gate_stops_a_post_upgrade_repin_being_undone(self, settings_manager):
        """Re-pinning a sweep to Normal AFTER upgrading is a real choice.

        The version gate is the only thing separating "the old UI wrote
        this" from "the user meant it".
        """
        from media_preview_generator.upgrade import _migrate_schema

        settings_manager.apply_changes(updates={"_schema_version": 13})
        path = self._write_via_manager(settings_manager.config_dir, [self._sched("sweep", "recently_added", 2)])
        _migrate_schema(settings_manager)

        assert self._read_by_id(path)["sweep"]["priority"] is None
        assert settings_manager.get("_schema_version") == CURRENT_SCHEMA_VERSION

        # The user deliberately pins it back to Normal, then restarts.
        data = json.loads(path.read_text())
        data["schedules"]["sweep"]["priority"] = 2
        path.write_text(json.dumps(data))
        _migrate_schema(settings_manager)

        assert self._read_by_id(path)["sweep"]["priority"] == 2, (
            "v14 re-ran on an already-migrated install and undid a deliberate Normal pin"
        )

    def test_v14_emits_friendly_user_string(self, settings_manager):
        """The dashboard notice must explain the change in user language and
        never leak the dev ``v14: unpinned N ...`` log string."""
        from media_preview_generator.upgrade import _migrate_schema

        settings_manager.apply_changes(updates={"_schema_version": 13})
        self._write_via_manager(settings_manager.config_dir, [self._sched("sweep", "recently_added", 2)])
        _migrate_schema(settings_manager)

        notes = (settings_manager.get("_pending_migration_notice") or {}).get("notes") or []
        assert notes == [_USER_FACING_NOTES[14], _USER_FACING_NOTES[21]]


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


class TestMigrationNoticeRetryBoot:
    """An undismissed migration notice must survive both a retry boot and a real version move.

    Reported naively, a retry boot (the schema bump already happened; only a pending v14 retry
    ran) renders "Your settings were migrated from schema v14 to v14". A real version move (an
    ordinary upgrade, e.g. v13/v14 -> v15) has a different naive bug: replacing the notice
    wholesale instead of merging into it drops notes the user never opened the bell to read yet —
    which fires on every upgrade, since a migration can bump the schema without producing any
    *user-facing* note of its own (v15 has none).
    """

    @pytest.mark.parametrize(
        ("schema_seed", "retry_pending", "expected_to", "expect_priority_note"),
        [
            # A v14 upgrader (no retry pending) crossing v14->v15 must keep its undismissed notice. v15 logs a note
            # with no _USER_FACING_NOTES[15] entry, so this boot adds nothing for the user to the notice, and
            # "current != CURRENT_SCHEMA_VERSION" alone is no reason to replace it.
            (14, False, CURRENT_SCHEMA_VERSION, False),
            # A real upgrader who is behind on BOTH v14 and v15: this boot has to merge an
            # existing unread note AND append a genuinely new one in the same pass — the case a
            # single-note test can't distinguish from "replace" (a regression that appends without
            # preserving `existing["notes"]` first would still pass a test with only one note).
            (13, False, CURRENT_SCHEMA_VERSION, True),
            # Retry-only boot: the version gate was already closed (schema at current) and only a
            # pending v14 retry ran.
            (None, True, 14, True),
        ],
    )
    def test_notes_merge_into_an_undismissed_notice(
        self, settings_manager, schema_seed, retry_pending, expected_to, expect_priority_note
    ):
        from media_preview_generator.upgrade import _V14_RETRY_KEY, _migrate_schema

        schema_version = schema_seed if schema_seed is not None else CURRENT_SCHEMA_VERSION
        updates = {
            "_schema_version": schema_version,
            "_pending_migration_notice": {
                "from": 11,
                "to": 14,
                "at": "2026-01-01T00:00:00+00:00",
                "backup": "/config/settings.json.bak",
                "notes": ["An earlier note the user has not read yet."],
            },
        }
        if retry_pending:
            updates[_V14_RETRY_KEY] = 1
        settings_manager.apply_changes(updates=updates)
        TestMigrateToV14._write_via_manager(
            settings_manager.config_dir,
            [TestMigrateToV14._sched("sweep", "recently_added", 2)],
        )

        _migrate_schema(settings_manager)

        notice = settings_manager.get("_pending_migration_notice")
        assert notice["from"] == 11, f"original 'from' must survive the merge: {notice!r}"
        assert notice["to"] == expected_to, notice
        assert notice["notes"][0] == "An earlier note the user has not read yet."
        if expect_priority_note:
            assert any("Incoming job priority" in n for n in notice["notes"]), notice
        else:
            assert not any("Incoming job priority" in n for n in notice["notes"]), notice

    @pytest.mark.parametrize(
        ("notice", "expect_sentence"),
        [
            ({"from": 13, "to": 14, "notes": []}, True),
            ({"from": 14, "to": 14, "notes": []}, False),  # retry boot
            ({"notes": []}, False),  # retry boot, no prior notice
        ],
    )
    def test_card_only_claims_a_version_move_when_there_was_one(self, settings_manager, notice, expect_sentence):
        from media_preview_generator.web import notifications as notif

        settings_manager.apply_changes(updates={"_pending_migration_notice": notice})
        with patch("media_preview_generator.web.settings_manager.get_settings_manager", return_value=settings_manager):
            card = notif._build_schema_migration_notification()

        assert "schema" not in card["body_html"], card["body_html"]
        assert "Your settings were updated" in card["body_html"]
        assert ("from version" in card["body_html"]) is expect_sentence, card["body_html"]
        assert "v?" not in card["body_html"], f"placeholder leaked into the card: {card['body_html']}"


class TestMigrationNoticeBackupAndDismissal:
    """The card must name a real pre-migration backup, and an earlier dismissal must not hide a later notice."""

    @staticmethod
    def _boot(tmp_path, seeded):
        """A settings.json as an older version left it, loaded the way a start loads it."""
        from media_preview_generator.web.settings_manager import SettingsManager

        (tmp_path / "settings.json").write_text(json.dumps(seeded))
        TestMigrateToV14._write_via_manager(tmp_path, [TestMigrateToV14._sched("sweep", "recently_added", 2)])
        return SettingsManager(config_dir=str(tmp_path))

    @staticmethod
    def _seed(kind, **extra):
        from media_preview_generator.upgrade import _V14_RETRY_KEY

        if kind == "version_move":
            return {"_schema_version": 13, "thumbnail_interval": 5, **extra}
        return {"_schema_version": CURRENT_SCHEMA_VERSION, _V14_RETRY_KEY: 1, "thumbnail_interval": 5, **extra}

    @pytest.mark.parametrize("kind", ["version_move", "retry_boot"])
    def test_notice_names_a_backup_holding_the_settings_as_they_were_before_the_migration(self, tmp_path, kind):
        from media_preview_generator.upgrade import _migrate_schema

        seeded = self._seed(kind)
        sm = self._boot(tmp_path, seeded)

        _migrate_schema(sm)

        notice = sm.get("_pending_migration_notice")
        assert Path(notice["backup"]).name.startswith("settings.json.pre-v")
        assert json.loads(Path(notice["backup"]).read_text()) == seeded

    @pytest.mark.parametrize("kind", ["version_move", "retry_boot"])
    @pytest.mark.parametrize("earlier_backup_on_disk", [True, False])
    def test_merging_into_an_unread_notice_names_this_boots_backup_not_the_notices_older_one(
        self, tmp_path, kind, earlier_backup_on_disk
    ):
        """The card keeps the unread notice's "from", but rolling back means restoring the settings as this build
        found them: an unread notice's copy can be a fresh install's first-boot file, and restoring it wipes
        every setting."""
        from media_preview_generator.upgrade import _migrate_schema

        earlier = tmp_path / "settings.json.pre-v1.bak"
        if earlier_backup_on_disk:
            earlier.write_text('{"_env_migrated": true}')
        unread = {"from": 1, "to": 13, "backup": str(earlier), "notes": ["An unread note."]}
        seeded = self._seed(kind, _pending_migration_notice=unread)
        sm = self._boot(tmp_path, seeded)

        _migrate_schema(sm)

        notice = sm.get("_pending_migration_notice")
        assert notice["from"] == 1
        assert notice["backup"] != str(earlier)
        assert json.loads(Path(notice["backup"]).read_text()) == seeded

    def test_an_upgrade_with_no_notes_still_points_an_unread_notice_at_this_boots_backup(self, tmp_path):
        """A 5.1.0 install's unread card names its fresh-install copy (pre-v1.bak, holding nothing); v24 on a server
        with no helper writes no notes, and the card must still move on to the copy this upgrade took."""
        from media_preview_generator.upgrade import _migrate_schema
        from media_preview_generator.web import notifications as notif

        earlier = tmp_path / "settings.json.pre-v1.bak"
        earlier.write_text('{"_env_migrated": true}')
        unread = {"from": 1, "to": 23, "backup": str(earlier), "notes": ["An unread note."]}
        seeded = {"_schema_version": 23, "thumbnail_interval": 5, "_pending_migration_notice": unread}
        sm = self._boot(tmp_path, seeded)

        _migrate_schema(sm)

        notice = sm.get("_pending_migration_notice")
        assert (notice["from"], notice["to"], notice["notes"]) == (1, CURRENT_SCHEMA_VERSION, ["An unread note."])
        assert json.loads(Path(notice["backup"]).read_text()) == seeded
        with patch("media_preview_generator.web.settings_manager.get_settings_manager", return_value=sm):
            body = notif._build_schema_migration_notification()["body_html"]
        assert "pre-v1.bak" not in body
        assert f"<code>{notice['backup']}</code>" in body

    @pytest.mark.parametrize("earlier", ["none", "dismissed"])
    def test_an_upgrade_with_no_notes_and_no_unread_notice_writes_no_card(self, tmp_path, earlier):
        from media_preview_generator.upgrade import _migrate_schema
        from media_preview_generator.web.notifications import SCHEMA_MIGRATION_ID

        extra = {}
        if earlier == "dismissed":
            extra = {
                "_pending_migration_notice": {"from": 1, "to": 23, "backup": "", "notes": []},
                "dismissed_notifications": [SCHEMA_MIGRATION_ID],
            }
        sm = self._boot(tmp_path, {"_schema_version": 23, **extra})

        _migrate_schema(sm)

        assert sm.get("_schema_version") == CURRENT_SCHEMA_VERSION
        assert sm.get("_pending_migration_notice") == extra.get("_pending_migration_notice")
        assert sm.get("dismissed_notifications") == extra.get("dismissed_notifications")

    def test_the_notice_backup_survives_fifteen_ordinary_saves(self, tmp_path, monkeypatch):
        """Saves rotate timestamped backups (keep 10); the pre-upgrade copy must not be one of them."""
        from datetime import UTC, datetime, timedelta

        from media_preview_generator import utils
        from media_preview_generator.upgrade import _migrate_schema

        clock = iter(datetime(2026, 5, 4, tzinfo=UTC) + timedelta(seconds=n) for n in range(1000))

        class SteppingDatetime:
            @staticmethod
            def now(_tz=None):
                return next(clock)

        # Backups are named to the second, so saves in one second share a file and would never rotate.
        monkeypatch.setattr(utils, "datetime", SteppingDatetime)

        seeded = self._seed("version_move")
        sm = self._boot(tmp_path, seeded)

        _migrate_schema(sm)
        for i in range(15):
            sm.set("thumbnail_interval", 100 + i)

        backup = Path(sm.get("_pending_migration_notice")["backup"])
        assert backup.exists()
        assert json.loads(backup.read_text()) == seeded

    def test_a_retry_boot_names_the_copy_it_took_last_time(self, tmp_path):
        from media_preview_generator.upgrade import _backup_settings_before_migrating

        sm = self._boot(tmp_path, self._seed("version_move"))
        existing = Path(f"{sm.settings_file}.pre-v13.bak")
        existing.write_bytes(Path(sm.settings_file).read_bytes())

        assert _backup_settings_before_migrating(sm, 13) == str(existing)
        assert sorted(p.name for p in tmp_path.glob("settings.json.pre-v*")) == ["settings.json.pre-v13.bak"]

    def test_an_earlier_upgrades_copy_is_kept_and_a_new_one_taken_of_settings_changed_since(self, tmp_path):
        """Rolled back by restoring pre-v13.bak, changed on the older build, upgraded again: the way back now is the
        settings as they are, and the first upgrade's copy stays as it was."""
        from media_preview_generator.upgrade import _backup_settings_before_migrating

        sm = self._boot(tmp_path, self._seed("version_move"))
        earlier = Path(f"{sm.settings_file}.pre-v13.bak")
        earlier.write_text("earliest")

        taken = _backup_settings_before_migrating(sm, 13)

        assert taken != str(earlier)
        assert Path(taken).name.startswith("settings.json.pre-v13.")
        assert Path(taken).read_bytes() == Path(sm.settings_file).read_bytes()
        assert earlier.read_text() == "earliest"
        assert _backup_settings_before_migrating(sm, 13) == taken  # a retry boot of this upgrade reuses it

    def test_a_second_upgrade_after_a_rollback_names_a_copy_of_the_settings_it_migrated(self, tmp_path):
        from media_preview_generator.upgrade import _migrate_schema
        from media_preview_generator.utils import timestamped_backups

        first = self._seed("version_move")
        _migrate_schema(self._boot(tmp_path, first))
        first_copy = tmp_path / "settings.json.pre-v13.bak"
        assert json.loads(first_copy.read_text()) == first

        changed_on_the_older_build = {**first, "thumbnail_interval": 10}
        sm = self._boot(tmp_path, changed_on_the_older_build)
        _migrate_schema(sm)

        named = Path(sm.get("_pending_migration_notice")["backup"])
        assert named != first_copy
        assert json.loads(named.read_text()) == changed_on_the_older_build
        assert json.loads(first_copy.read_text()) == first
        assert str(named) not in timestamped_backups(str(sm.settings_file))  # saves never prune it

    def test_notice_names_no_backup_when_none_could_be_written(self, tmp_path, monkeypatch):
        from media_preview_generator.upgrade import _migrate_schema

        sm = self._boot(tmp_path, self._seed("version_move"))

        def full_disk_half_way(src, dst, **_kwargs):
            Path(dst).write_bytes(Path(src).read_bytes()[:5])
            raise OSError("No space left on device")

        monkeypatch.setattr("media_preview_generator.utils.shutil.copy2", full_disk_half_way)

        _migrate_schema(sm)

        assert sm.get("_schema_version") == CURRENT_SCHEMA_VERSION
        assert sm.get("_pending_migration_notice")["backup"] == ""
        # Neither the backup's name nor a temp copy is left holding the first bytes.
        assert not list(Path(sm.settings_file).parent.glob("settings.json.*pre-v13*"))

    @pytest.mark.parametrize("kind", ["version_move", "retry_boot"])
    def test_a_new_notice_shows_even_when_the_card_was_dismissed_permanently_before(self, tmp_path, monkeypatch, kind):
        from media_preview_generator.upgrade import _migrate_schema
        from media_preview_generator.web import notifications as notif

        stored = [notif.SCHEMA_MIGRATION_ID, notif.TIMEZONE_MISCONFIGURED_ID]
        sm = self._boot(tmp_path, self._seed(kind, dismissed_notifications=stored))

        _migrate_schema(sm)

        assert sm.dismissed_notifications == [notif.TIMEZONE_MISCONFIGURED_ID]
        silence_bell_sources(monkeypatch, "_build_schema_migration_notification")
        with patch("media_preview_generator.web.settings_manager.get_settings_manager", return_value=sm):
            active = notif.build_active_notifications(dismissed_permanent=sm.dismissed_notifications)
        assert [card["id"] for card in active] == [notif.SCHEMA_MIGRATION_ID]
        assert f"<code>{sm.get('_pending_migration_notice')['backup']}</code>" in active[0]["body_html"]

    @pytest.mark.parametrize("kind", ["version_move", "retry_boot"])
    @pytest.mark.parametrize("earlier_notice", ["dismissed", "unread"])
    def test_an_earlier_notice_is_merged_into_the_new_one_only_while_it_is_unread(self, tmp_path, kind, earlier_notice):
        """Older versions dismissed the card by storing its id and left the notice itself in settings.json."""
        from media_preview_generator.upgrade import _migrate_schema
        from media_preview_generator.web.notifications import SCHEMA_MIGRATION_ID

        earlier_backup = tmp_path / "settings.json.20260101-000000.bak"
        earlier_backup.write_text('{"_schema_version": 11}')
        earlier = {"from": 11, "to": 13, "backup": str(earlier_backup), "notes": ["An earlier note."]}
        dismissals = [SCHEMA_MIGRATION_ID] if earlier_notice == "dismissed" else []
        sm = self._boot(
            tmp_path, self._seed(kind, _pending_migration_notice=earlier, dismissed_notifications=dismissals)
        )

        _migrate_schema(sm)

        notice = sm.get("_pending_migration_notice")
        this_upgrades_notes = [_USER_FACING_NOTES[14]]
        if kind == "version_move":
            this_upgrades_notes.append(_USER_FACING_NOTES[21])
        if earlier_notice == "unread":
            assert notice["notes"] == ["An earlier note.", *this_upgrades_notes]
            assert notice["from"] == 11
        else:
            assert notice["notes"] == this_upgrades_notes
            assert notice.get("from") == (13 if kind == "version_move" else None)
        assert Path(notice["backup"]).name.startswith("settings.json.pre-v")
        assert notice["backup"] != str(earlier_backup)
        assert sm.dismissed_notifications == []

    def test_a_migration_that_writes_no_notice_leaves_stored_dismissals_alone(self, tmp_path):
        from media_preview_generator.upgrade import _migrate_schema
        from media_preview_generator.web.notifications import SCHEMA_MIGRATION_ID

        # A boot already at the current version runs no step and writes no notice.
        sm = self._boot(
            tmp_path, {"_schema_version": CURRENT_SCHEMA_VERSION, "dismissed_notifications": [SCHEMA_MIGRATION_ID]}
        )

        _migrate_schema(sm)

        assert sm.get("_schema_version") == CURRENT_SCHEMA_VERSION
        assert sm.get("_pending_migration_notice") is None
        assert sm.dismissed_notifications == [SCHEMA_MIGRATION_ID]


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


def _plex_entry(server_id: str, name: str, agent: dict | None, server_type: str = "plex") -> dict:
    entry: dict = {"id": server_id, "type": server_type, "name": name, "enabled": True, "url": "http://p:32400"}
    if agent is not None:
        entry["markers"] = {
            "enabled": True,
            "library_ids": None,
            "plex": {"db_write_confirmed_at": "2026-01-01", "on_plex_redetect": "restore", "agent": agent},
        }
    return entry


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
    DRAIN = "media_preview_generator.web.routes.job_runner.start_pending_jobs"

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


def test_a_schedule_named_the_way_older_versions_did_still_counts_as_the_scanner_for_its_entry():
    from media_preview_generator.upgrade import _has_recently_added_schedule

    schedules = [
        {
            "name": "Recently Added Scanner — 3",
            "config": {"job_type": "recently_added"},
            "library_ids": ["9"],
        }
    ]

    assert _has_recently_added_schedule(schedules, "3") is True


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


class TestSeededValuesAreChecked:
    """What the first start copies from the environment must be a value the app accepts."""

    @pytest.mark.parametrize(
        ("env_name", "raw", "key", "saved"),
        [
            ("LOG_LEVEL", "info", "log_level", "INFO"),
            ("TONEMAP_ALGORITHM", "Mobius", "tonemap_algorithm", "mobius"),
            ("THUMBNAIL_INTERVAL", "120", "thumbnail_interval", 60),
            ("THUMBNAIL_QUALITY", "20", "thumbnail_quality", 10),
            ("PLEX_TIMEOUT", "5", "plex_timeout", 10),
        ],
    )
    def test_a_value_is_saved_in_a_form_the_app_accepts(self, settings_manager, monkeypatch, env_name, raw, key, saved):
        from media_preview_generator.upgrade import _migrate_env_vars

        monkeypatch.setenv(env_name, raw)
        _migrate_env_vars(settings_manager)

        assert settings_manager.get(key) == saved

    @pytest.mark.parametrize(
        ("env_name", "raw", "key"),
        [("LOG_LEVEL", "WARN", "log_level"), ("TONEMAP_ALGORITHM", "bt2390", "tonemap_algorithm")],
    )
    def test_an_unknown_choice_is_skipped_with_a_warning(
        self, settings_manager, monkeypatch, warnings_logged, env_name, raw, key
    ):
        from media_preview_generator.upgrade import _migrate_env_vars

        monkeypatch.setenv(env_name, raw)
        _migrate_env_vars(settings_manager)

        assert settings_manager.get(key) is None
        assert any(env_name in message and "isn't one of" in message for message in warnings_logged)

    @pytest.mark.parametrize("key", ["thumbnail_interval", "thumbnail_quality", "plex_timeout"])
    def test_the_seeding_ranges_are_the_ones_load_config_accepts(self, key):
        from media_preview_generator.config.limits import SETTING_INT_RANGES
        from media_preview_generator.config.validation import validate_processing_config

        def errors(value):
            values = {"thumbnail_interval": 5, "thumbnail_quality": 4, "plex_timeout": 60, key: value}
            found: list[str] = []
            validate_processing_config(*values.values(), "hable", found)
            return found

        low, high = SETTING_INT_RANGES[key]
        assert errors(low) == [] and errors(high) == []
        assert errors(low - 1) and errors(high + 1)

    def test_ffmpeg_threads_beyond_the_limit_are_clamped(self, monkeypatch):
        from media_preview_generator.upgrade import _build_gpu_config_from_env

        monkeypatch.setenv("FFMPEG_THREADS", "99")
        with patch(
            "media_preview_generator.gpu.detect.detect_all_gpus",
            return_value=[("nvidia", "/dev/nvidia0", {"name": "RTX"})],
        ):
            assert _build_gpu_config_from_env()[0]["ffmpeg_threads"] == 32


class TestRemovedEnvVarWarnings:
    """A removed variable is only called ignored when nothing was copied from it."""

    @staticmethod
    def _messages(warnings_logged, name):
        return [message for message in warnings_logged if name in message]

    def test_an_imported_variable_is_not_called_ignored(self, settings_manager, monkeypatch, warnings_logged):
        from media_preview_generator.upgrade import _migrate_env_vars

        monkeypatch.setenv("GPU_THREADS", "2")
        monkeypatch.setenv("PLEX_LIBRARIES", "Movies")
        with patch(
            "media_preview_generator.gpu.detect.detect_all_gpus",
            return_value=[("nvidia", "cuda:0", {"name": "RTX"})],
        ):
            _migrate_env_vars(settings_manager)

        for name in ("GPU_THREADS", "PLEX_LIBRARIES"):
            assert self._messages(warnings_logged, name) == [
                f"Environment variable {name} was copied into settings.json and can be removed."
            ]

    def test_gpu_variables_with_no_gpu_found_are_called_ignored(self, settings_manager, monkeypatch, warnings_logged):
        from media_preview_generator.upgrade import _migrate_env_vars

        monkeypatch.setenv("GPU_THREADS", "2")
        with patch("media_preview_generator.gpu.detect.detect_all_gpus", return_value=[]):
            _migrate_env_vars(settings_manager)

        (message,) = self._messages(warnings_logged, "GPU_THREADS")
        assert "ignored" in message

    def test_a_variable_with_no_effect_warns_on_every_start(self, settings_manager, monkeypatch, warnings_logged):
        from media_preview_generator.upgrade import _migrate_env_vars

        monkeypatch.setenv("SORT_BY", "newest")
        _migrate_env_vars(settings_manager)
        _migrate_env_vars(settings_manager)

        assert len(self._messages(warnings_logged, "SORT_BY")) == 2


class TestScannerStepThatCannotFinish:
    """v4 keeps the old scanner settings until the schedules exist."""

    LEGACY = {"_schema_version": 3, "recently_added_enabled": True, "recently_added_interval_minutes": "15m"}

    def test_a_locked_jobstore_keeps_the_settings_and_the_next_start_finishes(
        self, settings_manager, _fresh_schedule_manager
    ):
        from media_preview_generator.upgrade import _UNFINISHED_STEPS_KEY, _migrate_schema
        from media_preview_generator.web.scheduler import get_schedule_manager

        settings_manager.apply_changes(updates=dict(self.LEGACY))
        with patch("media_preview_generator.web.scheduler.get_schedule_manager", side_effect=OSError("locked")):
            _migrate_schema(settings_manager)

        assert settings_manager.get("recently_added_enabled") is True
        assert settings_manager.get("_schema_version") == CURRENT_SCHEMA_VERSION
        assert settings_manager.get(_UNFINISHED_STEPS_KEY) == {"4": 1}
        notes = settings_manager.get("_pending_migration_notice")["notes"]
        assert any("Recently Added scanner" in note for note in notes), notes

        _migrate_schema(settings_manager)

        (schedule,) = get_schedule_manager(config_dir=_fresh_schedule_manager).get_all_schedules()
        assert schedule["trigger_value"] == "15"  # "15m" isn't a number: the default
        assert settings_manager.get("recently_added_enabled") is None
        assert settings_manager.get(_UNFINISHED_STEPS_KEY) is None

    @pytest.mark.parametrize(
        ("interval", "lookback", "expected"),
        [("1", "9999", ("5", 720)), (99999, 0, ("1440", 24)), ("x", [1], ("15", 24))],
    )
    def test_bad_scanner_numbers_are_limited(
        self, settings_manager, _fresh_schedule_manager, interval, lookback, expected
    ):
        from media_preview_generator.upgrade import _migrate_to_v4
        from media_preview_generator.web.scheduler import get_schedule_manager

        settings_manager.apply_changes(
            updates={
                "recently_added_enabled": True,
                "recently_added_interval_minutes": interval,
                "recently_added_lookback_hours": lookback,
            }
        )
        _migrate_to_v4(settings_manager)

        (schedule,) = get_schedule_manager(config_dir=_fresh_schedule_manager).get_all_schedules()
        assert (schedule["trigger_value"], schedule["config"]["lookback_hours"]) == expected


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

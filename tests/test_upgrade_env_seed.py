"""What the first start copies from environment variables into settings.json."""

# ruff: noqa: F811 - imported fixtures

from unittest.mock import patch

import pytest

from tests.helpers.upgrade_settings import settings_manager, warnings_logged  # noqa: F401 - fixtures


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

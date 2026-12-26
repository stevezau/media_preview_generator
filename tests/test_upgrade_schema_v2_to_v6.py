"""Settings schema steps 2 to 6: GPU config, and legacy settings turned into schedules."""

# ruff: noqa: F811 - imported fixtures

from pathlib import Path
from unittest.mock import patch

import pytest

from media_preview_generator.upgrade import CURRENT_SCHEMA_VERSION
from tests.helpers.upgrade_settings import settings_manager, warnings_logged  # noqa: F401 - fixtures

_ONE_GPU = [("nvidia", "/dev/nvidia0", {"name": "RTX 4090"})]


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

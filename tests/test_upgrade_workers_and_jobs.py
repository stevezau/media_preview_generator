"""Upgrades from 5.4.0, 5.5.0 and 5.6.1 (all schema 25): the worker settings and the saved jobs they left behind."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from media_preview_generator.upgrade import (
    _UNFINISHED_STEPS_KEY,
    CURRENT_SCHEMA_VERSION,
    _migrate_to_v28,
    _StepUnfinished,
    run_migrations,
)
from media_preview_generator.web.job_models import JobStatus, is_user_visible_job
from media_preview_generator.web.jobs import JobManager
from media_preview_generator.web.settings_manager import SettingsManager
from media_preview_generator.worker_groups import configured_group_totals, groups_from_legacy

# The jobs table as 5.4.0, 5.5.0 and 5.6.1 create it.
_JOBS_TABLE = """CREATE TABLE jobs (
    id TEXT PRIMARY KEY, status TEXT NOT NULL, created_at TEXT NOT NULL, started_at TEXT, completed_at TEXT,
    library_id TEXT, library_name TEXT, server_id TEXT, server_name TEXT, server_type TEXT,
    priority INTEGER NOT NULL DEFAULT 2, paused INTEGER NOT NULL DEFAULT 0, error TEXT,
    progress_json TEXT NOT NULL DEFAULT '{}', config_json TEXT NOT NULL DEFAULT '{}',
    publishers_json TEXT NOT NULL DEFAULT '[]', parent_schedule_id TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'previews')"""

# Today, because the job store deletes finished jobs older than its retention when it opens.
_CREATED = datetime.now(UTC).isoformat()


def _write_jobs(config_dir, *rows: dict) -> None:
    with closing(sqlite3.connect(Path(config_dir) / "jobs.db")) as conn, conn:
        conn.execute(_JOBS_TABLE)
        for row in rows:
            row = {"status": "completed", "created_at": _CREATED, "completed_at": _CREATED, **row}
            row["config_json"] = json.dumps(row.pop("config", {}))
            row["publishers_json"] = json.dumps(row.pop("publishers", []))
            columns = ", ".join(row)
            conn.execute(f"INSERT INTO jobs ({columns}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))


def _stored(config_dir) -> dict[str, dict]:
    with closing(sqlite3.connect(Path(config_dir) / "jobs.db")) as conn:
        conn.row_factory = sqlite3.Row
        rows = [dict(row) for row in conn.execute("SELECT * FROM jobs")]
    for row in rows:
        row["config"] = json.loads(row.pop("config_json"))
        row["publishers"] = json.loads(row.pop("publishers_json"))
    return {row["id"]: row for row in rows}


@pytest.fixture
def install(tmp_path):
    """``install(settings)``: a settings manager over a schema 25 settings.json."""

    def make(settings: dict | None = None) -> SettingsManager:
        saved = {"_schema_version": 25, "setup_complete": True, **(settings or {})}
        (tmp_path / "settings.json").write_text(json.dumps(saved))
        return SettingsManager(config_dir=str(tmp_path))

    return make


class TestSavedJobsAfterTheUpgrade:
    def test_a_flagged_retry_attempt_becomes_a_retry_of_its_job(self, install, tmp_path):
        attempt = {"is_retry_attempt": True, "parent_chain_id": "head", "retry_attempt": 1}
        _write_jobs(tmp_path, {"id": "head"}, {"id": "attempt", "config": attempt})

        run_migrations(install())

        jobs = JobManager(config_dir=str(tmp_path))
        assert jobs.get_job("attempt").config == {"is_retry": True, "parent_job_id": "head", "retry_attempt": 1}
        assert [job.id for job in jobs.get_all_jobs() if is_user_visible_job(job)] == ["head"]
        assert jobs.delete_job("head") is True
        assert jobs.get_job("attempt") is None

    @pytest.mark.parametrize("status", ["pending", "running"])
    def test_an_unfinished_flagged_attempt_is_failed_not_started_again(self, install, tmp_path, status):
        attempt = {"is_retry_attempt": True, "parent_chain_id": "head"}
        _write_jobs(
            tmp_path,
            {"id": "head"},
            {"id": "attempt", "status": status, "completed_at": None, "paused": 1, "config": attempt},
        )

        run_migrations(install())

        row = _stored(tmp_path)["attempt"]
        assert (row["status"], row["paused"]) == ("failed", 0)
        assert row["error"] == "This retry was interrupted by a restart before the upgrade."
        assert row["completed_at"]
        assert JobManager(config_dir=str(tmp_path)).get_job("attempt").status == JobStatus.FAILED

    def test_an_attempt_whose_job_is_gone_stays_in_the_history(self, install, tmp_path):
        attempt = {"is_retry_attempt": True, "parent_chain_id": "deleted-long-ago"}
        _write_jobs(tmp_path, {"id": "attempt", "config": attempt})

        run_migrations(install())

        jobs = JobManager(config_dir=str(tmp_path))
        assert jobs.get_job("attempt").config == {}
        assert is_user_visible_job(jobs.get_job("attempt"))

    @pytest.mark.parametrize(
        ("config", "reasons"),
        [({}, ["manual"]), ({"paused_by_schedule": True}, ["schedule"]), ({"pause_reasons": ["node"]}, ["node"])],
        ids=["by-hand", "stop-time", "already-listed"],
    )
    def test_a_paused_job_keeps_who_paused_it(self, install, tmp_path, config, reasons):
        _write_jobs(
            tmp_path,
            {"id": "paused", "status": "pending", "completed_at": None, "paused": 1, "config": config},
        )

        run_migrations(install())

        assert _stored(tmp_path)["paused"]["config"]["pause_reasons"] == reasons

    @pytest.mark.parametrize(
        ("source", "expected"), [("scheduled", "schedule"), ("version_rerun", "version_rerun"), ("sonarr", "sonarr")]
    )
    def test_a_renamed_source_gets_its_new_name(self, install, tmp_path, source, expected):
        _write_jobs(tmp_path, {"id": "job", "config": {"source": source}})

        run_migrations(install())

        assert _stored(tmp_path)["job"]["config"] == {"source": expected}

    def test_chapter_failures_counted_by_status_keep_their_warning(self, install, tmp_path):
        publishers = [
            {"server_id": "s1", "counts": {"published_chapters_failed": 2, "published_pending_chapters": 1}},
            {"server_id": "s2", "counts": {"published": 3}},
        ]
        _write_jobs(tmp_path, {"id": "job", "publishers": publishers})

        run_migrations(install())

        first, second = _stored(tmp_path)["job"]["publishers"]
        assert first["chapter_counts"] == {"failed": 2, "incomplete": 1}
        assert "chapter_counts" not in second

    def test_every_row_is_kept_and_a_row_that_cant_be_read_is_left_alone(self, install, tmp_path):
        _write_jobs(tmp_path, {"id": "broken"}, {"id": "plain", "config": {"source": "sonarr"}})
        with closing(sqlite3.connect(tmp_path / "jobs.db")) as conn, conn:
            conn.execute("UPDATE jobs SET config_json = '{not json', publishers_json = '{' WHERE id = 'broken'")

        run_migrations(install())

        with closing(sqlite3.connect(tmp_path / "jobs.db")) as conn:
            rows = dict(conn.execute("SELECT id, config_json FROM jobs"))
        assert rows == {"broken": "{not json", "plain": '{"source": "sonarr"}'}

    def test_a_second_run_changes_nothing(self, install, tmp_path):
        attempt = {"is_retry_attempt": True, "parent_chain_id": "head", "source": "scheduled"}
        _write_jobs(tmp_path, {"id": "head"}, {"id": "attempt", "config": attempt})
        settings = install()
        run_migrations(settings)
        before = _stored(tmp_path)

        notes = _migrate_to_v28(settings)

        assert _stored(tmp_path) == before
        assert not [note for note in notes if "saved job" in note]

    def test_an_install_with_no_job_database_gets_none(self, install, tmp_path):
        run_migrations(install())

        assert not (tmp_path / "jobs.db").exists()

    def test_a_job_database_that_cant_be_changed_is_tried_again_at_the_next_start(self, install, tmp_path):
        (tmp_path / "jobs.db").write_bytes(b"this is not a database, and never was one" * 20)
        settings = install()

        with pytest.raises(_StepUnfinished):
            _migrate_to_v28(settings)

        run_migrations(settings)
        assert settings.get(_UNFINISHED_STEPS_KEY) == {"28": 1}
        assert settings.get("_schema_version") == CURRENT_SCHEMA_VERSION


class TestWorkerSettingsAfterTheUpgrade:
    def test_saved_groups_are_left_as_they_are(self, install):
        groups = groups_from_legacy({"cpu_threads": 3, "gpu_config": [{"device": "cuda:0", "workers": 2}]})
        settings = install({"worker_groups": groups, "gpu_config": [{"device": "cuda:0", "enabled": True}]})

        run_migrations(settings)

        assert settings.worker_groups == groups

    def test_a_file_with_only_the_old_counts_sizes_workers_from_them(self, install):
        settings = install({"cpu_threads": 3, "gpu_config": [{"device": "cuda:0", "enabled": True, "workers": 2}]})

        run_migrations(settings)

        assert configured_group_totals(settings.worker_groups) == (2, 3)
        assert (settings.gpu_threads, settings.cpu_threads) == (2, 3)


class TestUnreadableSettingsFile:
    def test_the_app_starts_leaves_the_file_alone_and_adds_no_gpu_workers(self, tmp_path):
        broken = '{"cpu_threads": 8, "gpu_config": ['
        (tmp_path / "settings.json").write_text(broken)
        _write_jobs(tmp_path, {"id": "job", "config": {"source": "scheduled"}})

        settings = SettingsManager(config_dir=str(tmp_path))
        run_migrations(settings)

        assert settings.load_failed is True
        assert (tmp_path / "settings.json").read_text() == broken
        assert (settings.gpu_threads, settings.cpu_threads) == (0, 1)
        assert _stored(tmp_path)["job"]["config"] == {"source": "scheduled"}

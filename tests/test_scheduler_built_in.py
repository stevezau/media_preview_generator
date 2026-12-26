"""The jobs the app schedules itself, and the leftovers it clears at start."""

import json
import os
from unittest.mock import MagicMock, patch

import pytest
from loguru import logger

# Imported before any test patches ``web.jobs.get_job_manager``: both bind it at import time, and a first import under
# that patch would keep the fake for every later test in the worker.
from media_preview_generator.markers import reconcile, triggers
from media_preview_generator.web.scheduler import ScheduleManager
from tests.helpers.scheduler_setup import _logged_errors


class TestLibraryHealthNightly:
    """The internal library-health job, 03:00 by default."""

    def test_registered_at_three_am_and_hidden_from_user_schedules(self, scheduler_manager):
        from apscheduler.triggers.cron import CronTrigger

        job = scheduler_manager.scheduler.get_job("__library_health_nightly")
        assert job is not None
        assert isinstance(job.trigger, CronTrigger)
        fields = {f.name: str(f) for f in job.trigger.fields}
        assert (fields["hour"], fields["minute"]) == ("3", "0")
        assert all(s["id"] != "__library_health_nightly" for s in scheduler_manager.get_all_schedules())

    def test_runs_one_at_a_time_and_coalesces_missed_runs(self, scheduler_manager):
        job = scheduler_manager.scheduler.get_job("__library_health_nightly")
        assert job.coalesce is True
        assert job.max_instances == 1

    def test_start_survives_a_failed_nightly_import(self, tmp_path, monkeypatch):
        import builtins

        real_import = builtins.__import__

        def failing_import(name, *args, **kwargs):
            if name.endswith("library_health.runner"):
                raise ImportError("boom")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", failing_import)
        manager = ScheduleManager(config_dir=str(tmp_path / "config"), run_job_callback=None)
        try:
            manager.start()
            assert manager.scheduler.running
            assert manager.scheduler.get_job("__library_health_nightly") is None
        finally:
            manager.stop()

    def test_registers_at_the_saved_time(self, scheduler_manager, monkeypatch):
        from media_preview_generator.web import builtin_jobs

        monkeypatch.setattr(
            "media_preview_generator.web.scheduler.load_builtin_jobs",
            lambda: builtin_jobs.read_builtin_jobs({"library_health": {"time": "02:15"}}),
        )

        scheduler_manager.apply_builtin_jobs()

        fields = {
            f.name: str(f) for f in scheduler_manager.scheduler.get_job("__library_health_nightly").trigger.fields
        }
        assert (fields["hour"], fields["minute"]) == ("2", "15")

    def test_switched_off_removes_the_job_and_apply_brings_it_back(self, scheduler_manager, monkeypatch):
        from media_preview_generator.web import builtin_jobs

        off = builtin_jobs.read_builtin_jobs({"library_health": {"enabled": False}})
        monkeypatch.setattr("media_preview_generator.web.scheduler.load_builtin_jobs", lambda: off)

        scheduler_manager.apply_builtin_jobs()
        scheduler_manager.apply_builtin_jobs()

        assert scheduler_manager.scheduler.get_job("__library_health_nightly") is None
        assert scheduler_manager.scheduler.get_job("__markers_check_servers_daily") is not None

        monkeypatch.setattr(
            "media_preview_generator.web.scheduler.load_builtin_jobs",
            lambda: builtin_jobs.read_builtin_jobs(None),
        )
        scheduler_manager.apply_builtin_jobs()

        assert scheduler_manager.scheduler.get_job("__library_health_nightly") is not None

    def test_job_next_run_reports_the_fire_time(self, scheduler_manager):
        from media_preview_generator.web.scheduler import job_next_run

        assert job_next_run("__library_health_nightly") is not None
        assert job_next_run("missing") is None


class TestRetiredCheckServersSchedules:
    """Check servers is automatic now: a saved Check servers schedule is deleted at startup, naming it."""

    LEGACY = {"job_type": "intro_credits", "reconcile": True}

    def _write(self, config_dir, schedules):
        os.makedirs(config_dir, exist_ok=True)
        with open(os.path.join(config_dir, "schedules.json"), "w") as f:
            json.dump({"schedules": schedules}, f)

    @staticmethod
    def _entry(sched_id, config, name="Check servers"):
        return {
            "id": sched_id,
            "name": name,
            "trigger_type": "interval",
            "trigger_value": "720",
            "library_ids": [],
            "library_name": "",
            "config": config,
            "enabled": True,
            "stop_time": "06:00",
        }

    def test_the_schedule_is_deleted_with_a_warning_and_its_jobstore_entries_go(self, tmp_path):
        from media_preview_generator.web.scheduler import execute_schedule_stop, execute_scheduled_job

        config_dir = str(tmp_path / "config")
        self._write(config_dir, {"old": self._entry("old", self.LEGACY), "keep": self._entry("keep", {})})

        warnings: list[str] = []
        handler = logger.add(warnings.append, level="WARNING", format="{message}")
        try:
            manager = ScheduleManager(config_dir=config_dir)
        finally:
            logger.remove(handler)
        # The start and stop jobs an older build stored in scheduler.db (the tests' in-memory jobstore doesn't
        # survive a manager, so they are queued on this one before it starts).
        manager.scheduler.add_job(execute_scheduled_job, "cron", hour=4, id="old", args=["old"])
        manager.scheduler.add_job(execute_schedule_stop, "cron", hour=5, id="old__stop", args=["old"])
        try:
            manager.start()
            assert [s["id"] for s in manager.get_all_schedules()] == ["keep"]
            ids = {job.id for job in manager.scheduler.get_jobs()}
            assert "old" not in ids and "old__stop" not in ids and "keep" in ids
            assert len([w for w in warnings if "'Check servers'" in w and "old" in w]) == 1
            with open(manager.schedules_file) as f:
                assert list(json.load(f)["schedules"]) == ["keep"]
        finally:
            manager.stop()

    def test_a_stale_tick_of_a_retired_schedule_does_nothing(self, scheduler_manager):
        from media_preview_generator.web.scheduler import execute_scheduled_job

        callback = MagicMock()
        scheduler_manager.set_run_job_callback(callback)
        with patch.object(triggers, "create_intro_credits_job") as create:
            execute_scheduled_job("old", [], "", dict(self.LEGACY), None, None)

        callback.assert_not_called()
        create.assert_not_called()


class TestDailyCheckServers:
    """Check servers runs by itself once a day, whenever Intro & Credits is on anywhere."""

    def test_it_is_registered_at_04_30_and_hidden_from_user_schedules(self, scheduler_manager):
        job = scheduler_manager.scheduler.get_job("__markers_check_servers_daily")

        assert job is not None
        assert "hour='4'" in str(job.trigger) and "minute='30'" in str(job.trigger)
        assert job.coalesce and job.max_instances == 1 and job.misfire_grace_time == 3600
        assert scheduler_manager.get_all_schedules() == []

    def test_apply_moves_it_to_the_saved_time(self, scheduler_manager, monkeypatch):
        from media_preview_generator.web import builtin_jobs

        monkeypatch.setattr(
            "media_preview_generator.web.scheduler.load_builtin_jobs",
            lambda: builtin_jobs.read_builtin_jobs({"check_servers": {"time": "05:10"}}),
        )

        scheduler_manager.apply_builtin_jobs()

        trigger = str(scheduler_manager.scheduler.get_job("__markers_check_servers_daily").trigger)
        assert "hour='5'" in trigger and "minute='10'" in trigger

    def test_switched_off_it_is_not_registered(self, scheduler_manager, monkeypatch):
        from media_preview_generator.web import builtin_jobs

        monkeypatch.setattr(
            "media_preview_generator.web.scheduler.load_builtin_jobs",
            lambda: builtin_jobs.read_builtin_jobs({"check_servers": {"enabled": False}}),
        )

        scheduler_manager.apply_builtin_jobs()

        assert scheduler_manager.scheduler.get_job("__markers_check_servers_daily") is None
        scheduler_manager.apply_builtin_jobs()  # removing an already-missing job is quiet

    def test_a_stale_run_does_nothing_when_switched_off(self, monkeypatch):
        from media_preview_generator.web import builtin_jobs
        from media_preview_generator.web.scheduler import run_markers_check_servers_daily

        run = MagicMock()
        monkeypatch.setattr(reconcile, "run_markers_reconcile", run)
        monkeypatch.setattr(
            "media_preview_generator.web.scheduler.load_builtin_jobs",
            lambda: builtin_jobs.read_builtin_jobs({"check_servers": {"enabled": False}}),
        )

        run_markers_check_servers_daily()

        run.assert_not_called()

    def test_it_queues_check_servers(self, monkeypatch):
        from media_preview_generator.web.scheduler import run_markers_check_servers_daily

        run = MagicMock()
        monkeypatch.setattr(reconcile, "run_markers_reconcile", run)
        monkeypatch.setattr(
            "media_preview_generator.web.settings_manager.get_settings_manager",
            lambda: MagicMock(processing_paused=False),
        )

        run_markers_check_servers_daily()

        run.assert_called_once_with()

    def test_it_queues_check_servers_even_while_processing_is_paused(self, monkeypatch):
        """A queued job waits out a pause at admission; skipping would lose the check for good if 04:30 is quiet."""
        from media_preview_generator.web.scheduler import run_markers_check_servers_daily

        run = MagicMock()
        monkeypatch.setattr(reconcile, "run_markers_reconcile", run)
        monkeypatch.setattr(
            "media_preview_generator.web.settings_manager.get_settings_manager",
            lambda: MagicMock(processing_paused=True),
        )

        run_markers_check_servers_daily()

        run.assert_called_once_with()

    def test_a_failure_is_logged_not_raised(self, monkeypatch):
        from media_preview_generator.web.scheduler import run_markers_check_servers_daily

        run = MagicMock(side_effect=RuntimeError("jobs.db locked"))
        monkeypatch.setattr(reconcile, "run_markers_reconcile", run)
        monkeypatch.setattr(
            "media_preview_generator.web.settings_manager.get_settings_manager",
            lambda: MagicMock(processing_paused=False),
        )

        with _logged_errors() as errors:
            run_markers_check_servers_daily()

        run.assert_called_once_with()
        assert errors == ["Daily Check servers could not start. It will try again tomorrow."]


class TestDailyCheckServersOrphans:
    """The daily check frees a Check servers job a deleted schedule's stop time left paused, so it can't block it."""

    @pytest.fixture
    def jm(self, scheduler_manager, tmp_path, monkeypatch):
        from media_preview_generator.web.jobs import JobManager

        jm = JobManager(config_dir=str(tmp_path / "jobs"))
        monkeypatch.setattr("media_preview_generator.web.jobs.get_job_manager", lambda: jm)
        monkeypatch.setattr(reconcile, "get_job_manager", lambda: jm)
        run = MagicMock()
        monkeypatch.setattr(reconcile, "run_markers_reconcile", run)
        jm.run = run
        return jm

    @staticmethod
    def _check_servers_job(jm, schedule_id):
        job = jm.create_job(
            library_name="Intro & Credits · Check servers",
            config={"reconcile": True, "kind": "intro_credits", "libraries": []},
            kind="intro_credits",
            parent_schedule_id=schedule_id,
        )
        jm.start_job(job.id)
        return job

    def test_a_job_held_by_a_deleted_schedule_is_resumed_with_a_log_line(self, jm):
        from media_preview_generator.web.scheduler import execute_schedule_stop, run_markers_check_servers_daily

        job = self._check_servers_job(jm, "deleted-schedule")
        execute_schedule_stop("deleted-schedule")
        assert jm.get_job(job.id).paused

        run_markers_check_servers_daily()

        assert jm.get_job(job.id).paused is False
        assert "paused_by_schedule" not in jm.get_job(job.id).config
        assert [line for line in jm.get_logs(job.id) if "its schedule 'deleted-schedule' no longer resumes it" in line]
        jm.run.assert_called_once_with()

    def test_a_job_held_by_a_schedule_that_will_resume_it_stays_paused(self, scheduler_manager, jm):
        from media_preview_generator.web.scheduler import execute_schedule_stop, run_markers_check_servers_daily

        schedule = scheduler_manager.create_schedule(
            name="x", cron_expression="0 3 * * *", stop_time="06:00", config={"job_kinds": ["intro_credits"]}
        )
        job = self._check_servers_job(jm, schedule["id"])
        execute_schedule_stop(schedule["id"])

        run_markers_check_servers_daily()

        assert jm.get_job(job.id).paused is True
        assert jm.get_job(job.id).config["paused_by_schedule"] is True

    def test_a_pause_by_hand_on_the_job_of_a_deleted_schedule_is_kept(self, jm):
        from media_preview_generator.web.scheduler import run_markers_check_servers_daily

        job = self._check_servers_job(jm, "deleted-schedule")
        assert jm.request_pause(job.id)

        run_markers_check_servers_daily()

        assert jm.get_job(job.id).paused is True


class TestStartRemovesLeftoverScheduleJobs:
    """A crash between saving schedules.json and dropping the jobstore entries leaves crons for deleted schedules."""

    def test_crons_of_schedules_missing_from_the_file_are_removed_and_the_rest_kept(self, tmp_path):
        from media_preview_generator.web.scheduler import (
            execute_schedule_stop,
            execute_scheduled_job,
            run_markers_check_servers_daily,
        )

        config_dir = str(tmp_path / "config")
        first = ScheduleManager(config_dir=config_dir, run_job_callback=None)
        first.start()
        try:
            kept = first.create_schedule(name="kept", cron_expression="0 3 * * *", stop_time="06:00")
        finally:
            first.stop()
        # The app died after a delete saved schedules.json but before it dropped the jobstore entries (the tests'
        # in-memory jobstore doesn't survive a manager, so the leftovers are queued on the next one).
        second = ScheduleManager(config_dir=config_dir, run_job_callback=None)
        second.scheduler.add_job(execute_scheduled_job, "cron", hour=4, id="gone", args=["gone"])
        second.scheduler.add_job(execute_schedule_stop, "cron", hour=5, id="gone__stop", args=["gone"])
        second.scheduler.add_job(run_markers_check_servers_daily, "cron", hour=1, id="not-a-schedule-cron")
        second.start()
        try:
            jobs = {job.id: job.func for job in second.scheduler.get_jobs()}
        finally:
            second.stop()

        assert jobs == {
            kept["id"]: execute_scheduled_job,
            f"{kept['id']}__stop": execute_schedule_stop,
            "not-a-schedule-cron": run_markers_check_servers_daily,
            "__library_health_nightly": jobs["__library_health_nightly"],
            "__markers_check_servers_daily": run_markers_check_servers_daily,
            "__plex_held_rereads": jobs["__plex_held_rereads"],
        }

    def test_nothing_is_removed_when_schedules_json_failed_to_load(self, tmp_path):
        from media_preview_generator.web.scheduler import execute_scheduled_job

        config_dir = tmp_path / "config"
        config_dir.mkdir()
        (config_dir / "schedules.json").write_text("{not json")
        manager = ScheduleManager(config_dir=str(config_dir), run_job_callback=None)
        manager.scheduler.add_job(execute_scheduled_job, "cron", hour=4, id="existing", args=["existing"])
        manager.start()
        try:
            ids = {job.id for job in manager.scheduler.get_jobs()}
        finally:
            manager.stop()

        assert manager.load_status["status"] != "ok"
        assert "existing" in ids


def test_nothing_is_scheduled_after_a_fresh_start(tmp_path):
    """A new install has no user schedule; the only jobs are the internal ``__`` ones.

    The internal ``__`` jobs (library-health nightly, daily Check servers, held Plex re-reads) are not user schedules.
    """
    manager = ScheduleManager(config_dir=str(tmp_path / "config"), run_job_callback=None)
    manager.start()
    try:
        manager.apply_quiet_hours({})
        assert manager.get_all_schedules() == []
        assert sorted(j.id for j in manager.scheduler.get_jobs()) == [
            "__library_health_nightly",
            "__markers_check_servers_daily",
            "__plex_held_rereads",
        ]
    finally:
        manager.stop()

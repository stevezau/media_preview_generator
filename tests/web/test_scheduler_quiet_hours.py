"""Quiet hours and a schedule's stop time: what they pause and what starts again."""

import json
from unittest.mock import MagicMock, call, patch

import pytest
from loguru import logger

# Imported before any test patches ``web.jobs.get_job_manager``: both bind it at import time, and a first import under
# that patch would keep the fake for every later test in the worker.
from media_preview_generator.markers import reconcile, triggers

# ========================================================================
# Per-schedule stop_time
# ========================================================================


class TestScheduleStopTime:
    """Optional stop_time pauses jobs at a daily time-of-day."""

    def test_create_with_stop_time_registers_stop_cron(self, scheduler_manager):
        """create_schedule with stop_time MUST register both the start and
        the {id}__stop APScheduler jobs so the daily pause actually fires."""
        schedule = scheduler_manager.create_schedule(
            name="Overnight",
            library_id="1",
            library_name="Movies",
            cron_expression="0 1 * * *",
            stop_time="06:00",
        )
        sid = schedule["id"]
        assert schedule["stop_time"] == "06:00"

        all_ids = {j.id for j in scheduler_manager.scheduler.get_jobs()}
        assert sid in all_ids
        assert f"{sid}__stop" in all_ids

    def test_create_without_stop_time_only_registers_start_cron(self, scheduler_manager):
        schedule = scheduler_manager.create_schedule(
            name="Plain",
            library_id="1",
            library_name="Movies",
            cron_expression="0 1 * * *",
        )
        sid = schedule["id"]
        all_ids = {j.id for j in scheduler_manager.scheduler.get_jobs()}
        assert sid in all_ids
        assert f"{sid}__stop" not in all_ids
        assert schedule.get("stop_time", "") == ""

    def test_update_clearing_stop_time_removes_stop_cron(self, scheduler_manager):
        schedule = scheduler_manager.create_schedule(
            name="Overnight",
            library_id="1",
            library_name="Movies",
            cron_expression="0 1 * * *",
            stop_time="06:00",
        )
        sid = schedule["id"]
        assert f"{sid}__stop" in {j.id for j in scheduler_manager.scheduler.get_jobs()}

        scheduler_manager.update_schedule(schedule_id=sid, stop_time="")
        ids_after = {j.id for j in scheduler_manager.scheduler.get_jobs()}
        assert f"{sid}__stop" not in ids_after
        assert scheduler_manager.get_schedule(sid)["stop_time"] == ""

    def test_update_setting_stop_time_adds_stop_cron(self, scheduler_manager):
        schedule = scheduler_manager.create_schedule(
            name="Overnight",
            library_id="1",
            library_name="Movies",
            cron_expression="0 1 * * *",
        )
        sid = schedule["id"]
        scheduler_manager.update_schedule(schedule_id=sid, stop_time="06:00")
        all_ids = {j.id for j in scheduler_manager.scheduler.get_jobs()}
        assert f"{sid}__stop" in all_ids
        assert scheduler_manager.get_schedule(sid)["stop_time"] == "06:00"

    def test_delete_removes_stop_cron(self, scheduler_manager):
        schedule = scheduler_manager.create_schedule(
            name="Overnight",
            library_id="1",
            library_name="Movies",
            cron_expression="0 1 * * *",
            stop_time="06:00",
        )
        sid = schedule["id"]
        scheduler_manager.delete_schedule(sid)
        ids_after = {j.id for j in scheduler_manager.scheduler.get_jobs()}
        assert sid not in ids_after
        assert f"{sid}__stop" not in ids_after

    def test_interval_trigger_silently_drops_stop_time(self, scheduler_manager):
        """stop_time is meaningless for interval triggers (every X minutes
        has no time-of-day to stop at). create_schedule clears it
        automatically rather than rejecting the request."""
        schedule = scheduler_manager.create_schedule(
            name="Periodic",
            library_id="1",
            library_name="Movies",
            interval_minutes=30,
            stop_time="06:00",
        )
        assert schedule.get("stop_time", "") == ""
        sid = schedule["id"]
        assert f"{sid}__stop" not in {j.id for j in scheduler_manager.scheduler.get_jobs()}

    def test_invalid_stop_time_raises(self, scheduler_manager):
        with pytest.raises(ValueError):
            scheduler_manager.create_schedule(
                name="Bad",
                library_id="1",
                library_name="Movies",
                cron_expression="0 1 * * *",
                stop_time="25:99",
            )

    def test_a_stop_time_typed_without_leading_zeros_is_saved_padded(self, scheduler_manager):
        created = scheduler_manager.create_schedule(name="Night", cron_expression="0 1 * * *", stop_time="6:5")
        assert created["stop_time"] == "06:05"

        updated = scheduler_manager.update_schedule(created["id"], stop_time="7:00")

        assert updated["stop_time"] == "07:00"

    @pytest.mark.parametrize(("saved", "parsed"), [("06:00", (6, 0)), ("6:00", (6, 0)), ("24:00", None), ("", None)])
    def test_a_saved_stop_time_is_read_leniently(self, saved, parsed):
        from media_preview_generator.web.scheduler import _saved_stop_hm

        assert _saved_stop_hm({"stop_time": saved}) == parsed


class TestQuietHours:
    """Global queue pause/resume schedule."""

    def test_apply_quiet_hours_enabled_registers_only_the_recheck_job(self, scheduler_manager):
        scheduler_manager.apply_quiet_hours({"enabled": True, "start": "08:00", "end": "01:00"})
        ids = {j.id for j in scheduler_manager.scheduler.get_jobs() if j.id.startswith("__qh_")}
        assert ids == {"__qh_recheck"}

    @pytest.mark.parametrize("name", ["_quiet_hours_pause", "_quiet_hours_resume"])
    def test_jobs_stored_by_older_releases_still_resolve_and_recompute(self, name):
        from media_preview_generator.web import scheduler

        with patch.object(scheduler, "_quiet_hours_recompute_and_apply") as recompute:
            getattr(scheduler, name)()
        recompute.assert_called_once_with()

    @pytest.mark.parametrize("old_id", ["__quiet_hours_pause", "__quiet_hours_resume", "__qh_pause_0", "__qh_resume_0"])
    def test_apply_quiet_hours_removes_the_jobs_older_releases_stored(self, scheduler_manager, old_id):
        scheduler_manager.scheduler.add_job(print, "cron", hour=4, id=old_id)

        scheduler_manager.apply_quiet_hours({"enabled": True, "start": "08:00", "end": "01:00"})

        ids = {j.id for j in scheduler_manager.scheduler.get_jobs() if j.id.startswith(("__qh_", "__quiet_hours"))}
        assert ids == {"__qh_recheck"}

    def test_apply_quiet_hours_disabled_removes_the_recheck(self, scheduler_manager):
        scheduler_manager.apply_quiet_hours({"enabled": True, "start": "08:00", "end": "01:00"})
        scheduler_manager.apply_quiet_hours({"enabled": False, "start": "08:00", "end": "01:00"})

        assert scheduler_manager.scheduler.get_job("__qh_recheck") is None

    def test_apply_quiet_hours_with_only_malformed_times_registers_nothing(self, scheduler_manager):
        scheduler_manager.apply_quiet_hours({"enabled": True, "start": "25:00", "end": "01:00"})

        assert scheduler_manager.scheduler.get_job("__qh_recheck") is None

    def test_execute_scheduled_job_skipped_when_processing_paused(self, scheduler_manager, monkeypatch):
        """When the global queue is paused (manual or quiet hours),
        a scheduled trigger MUST NOT spawn a new Job. Otherwise an
        every-15-min recently_added schedule would balloon the queue."""
        from media_preview_generator.web import scheduler as sched_mod

        called = []
        scheduler_manager.set_run_job_callback(lambda **kw: called.append(kw))

        schedule = scheduler_manager.create_schedule(
            name="GatedSchedule",
            library_id="1",
            library_name="Movies",
            cron_expression="0 2 * * *",
        )
        # Stub settings_manager.processing_paused = True
        fake_sm = MagicMock()
        fake_sm.processing_paused = True
        monkeypatch.setattr(
            "media_preview_generator.web.settings_manager.get_settings_manager",
            lambda: fake_sm,
        )
        sched_mod.execute_scheduled_job(
            schedule["id"],
            ["1"],
            "Movies",
            {},
            None,
            None,
        )
        assert called == [], "callback fired despite processing_paused=True"

    def test_run_now_bypasses_the_pause_gate(self, scheduler_manager, monkeypatch):
        called = []
        scheduler_manager.set_run_job_callback(lambda **kw: called.append(kw))
        schedule = scheduler_manager.create_schedule(
            name="Manual", library_id="1", library_name="Movies", cron_expression="0 2 * * *"
        )
        fake_sm = MagicMock()
        fake_sm.processing_paused = True
        monkeypatch.setattr(
            "media_preview_generator.web.settings_manager.get_settings_manager",
            lambda: fake_sm,
        )

        assert scheduler_manager.run_now(schedule["id"]) is True
        assert called, "Run now did nothing while processing was paused"


class TestQuietHoursMultiWindow:
    """Multi-window Quiet Hours with per-window day-of-week filter."""

    def test_normalise_legacy_single_window_form(self):
        from media_preview_generator.web.scheduler import normalise_quiet_hours

        out = normalise_quiet_hours({"enabled": True, "start": "08:00", "end": "01:00"})
        assert out["enabled"] is True
        assert len(out["windows"]) == 2
        assert out["windows"][0]["start"] == "00:00"
        assert out["windows"][0]["end"] == "01:00"
        assert out["windows"][1]["start"] == "08:00"
        assert out["windows"][1]["end"] == "00:00"
        # Legacy form has no day filter — should default to all 7 days.
        assert set(out["windows"][0]["days"]) == {"mon", "tue", "wed", "thu", "fri", "sat", "sun"}

    def test_normalise_splits_a_legacy_overnight_window_at_midnight_and_keeps_a_daytime_one(self):
        from media_preview_generator.web.scheduler import normalise_quiet_hours

        weekdays = ["mon", "tue", "wed", "thu", "fri"]
        raw = {
            "enabled": True,
            "windows": [
                {"start": "08:00", "end": "17:00", "days": weekdays},
                {"start": "22:00", "end": "06:00", "days": ["sat", "sun"]},
            ],
        }
        out = normalise_quiet_hours(raw)
        assert out["windows"] == [
            {"start": "08:00", "end": "17:00", "days": weekdays},
            {"start": "00:00", "end": "06:00", "days": ["sat", "sun"]},
            {"start": "22:00", "end": "00:00", "days": ["sat", "sun"]},
        ]

    def test_normalise_strips_unknown_day_names(self):
        from media_preview_generator.web.scheduler import normalise_quiet_hours

        raw = {"enabled": True, "windows": [{"start": "08:00", "end": "17:00", "days": ["mon", "BOGUS", "fri"]}]}
        out = normalise_quiet_hours(raw)
        assert out["windows"][0]["days"] == ["mon", "fri"]

    def test_normalise_empty_days_list_falls_back_to_all_seven(self):
        from media_preview_generator.web.scheduler import normalise_quiet_hours

        out = normalise_quiet_hours({"enabled": True, "windows": [{"start": "08:00", "end": "17:00", "days": []}]})
        assert len(out["windows"][0]["days"]) == 7

    def test_normalise_handles_none_input(self):
        from media_preview_generator.web.scheduler import normalise_quiet_hours

        out = normalise_quiet_hours(None)
        assert out == {"enabled": False, "windows": [], "day_basis": "start"}

    def test_is_now_in_any_quiet_window_respects_day_of_week(self):
        from datetime import datetime as _dt

        from media_preview_generator.web.scheduler import is_now_in_any_quiet_window

        qh = {"enabled": True, "windows": [{"start": "08:00", "end": "17:00", "days": ["mon"]}]}
        # 2026-05-04 is a Monday, 2026-05-05 a Tuesday.
        mon_inside = _dt(2026, 5, 4, 12, 0)
        tue_inside_clock = _dt(2026, 5, 5, 12, 0)
        assert is_now_in_any_quiet_window(qh, mon_inside) is True
        assert is_now_in_any_quiet_window(qh, tue_inside_clock) is False

    def test_is_now_in_any_quiet_window_two_windows_either_active(self):
        from datetime import datetime as _dt

        from media_preview_generator.web.scheduler import is_now_in_any_quiet_window

        qh = {
            "enabled": True,
            "windows": [
                # Weekday daytime
                {"start": "08:00", "end": "17:00", "days": ["mon", "tue", "wed", "thu", "fri"]},
                # Weekend overnight (cross-midnight)
                {"start": "22:00", "end": "06:00", "days": ["sat", "sun"]},
            ],
        }
        # 2026-05-04 Mon 12:00 → first window active
        assert is_now_in_any_quiet_window(qh, _dt(2026, 5, 4, 12, 0)) is True
        # 2026-05-09 Sat 02:00 → second window active (cross-midnight)
        assert is_now_in_any_quiet_window(qh, _dt(2026, 5, 9, 2, 0)) is True
        # 2026-05-04 Mon 22:00 → no active window (weekday-night not covered)
        assert is_now_in_any_quiet_window(qh, _dt(2026, 5, 4, 22, 0)) is False

    def test_is_now_in_any_quiet_window_disabled_returns_false(self):
        from datetime import datetime as _dt

        from media_preview_generator.web.scheduler import is_now_in_any_quiet_window

        qh = {
            "enabled": False,
            "windows": [{"start": "08:00", "end": "17:00", "days": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]}],
        }
        assert is_now_in_any_quiet_window(qh, _dt(2026, 5, 4, 12, 0)) is False

    def test_apply_quiet_hours_reapply_leaves_a_single_recheck_job(self, scheduler_manager):
        for end in ("10:00", "11:00"):
            scheduler_manager.apply_quiet_hours(
                {"enabled": True, "windows": [{"start": "08:00", "end": end, "days": ["mon"]}]}
            )
        qh_ids = [j.id for j in scheduler_manager.scheduler.get_jobs() if j.id.startswith("__qh_")]
        assert qh_ids == ["__qh_recheck"]


class TestExecuteScheduleStop:
    """The stop handler pauses the right jobs and ignores others."""

    def test_pauses_only_jobs_from_this_schedule(self, scheduler_manager, monkeypatch):
        from media_preview_generator.web import scheduler as sched_mod
        from media_preview_generator.web.job_models import JobStatus

        # Build a fake JobManager whose get_all_jobs returns three jobs:
        # one running from this schedule, one running from a sibling
        # schedule, one already paused by hand. Both of this schedule's jobs
        # are held; the hand-paused one so that its hold survives a resume.
        sid = "sched-A"
        other_sid = "sched-B"

        target_job = MagicMock(
            id="job-1",
            parent_schedule_id=sid,
            status=JobStatus.RUNNING,
            paused=False,
        )
        sibling_job = MagicMock(
            id="job-2",
            parent_schedule_id=other_sid,
            status=JobStatus.RUNNING,
            paused=False,
        )
        already_paused = MagicMock(
            id="job-3",
            parent_schedule_id=sid,
            status=JobStatus.RUNNING,
            paused=True,
        )

        fake_jm = MagicMock()
        fake_jm.get_all_jobs.return_value = [target_job, sibling_job, already_paused]
        fake_jm.request_pause.return_value = True
        monkeypatch.setattr(
            "media_preview_generator.web.jobs.get_job_manager",
            lambda: fake_jm,
        )
        scheduler_manager._schedules[sid] = {"id": sid, "name": "Overnight", "stop_time": "06:00"}
        monkeypatch.setattr(sched_mod, "schedule_manager", scheduler_manager)

        sched_mod.execute_schedule_stop(sid)

        assert fake_jm.request_pause.call_args_list == [
            call("job-1", by_schedule=True),
            call("job-3", by_schedule=True),
        ]


class TestPausedIntroCreditsJobsAfterAScheduleChanges:
    """Jobs a schedule's stop time paused, by hand, or not at all, after the schedule switches mode or is deleted.

    Real JobManager and ScheduleManager.
    """

    FIND = {"job_kinds": ["intro_credits"], "job_type": "full_library"}

    @pytest.fixture
    def jm(self, scheduler_manager, tmp_path, monkeypatch):
        from media_preview_generator.web.jobs import JobManager

        jm = JobManager(config_dir=str(tmp_path / "jobs"))
        monkeypatch.setattr("media_preview_generator.web.jobs.get_job_manager", lambda: jm)
        monkeypatch.setattr(reconcile, "get_job_manager", lambda: jm)
        monkeypatch.setattr(triggers, "get_job_manager", lambda: jm)
        monkeypatch.setattr(triggers, "start_intro_credits_job_async", lambda job_id: None)
        monkeypatch.setattr(triggers, "markers_enabled_anywhere", lambda: True)
        sm = MagicMock(processing_paused=False)
        sm.get.side_effect = lambda key, default=None: default
        monkeypatch.setattr("media_preview_generator.web.settings_manager.get_settings_manager", lambda: sm)
        return jm

    @staticmethod
    def _tick(schedule_id, config):
        from media_preview_generator.web.scheduler import execute_scheduled_job

        execute_scheduled_job(schedule_id, [], "All", dict(config), None, None)

    @staticmethod
    def _paused_by_stop_time(jm, schedule_id, job_id):
        from media_preview_generator.web.scheduler import execute_schedule_stop

        jm.start_job(job_id)
        execute_schedule_stop(schedule_id)
        assert jm.get_job(job_id).paused and jm.get_job(job_id).config["paused_by_schedule"] is True

    @staticmethod
    def _live(jm):
        return [job for job in jm.get_all_jobs() if job.status.value in ("pending", "running")]

    def _schedule(self, scheduler_manager, config):
        return scheduler_manager.create_schedule(
            name="nightly", cron_expression="0 2 * * *", config=dict(config), stop_time="06:00"
        )

    @pytest.mark.parametrize("trigger", ["start-tick", "run-now"])
    @pytest.mark.parametrize("pause", ["stop-time", "by-hand", "stop-time-then-by-hand"])
    def test_only_a_stop_time_pause_is_resumed_by_a_start_tick_or_run_now(self, scheduler_manager, jm, trigger, pause):
        config = self.FIND
        schedule = self._schedule(scheduler_manager, config)
        self._tick(schedule["id"], config)
        (job,) = jm.get_all_jobs()
        if pause == "by-hand":
            jm.start_job(job.id)
            assert jm.request_pause(job.id)  # POST /api/jobs/<id>/pause
        else:
            self._paused_by_stop_time(jm, schedule["id"], job.id)
            if pause == "stop-time-then-by-hand":
                assert jm.request_pause(job.id)

        if trigger == "run-now":
            assert scheduler_manager.run_now(schedule["id"]) is True
        else:
            self._tick(schedule["id"], config)

        resumed = pause == "stop-time"
        assert jm.get_job(job.id).paused is not resumed
        assert jm.get_job(job.id).config.get("paused_by_schedule", False) is False
        # Either way the job is still this mode's unfinished job, so no second one is queued beside it.
        assert [j.id for j in self._live(jm)] == [job.id]
        resume_lines = [line for line in jm.get_logs(job.id) if "Resumed by schedule" in line]
        assert len(resume_lines) == int(resumed)

    def test_pause_causes_are_independent_and_each_resume_clears_only_its_owner(self, jm):
        job = jm.create_job(library_name="x", config={"libraries": []}, kind="intro_credits")
        jm.start_job(job.id)
        last_active_at = job.config["last_active_at"]
        assert jm.request_pause(job.id, by_schedule=True)
        assert jm.request_pause(job.id)
        assert job.config["pause_reasons"] == ["manual", "schedule"]
        assert jm.request_resume(job.id)
        assert job.paused and job.config["pause_reasons"] == ["schedule"]
        assert jm.request_resume(job.id, only_paused_by_schedule=True)
        assert job.config == {"libraries": [], "last_active_at": last_active_at} and not job.paused

    @pytest.mark.parametrize("ending", ["completed", "cancelled"])
    def test_the_pause_record_goes_when_a_job_paused_by_its_stop_time_ends(self, scheduler_manager, jm, ending):
        from media_preview_generator.web.jobs import JobManager

        schedule = self._schedule(scheduler_manager, self.FIND)
        self._tick(schedule["id"], self.FIND)
        (job,) = jm.get_all_jobs()
        self._paused_by_stop_time(jm, schedule["id"], job.id)

        # The last items finish while it is paused, or the user cancels it.
        jm.complete_job(job.id) if ending == "completed" else jm.cancel_job(job.id)

        assert "paused_by_schedule" not in jm.get_job(job.id).config
        assert "paused_by_schedule" not in JobManager(config_dir=jm.config_dir).get_job(job.id).config

    def test_a_pause_by_hand_between_the_stop_times_check_and_its_pause_stays_a_pause_by_hand(
        self, scheduler_manager, jm, monkeypatch
    ):
        import copy

        from media_preview_generator.web.scheduler import execute_schedule_stop

        schedule = self._schedule(scheduler_manager, self.FIND)
        self._tick(schedule["id"], self.FIND)
        (job,) = jm.get_all_jobs()
        jm.start_job(job.id)
        listed = jm.get_all_jobs

        def listed_then_paused_by_hand():
            snapshot = [copy.copy(j) for j in listed()]  # what the stop time saw: running, not paused
            assert jm.request_pause(job.id)  # POST /api/jobs/<id>/pause lands just after
            return snapshot

        monkeypatch.setattr(jm, "get_all_jobs", listed_then_paused_by_hand)
        execute_schedule_stop(schedule["id"])
        monkeypatch.setattr(jm, "get_all_jobs", listed)
        assert jm.get_job(job.id).paused and jm.get_job(job.id).config["pause_reasons"] == ["manual", "schedule"]

        self._tick(schedule["id"], self.FIND)
        assert jm.get_job(job.id).paused  # the start tick doesn't resume a pause by hand

    def test_a_pause_by_hand_between_the_start_ticks_check_and_its_resume_is_kept(
        self, scheduler_manager, jm, monkeypatch
    ):
        import copy

        schedule = self._schedule(scheduler_manager, self.FIND)
        self._tick(schedule["id"], self.FIND)
        (job,) = jm.get_all_jobs()
        self._paused_by_stop_time(jm, schedule["id"], job.id)
        listed = jm.get_all_jobs

        def listed_then_paused_by_hand():
            snapshot = [copy.deepcopy(j) for j in listed()]  # what the tick saw: paused by its stop time
            assert jm.request_pause(job.id)  # the user pauses it again by hand just after
            return snapshot

        monkeypatch.setattr(jm, "get_all_jobs", listed_then_paused_by_hand)
        self._tick(schedule["id"], self.FIND)

        assert jm.get_job(job.id).paused
        assert not [line for line in jm.get_logs(job.id) if "Resumed by schedule" in line]

    def test_two_start_ticks_at_once_queue_one_find_markers_job(self, scheduler_manager, jm, monkeypatch):
        import threading

        schedule = self._schedule(scheduler_manager, self.FIND)
        entered, go = threading.Event(), threading.Event()
        real_create = triggers.create_intro_credits_job

        def slow_create(**kwargs):
            entered.set()
            go.wait(5)
            return real_create(**kwargs)

        monkeypatch.setattr(triggers, "create_intro_credits_job", slow_create)
        first = threading.Thread(target=self._tick, args=(schedule["id"], self.FIND))
        second = threading.Thread(target=self._tick, args=(schedule["id"], self.FIND))  # Run now beside the cron tick
        first.start()
        assert entered.wait(5)
        second.start()
        second.join(0.5)  # without serialising, the second tick is inside create by now
        go.set()
        first.join(5)
        second.join(5)

        assert len(jm.get_all_jobs()) == 1

    PREVIEWS = {"job_kinds": ["previews"], "job_type": "full_library"}
    RECENTLY_ADDED = {"job_kinds": ["previews"], "job_type": "recently_added"}
    BOTH = {"job_kinds": ["previews", "intro_credits"], "job_type": "full_library"}

    @pytest.mark.parametrize(
        ("before", "after", "warned"),
        [
            ("FIND", "PREVIEWS", True),
            ("FIND", "RECENTLY_ADDED", True),
            ("FIND", "BOTH", False),  # a tick that still runs Intro & Credits resumes its paused job
            ("PREVIEWS", "BOTH", False),
            ("FIND", "FIND", False),
            ("PREVIEWS", "FIND", True),
            ("PREVIEWS", "RECENTLY_ADDED", True),
            ("PREVIEWS", "PREVIEWS", False),
            # Recently Added resumes nothing either way; the job left paused is a preview job, like PREVIEWS' rows.
            ("RECENTLY_ADDED", "PREVIEWS", False),
        ],
    )
    def test_a_schedule_switched_to_jobs_that_dont_resume_its_stop_paused_job_says_so(
        self, scheduler_manager, jm, before, after, warned
    ):
        before_cfg, after_cfg = getattr(self, before), getattr(self, after)
        schedule = self._schedule(scheduler_manager, before_cfg)
        kind = "intro_credits" if before_cfg["job_kinds"] == ["intro_credits"] else "previews"
        job = jm.create_job(library_name="nightly run", kind=kind, parent_schedule_id=schedule["id"], config={})
        self._paused_by_stop_time(jm, schedule["id"], job.id)
        warnings: list[str] = []
        handler = logger.add(warnings.append, level="WARNING", format="{message}")
        try:
            scheduler_manager.update_schedule(schedule["id"], config=dict(after_cfg))
        finally:
            logger.remove(handler)

        expected = [
            f"Schedule 'nightly' ({schedule['id']}) no longer runs the kind of job its stop time paused: job "
            f"{job.id[:8]} ({job.library_name}) stays paused, and no later start tick of this schedule will resume it. "
            "Resume or cancel it on the dashboard."
        ]
        assert [w.strip() for w in warnings] == (expected if warned else [])
        assert jm.get_job(job.id).paused

    def test_deleting_a_schedule_names_its_paused_job_and_leaves_it_paused(self, scheduler_manager, jm):
        schedule = self._schedule(scheduler_manager, self.FIND)
        self._tick(schedule["id"], self.FIND)
        (check,) = jm.get_all_jobs()
        self._paused_by_stop_time(jm, schedule["id"], check.id)
        other = jm.create_job(library_name="done", config={"libraries": []}, parent_schedule_id=schedule["id"],
                              kind="intro_credits")  # fmt: skip
        jm.start_job(other.id)
        jm.complete_job(other.id)
        warnings: list[str] = []
        handler = logger.add(warnings.append, level="WARNING", format="{message}")
        try:
            assert scheduler_manager.delete_schedule(schedule["id"]) is True
        finally:
            logger.remove(handler)

        assert [w.strip() for w in warnings] == [
            f"Schedule 'nightly' ({schedule['id']}) was deleted while its job {check.id[:8]} "
            "(Intro & Credits: All) is paused; no later start tick of this schedule will resume it. Resume "
            "or cancel it on the dashboard."
        ]
        assert jm.get_job(check.id).paused and jm.get_job(check.id).status.value == "running"

    @staticmethod
    def _retry_chain(jm, schedule_id, *, running):
        """A scheduled scan whose own run is done, with its retry counting down or running."""
        head = jm.create_job(
            library_name="nightly run",
            parent_schedule_id=schedule_id,
            config={"is_retry_chain": True, "last_outcome": "running" if running else "scheduled"},
        )
        jm.start_job(head.id)
        retry = jm.create_job(library_name="nightly run", config={"is_retry": True, "parent_job_id": head.id})
        if running:
            jm.start_job(retry.id)
        return head, retry

    @pytest.mark.parametrize("running", [False, True], ids=["counting-down", "running"])
    def test_the_stop_time_holds_a_retry_and_the_next_start_resumes_it_and_still_scans(
        self, scheduler_manager, jm, monkeypatch, running
    ):
        from media_preview_generator.web.scheduler import execute_schedule_stop

        start = MagicMock()
        monkeypatch.setattr("media_preview_generator.jobs.start.start_job_async", start)
        scheduler_manager.run_job_callback = MagicMock()
        schedule = self._schedule(scheduler_manager, self.PREVIEWS)
        head, retry = self._retry_chain(jm, schedule["id"], running=running)

        execute_schedule_stop(schedule["id"])
        assert jm.get_job(retry.id).config["pause_reasons"] == ["schedule"]
        assert not jm.get_job(head.id).paused

        self._tick(schedule["id"], self.PREVIEWS)

        assert not jm.get_job(retry.id).paused
        assert [c.args[0] for c in start.call_args_list] == ([] if running else [retry.id])
        scheduler_manager.run_job_callback.assert_called_once()

    @pytest.mark.parametrize("change", ["delete", "turn-off", "other-kinds"])
    def test_a_held_retry_is_let_go_when_its_schedule_stops_resuming_it(self, scheduler_manager, jm, change):
        """A retry has no row to resume it from, so nothing else could."""
        from media_preview_generator.web.scheduler import execute_schedule_stop

        schedule = self._schedule(scheduler_manager, self.PREVIEWS)
        _head, retry = self._retry_chain(jm, schedule["id"], running=True)
        execute_schedule_stop(schedule["id"])
        assert jm.get_job(retry.id).paused

        if change == "delete":
            scheduler_manager.delete_schedule(schedule["id"])
        elif change == "turn-off":
            scheduler_manager.disable_schedule(schedule["id"])
        else:
            scheduler_manager.update_schedule(schedule["id"], config=dict(self.FIND))

        assert not jm.get_job(retry.id).paused

    def test_turning_a_schedule_off_names_the_job_its_stop_time_paused(self, scheduler_manager, jm):
        schedule = self._schedule(scheduler_manager, self.FIND)
        self._tick(schedule["id"], self.FIND)
        (job,) = jm.get_all_jobs()
        self._paused_by_stop_time(jm, schedule["id"], job.id)
        warnings: list[str] = []
        handler = logger.add(warnings.append, level="WARNING", format="{message}")
        try:
            scheduler_manager.disable_schedule(schedule["id"])
        finally:
            logger.remove(handler)

        assert [w.strip() for w in warnings] == [
            f"Schedule 'nightly' ({schedule['id']}) was turned off while its job {job.id[:8]} ({job.library_name}) "
            "is paused by its stop time; it stays paused while the schedule is off. Resume or cancel it on the "
            "dashboard."
        ]
        assert jm.get_job(job.id).paused


class TestQuietHoursRecomputeDrainsPending:
    """A quiet-hours window ending must START the pending backlog, not just
    flip the flag — otherwise jobs revived PENDING-while-paused at boot (pause
    survives restarts now) sit forever when the window closes."""

    def _run(self, in_window: bool, currently_paused: bool):
        from media_preview_generator.web import scheduler as sched

        sm = MagicMock()
        sm.processing_paused = currently_paused
        sm.get.return_value = {"enabled": True, "windows": []}

        def set_reason(reason, value):
            assert reason == "quiet_hours"
            changed = sm.processing_paused != value
            sm.processing_paused = value
            return changed

        sm.set_processing_pause_reason.side_effect = set_reason
        jm = MagicMock()
        with (
            patch.object(sched, "is_now_in_any_quiet_window", return_value=in_window),
            patch("media_preview_generator.web.settings_manager.get_settings_manager", return_value=sm),
            patch("media_preview_generator.web.jobs.get_job_manager", return_value=jm),
            patch("media_preview_generator.jobs.start.start_pending_jobs") as mock_drain,
        ):
            sched._quiet_hours_recompute_and_apply()
        return sm, mock_drain, jm

    def test_window_end_resumes_and_drains_pending(self):
        sm, mock_drain, jm = self._run(in_window=False, currently_paused=True)
        assert sm.processing_paused is False, "window end clears the pause"
        jm.emit_processing_paused_changed.assert_called_once_with(False)
        mock_drain.assert_called_once_with()

    def test_window_start_pauses_without_draining(self):
        sm, mock_drain, jm = self._run(in_window=True, currently_paused=False)
        assert sm.processing_paused is True, "window start sets the pause"
        jm.emit_processing_paused_changed.assert_called_once_with(True)
        mock_drain.assert_not_called()


class TestStopTimeSavedWithoutItsZero:
    """A stop time on disk such as "6:00" keeps working, and is shown so the edit window can hold it."""

    def test_it_is_padded_at_load_and_keeps_its_stop_cron(self, tmp_path):
        from media_preview_generator.web.scheduler import ScheduleManager

        record = {"name": "n", "enabled": True, "trigger_type": "cron", "trigger_value": "0 1 * * *"}
        (tmp_path / "schedules.json").write_text(json.dumps({"schedules": {"s1": {**record, "stop_time": "6:00"}}}))

        manager = ScheduleManager(config_dir=str(tmp_path))
        try:
            manager.start()

            assert manager.get_schedule("s1")["stop_time"] == "06:00"
            assert manager.scheduler.get_job("s1__stop") is not None
            assert json.loads((tmp_path / "schedules.json").read_text())["schedules"]["s1"]["stop_time"] == "06:00"
        finally:
            manager.stop()


def test_a_pause_schedule_ending_logs_resumed_once(loguru_caplog):
    from media_preview_generator.web import scheduler

    settings = MagicMock()
    settings.get.return_value = {}
    settings.processing_paused = False
    settings.set_processing_pause_reason.return_value = True
    with (
        patch("media_preview_generator.web.settings_manager.get_settings_manager", return_value=settings),
        patch("media_preview_generator.web.jobs.get_job_manager"),
        patch("media_preview_generator.jobs.start.start_pending_jobs") as start,
    ):
        scheduler._quiet_hours_recompute_and_apply()

    start.assert_called_once()
    assert "resumed" not in loguru_caplog.text

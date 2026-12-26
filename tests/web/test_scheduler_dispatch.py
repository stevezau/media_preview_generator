"""Which jobs a schedule's tick creates, for each job type and library pick."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

# Imported before any test patches ``web.jobs.get_job_manager``: both bind it at import time, and a first import under
# that patch would keep the fake for every later test in the worker.
from media_preview_generator.markers import triggers
from tests.helpers.scheduler_setup import _logged_errors

# ========================================================================
# Scheduled job dispatch (full_library vs recently_added)
# ========================================================================


class TestExecuteScheduledJobDispatch:
    """Verify that execute_scheduled_job branches correctly on config.job_type."""

    def test_dispatches_full_library_by_default(self, scheduler_manager):
        """A schedule with no job_type in config goes through run_job_callback."""
        from media_preview_generator.web.scheduler import execute_scheduled_job

        mock_callback = MagicMock()
        scheduler_manager.set_run_job_callback(mock_callback)

        schedule = scheduler_manager.create_schedule(
            name="Test",
            library_id="123",
            library_name="Movies",
            cron_expression="0 2 * * *",
        )

        execute_scheduled_job(
            schedule["id"],
            library_id="123",
            library_name="Movies",
            config={},
        )

        mock_callback.assert_called_once()
        kwargs = mock_callback.call_args.kwargs
        assert kwargs["library_id"] == "123"
        assert kwargs["library_name"] == "Movies"
        # ``parent_schedule_id`` MUST be forwarded
        # so the schedule's stop_time can cancel its dispatched job. Without
        # this, the job runs unkillable past stop_time.
        assert kwargs.get("parent_schedule_id") == schedule["id"], (
            f"parent_schedule_id missing — schedule's stop_time can't cancel this job. kwargs={kwargs!r}"
        )
        # Issue #285: ABSENCE is the contract. An unpinned full-library scan
        # must let run_scheduled_job fall back to PRIORITY_NORMAL — it must
        # NOT inherit the global incoming-priority setting the way a
        # Recently Added sweep does. Forwarding a value here (even None)
        # would eventually put full scans on the reserved High slot and
        # cancel out the reservation the whole feature depends on.
        assert "priority" not in kwargs, (
            f"unpinned full_library schedules must not forward a priority at all; kwargs={kwargs!r}"
        )

    @pytest.mark.parametrize("kinds", [["previews"], ["previews", "loudness", "voice"]])
    def test_a_full_library_previews_job_adds_no_job_types_of_its_own(self, scheduler_manager, kinds):
        """The schedule creates every ticked job type itself, so its previews job must queue no follow-ups."""
        from media_preview_generator.web.scheduler import execute_scheduled_job

        mock_callback = MagicMock()
        scheduler_manager.set_run_job_callback(mock_callback)

        with patch("media_preview_generator.web.scheduler._start_scheduled_audio_job", return_value=True):
            execute_scheduled_job("s1", library_ids_or_id=["123"], library_name="Movies", config={"job_kinds": kinds})

        assert mock_callback.call_args.kwargs["config"]["follow_up_kinds"] == []

    def test_dispatches_full_library_with_an_explicit_pin(self, scheduler_manager):
        """A pinned full-library schedule still forwards its priority."""
        from media_preview_generator.web.scheduler import execute_scheduled_job

        mock_callback = MagicMock()
        scheduler_manager.set_run_job_callback(mock_callback)

        schedule = scheduler_manager.create_schedule(
            name="Pinned scan",
            library_id="123",
            library_name="Movies",
            cron_expression="0 2 * * *",
            priority=3,
        )

        execute_scheduled_job(
            schedule["id"],
            library_id="123",
            library_name="Movies",
            config={},
            priority=3,
        )

        assert mock_callback.call_args.kwargs["priority"] == 3

    def test_recently_added_tick_starts_one_gated_scan_job(self, scheduler_manager, monkeypatch):
        """A schedule with job_type='recently_added' dispatches via the
        gated ``start_recently_added_job_async`` helper (works for
        any vendor). The scan is not inline:
        the helper creates a Job row, queues at the JobGate, and runs
        the scan only after admission."""
        from media_preview_generator.web import scheduler as sched_mod

        # The helper itself is covered by tests/web/test_scheduled_recently_added_gated.py;
        # this test is about what the tick hands it.
        mock_helper = MagicMock(return_value="fake-job-id")
        monkeypatch.setattr(
            "media_preview_generator.jobs.recently_added.start_recently_added_job_async",
            mock_helper,
        )

        schedule = scheduler_manager.create_schedule(
            name="Scanner",
            library_id="2",
            library_name="TV",
            interval_minutes=15,
            config={"job_type": "recently_added", "lookback_hours": 2},
            server_id="plex-1",
        )

        sched_mod.execute_scheduled_job(
            schedule["id"],
            library_id="2",
            library_name="TV",
            config={"job_type": "recently_added", "lookback_hours": 2},
            server_id="plex-1",
        )

        mock_helper.assert_called_once_with(
            schedule_id=schedule["id"],
            server_id="plex-1",
            library_ids=["2"],
            lookback_hours=2.0,
            # The Job row's title carries the schedule's library label, so rows can be matched to schedules.
            library_name="Recently added: TV",
            priority=None,
            follow_up_kinds=["intro_credits", "loudness", "voice"],
            make_previews=True,
        )

    def test_dispatches_recently_added_with_no_library_passes_none(self, scheduler_manager, monkeypatch):
        """No library_id = library_ids=None reaches the gated helper."""
        from media_preview_generator.web import scheduler as sched_mod

        mock_helper = MagicMock(return_value="fake-job-id")
        monkeypatch.setattr(
            "media_preview_generator.jobs.recently_added.start_recently_added_job_async",
            mock_helper,
        )

        schedule = scheduler_manager.create_schedule(
            name="Scanner",
            library_id=None,
            library_name="",
            interval_minutes=15,
            config={"job_type": "recently_added", "lookback_hours": 1},
        )

        sched_mod.execute_scheduled_job(
            schedule["id"],
            library_id=None,
            library_name="",
            config={"job_type": "recently_added", "lookback_hours": 1},
        )

        mock_helper.assert_called_once()
        assert mock_helper.call_args.kwargs["library_ids"] is None
        assert mock_helper.call_args.kwargs["lookback_hours"] == 1.0

    @pytest.mark.parametrize(
        ("configured", "used"),
        [("nope", 1.0), (None, 1.0), (0.1, 1.0), (10000, 720.0)],
        ids=["not-a-number", "unset", "below-the-scan-minimum", "above-30-days"],
    )
    def test_recently_added_dispatch_falls_back_and_clamps_the_lookback(
        self, scheduler_manager, monkeypatch, configured, used
    ):
        from media_preview_generator.web import scheduler as sched_mod

        mock_helper = MagicMock(return_value="fake-job-id")
        monkeypatch.setattr(
            "media_preview_generator.jobs.recently_added.start_recently_added_job_async",
            mock_helper,
        )
        config = {"job_type": "recently_added", "lookback_hours": configured}
        schedule = scheduler_manager.create_schedule(name="Scanner", interval_minutes=15, config=config)

        sched_mod.execute_scheduled_job(schedule["id"], library_id=None, library_name="", config=config)

        mock_helper.assert_called_once()
        assert mock_helper.call_args.kwargs["lookback_hours"] == used

    def test_recently_added_dispatch_updates_last_run(self, scheduler_manager, monkeypatch):
        """After dispatching a recently_added scan the schedule's last_run updates."""
        from media_preview_generator.web import scheduler as sched_mod

        monkeypatch.setattr(
            "media_preview_generator.jobs.recently_added.start_recently_added_job_async",
            MagicMock(return_value="fake-job-id"),
        )

        schedule = scheduler_manager.create_schedule(
            name="Scanner",
            interval_minutes=15,
            config={"job_type": "recently_added", "lookback_hours": 1},
        )
        assert schedule["last_run"] is None

        sched_mod.execute_scheduled_job(
            schedule["id"],
            library_id=None,
            library_name="",
            config={"job_type": "recently_added", "lookback_hours": 1},
        )

        updated = scheduler_manager.get_schedule(schedule["id"])
        assert updated["last_run"] is not None


class TestExecuteScheduledIntroCreditsJob:
    """``config.job_type == "intro_credits"`` schedules create Intro & Credits jobs (LOW unless pinned)."""

    @pytest.fixture
    def env(self, scheduler_manager, monkeypatch):
        jobs = []
        fake_jm = MagicMock()
        fake_jm.get_all_jobs.side_effect = lambda: list(jobs)
        fake_jm.request_resume.return_value = True
        monkeypatch.setattr("media_preview_generator.web.jobs.get_job_manager", lambda: fake_jm)
        settings = {"media_servers": []}
        fake_sm = MagicMock(processing_paused=False)
        fake_sm.get.side_effect = lambda key, default=None: settings.get(key, default)
        monkeypatch.setattr("media_preview_generator.web.settings_manager.get_settings_manager", lambda: fake_sm)
        callback = MagicMock()
        scheduler_manager.set_run_job_callback(callback)
        create = MagicMock(return_value=MagicMock(id="ic-1"))
        monkeypatch.setattr(triggers, "create_intro_credits_job", create)
        return {
            "jobs": jobs,
            "jm": fake_jm,
            "settings": settings,
            "sm": fake_sm,
            "callback": callback,
            "create": create,
        }

    def _schedule(self, scheduler_manager, **kwargs):
        return scheduler_manager.create_schedule(
            name="Markers", cron_expression="0 3 * * 0", config={"job_type": "intro_credits"}, **kwargs
        )

    PLEX_1 = {
        "id": "plex-1",
        "type": "plex",
        "enabled": True,
        "markers": {"enabled": True, "plex": {"db_write_confirmed_at": "2026-09-13T00:00:00+00:00"}},
        "libraries": [
            {"id": "1", "name": "TV Shows", "remote_paths": ["/m/tv"]},
            {"id": "2", "name": "Anime", "remote_paths": ["/m/anime"], "enabled": False},
            {"id": "3", "name": "Sports", "remote_paths": ["/m/sports"]},
        ],
    }

    @pytest.mark.parametrize(("priority", "expected"), [(None, 3), (1, 1), (2, 2), ("high", 1)])
    def test_dispatches_intro_credits_job(self, scheduler_manager, env, priority, expected):
        from media_preview_generator.web.scheduler import execute_scheduled_job

        env["settings"]["media_servers"] = [self.PLEX_1]
        schedule = self._schedule(
            scheduler_manager, library_ids=["1", "2"], library_name="TV Shows", server_id="plex-1"
        )
        execute_scheduled_job(schedule["id"], ["1", "2"], "TV Shows", {"job_type": "intro_credits"}, priority, "plex-1")

        env["callback"].assert_not_called()
        env["create"].assert_called_once_with(
            library_name="Intro & Credits: TV Shows",
            priority=expected,
            source="schedule",
            libraries=[{"server_id": "plex-1", "library_id": "1"}, {"server_id": "plex-1", "library_id": "2"}],
            parent_schedule_id=schedule["id"],
            scan_filters={},
            # Pinned like a scheduled preview job for one server: its markers go to that server only.
            server_id="plex-1",
        )
        assert scheduler_manager.get_schedule(schedule["id"])["last_run"] is not None

    def test_user_cron_runs_find_markers_without_forcing_cached_answers(self, scheduler_manager, env):
        schedule = scheduler_manager.create_schedule(
            name="My weekly marker check",
            cron_expression="0 3 * * sun",
            library_ids=["1"],
            library_name="TV Shows",
            server_id="plex-1",
            config={"job_type": "intro_credits"},
        )
        env["settings"]["media_servers"] = [self.PLEX_1]
        tick = scheduler_manager.scheduler.get_job(schedule["id"])
        assert tick is not None
        assert str(tick.trigger) == "cron[month='*', day='*', day_of_week='sun', hour='3', minute='0']"
        env["create"].assert_not_called()

        tick.func(*tick.args, **tick.kwargs)

        env["create"].assert_called_once_with(
            library_name="Intro & Credits: TV Shows",
            priority=3,
            source="schedule",
            libraries=[{"server_id": "plex-1", "library_id": "1"}],
            parent_schedule_id=schedule["id"],
            scan_filters={},
            server_id="plex-1",
        )
        assert scheduler_manager.get_schedule(schedule["id"])["last_run"] is not None

    def test_intro_credits_schedule_without_server_checks_every_enabled_server(self, scheduler_manager, env):
        from media_preview_generator.web.scheduler import execute_scheduled_job

        schedule = self._schedule(scheduler_manager)
        execute_scheduled_job(schedule["id"], None, "", {"job_type": "intro_credits"}, None, None)

        kwargs = env["create"].call_args.kwargs
        assert kwargs["libraries"] == []
        assert kwargs["library_name"] == "Intro & Credits: all libraries"
        assert kwargs["priority"] == 3 and kwargs["parent_schedule_id"] == schedule["id"]
        assert kwargs.get("server_id") is None  # every server with Intro & Credits on

    def test_server_pinned_schedule_without_libraries_takes_that_servers_marker_libraries(self, scheduler_manager, env):
        from media_preview_generator.web.scheduler import execute_scheduled_job

        env["settings"]["media_servers"] = [
            {
                "id": "jf-1",
                "type": "jellyfin",
                "enabled": True,
                "markers": {"enabled": True},
                "libraries": [
                    {"id": "tv", "name": "TV Shows", "remote_paths": ["/m/tv"], "enabled": False},
                    {"id": "sp", "name": "Sports", "remote_paths": ["/m/sp"], "enabled": True},
                ],
            },
            {"id": "jf-2", "type": "jellyfin", "enabled": True, "markers": {"enabled": True}, "libraries": []},
        ]
        schedule = self._schedule(scheduler_manager, server_id="jf-1")
        execute_scheduled_job(schedule["id"], [], "Jellyfin", {"job_type": "intro_credits"}, None, "jf-1")

        assert env["create"].call_args.kwargs["libraries"] == [{"server_id": "jf-1", "library_id": "tv"}]
        assert env["create"].call_args.kwargs["server_id"] == "jf-1"

    @pytest.mark.parametrize(
        "servers",
        [
            [],
            [{"id": "jf-1", "type": "jellyfin", "enabled": True, "markers": {"enabled": False}, "libraries": []}],
            [
                {
                    "id": "jf-1",
                    "type": "jellyfin",
                    "enabled": True,
                    "markers": {"enabled": True},
                    "libraries": [{"id": "sp", "name": "Sports", "remote_paths": ["/m/sp"]}],
                }
            ],
        ],
    )
    def test_server_pinned_schedule_with_nothing_to_check_starts_no_job(self, scheduler_manager, env, servers):
        from media_preview_generator.web.scheduler import execute_scheduled_job

        env["settings"]["media_servers"] = servers
        schedule = self._schedule(scheduler_manager, server_id="jf-1")
        execute_scheduled_job(schedule["id"], None, "", {"job_type": "intro_credits"}, None, "jf-1")

        env["create"].assert_not_called()
        env["callback"].assert_not_called()

    def test_libraries_without_a_server_are_pinned_to_the_server_that_owns_them(self, scheduler_manager, env):
        from media_preview_generator.web.scheduler import execute_scheduled_job

        env["settings"]["media_servers"] = [
            self.PLEX_1,
            {"id": "jf-1", "type": "jellyfin", "enabled": True, "libraries": [{"id": "abc"}]},
        ]
        schedule = self._schedule(scheduler_manager, library_ids=["1", "2"])
        execute_scheduled_job(schedule["id"], ["1", "2"], "TV", {"job_type": "intro_credits"}, None, None)

        assert env["create"].call_args.kwargs["libraries"] == [
            {"server_id": "plex-1", "library_id": "1"},
            {"server_id": "plex-1", "library_id": "2"},
        ]

    def test_schedule_libraries_outside_the_markers_selection_are_left_out(self, scheduler_manager, env):
        from media_preview_generator.web import scheduler as sched_mod

        env["settings"]["media_servers"] = [self.PLEX_1]
        schedule = self._schedule(scheduler_manager, library_ids=["1", "3", "9"], server_id="plex-1")
        with patch.object(sched_mod, "logger") as log:
            sched_mod.execute_scheduled_job(
                schedule["id"], ["1", "3", "9"], "TV", {"job_type": "intro_credits"}, None, "plex-1"
            )

        assert env["create"].call_args.kwargs["libraries"] == [{"server_id": "plex-1", "library_id": "1"}]
        warned = [c.args for c in log.warning.call_args_list]
        assert any("isn't on" in args[0] and ["Sports", "9"] in args for args in warned), warned

    @pytest.mark.parametrize("library_ids", [["3"], ["9"]], ids=["sports", "unknown"])
    def test_schedule_with_no_library_markers_go_to_starts_no_job(self, scheduler_manager, env, library_ids):
        from media_preview_generator.web.scheduler import execute_scheduled_job

        env["settings"]["media_servers"] = [self.PLEX_1]
        schedule = self._schedule(scheduler_manager, library_ids=library_ids, server_id="plex-1")
        execute_scheduled_job(schedule["id"], library_ids, "TV", {"job_type": "intro_credits"}, None, "plex-1")

        env["create"].assert_not_called()
        env["callback"].assert_not_called()
        assert scheduler_manager.get_schedule(schedule["id"])["last_run"] is None

    @pytest.mark.parametrize(
        "servers",
        [
            [],  # unknown id
            [
                {"id": "plex-1", "type": "plex", "enabled": True, "libraries": [{"id": "1"}]},
                {"id": "plex-2", "type": "plex", "enabled": True, "libraries": [{"id": "1"}]},
            ],  # ambiguous id across two Plex servers
        ],
    )
    def test_libraries_that_cant_be_pinned_to_one_server_start_no_job(self, scheduler_manager, env, servers):
        from media_preview_generator.web.scheduler import execute_scheduled_job

        env["settings"]["media_servers"] = servers
        schedule = self._schedule(scheduler_manager, library_ids=["1"])
        execute_scheduled_job(schedule["id"], ["1"], "TV", {"job_type": "intro_credits"}, None, None)

        env["create"].assert_not_called()
        env["callback"].assert_not_called()
        assert scheduler_manager.get_schedule(schedule["id"])["last_run"] is None

    @pytest.mark.parametrize("status", ["pending", "running"])
    def test_unfinished_job_from_the_last_run_is_not_started_again(self, scheduler_manager, env, status):
        from media_preview_generator.web.job_models import JobStatus
        from media_preview_generator.web.scheduler import execute_scheduled_job

        schedule = self._schedule(scheduler_manager)
        env["jobs"].append(
            MagicMock(
                id="old",
                parent_schedule_id=schedule["id"],
                kind="intro_credits",
                status=JobStatus(status),
                paused=False,
                config={"libraries": []},
            )
        )
        execute_scheduled_job(schedule["id"], None, "", {"job_type": "intro_credits"}, None, None)

        env["create"].assert_not_called()
        env["callback"].assert_not_called()
        env["jm"].request_resume.assert_not_called()

    @pytest.mark.parametrize(
        "other",
        [
            {"status": "completed"},
            {"status": "failed"},
            {"status": "cancelled"},
            {"status": "running", "parent_schedule_id": "another-schedule"},
            {"status": "running", "kind": "previews"},  # the schedule used to scan previews
            {"status": "running", "config": {"reconcile": True}},  # the schedule used to check servers
            # Its own run is done; only its retry chain (files a server hadn't added yet) is left.
            {"status": "pending", "config": {"is_retry_chain": True, "last_outcome": "scheduled"}},
            {"status": "running", "config": {"is_retry_chain": True, "last_outcome": "running"}},
        ],
    )
    def test_other_jobs_do_not_block_a_new_run(self, scheduler_manager, env, other):
        from media_preview_generator.web.job_models import JobStatus
        from media_preview_generator.web.scheduler import execute_scheduled_job

        schedule = self._schedule(scheduler_manager)
        fields = {"id": "old", "parent_schedule_id": schedule["id"], "kind": "intro_credits", "paused": False,
                  "config": {"libraries": []}, **other}  # fmt: skip
        fields["status"] = JobStatus(fields["status"])
        env["jobs"].append(MagicMock(**fields))
        execute_scheduled_job(schedule["id"], None, "", {"job_type": "intro_credits"}, None, None)

        env["create"].assert_called_once()
        env["jm"].request_resume.assert_not_called()

    @pytest.mark.parametrize(("job_type", "kind"), [("intro_credits", "intro_credits"), ("full_library", "previews")])
    @pytest.mark.parametrize("by_stop_time", [True, False], ids=["stop-time-pause", "pause-by-hand"])
    def test_paused_job_from_this_schedule_is_resumed_instead_only_when_its_stop_time_paused_it(
        self, scheduler_manager, env, job_type, kind, by_stop_time
    ):
        from media_preview_generator.web.job_models import JobStatus
        from media_preview_generator.web.scheduler import execute_scheduled_job

        schedule = self._schedule(scheduler_manager)
        config = {"libraries": [], **({"paused_by_schedule": True} if by_stop_time else {})}
        env["jobs"].append(
            MagicMock(
                id="old", parent_schedule_id=schedule["id"], kind=kind, status=JobStatus.RUNNING, paused=True,
                config=config,
            )
        )  # fmt: skip
        execute_scheduled_job(schedule["id"], None, "", {"job_type": job_type}, None, None)

        if by_stop_time:
            # Asked to resume only while the stop time's pause is still the job's (checked under the manager's lock).
            env["jm"].request_resume.assert_called_once_with("old", only_paused_by_schedule=True)
            env["create"].assert_not_called()
            env["callback"].assert_not_called()
            return
        env["jm"].request_resume.assert_not_called()
        # An Intro & Credits schedule's own Find markers job, paused by hand, is still unfinished: nothing new.
        env["create"].assert_not_called()
        if job_type != "intro_credits":
            # A preview schedule starts its next scan beside the job paused by hand, as before.
            env["callback"].assert_called_once_with(
                library_id=None,
                library_name="",
                config={
                    "job_type": "full_library",
                    "schedule_scope": '{"config":{"job_type":"full_library"},"libraries":[],"priority":null,"server_id":null}',
                    "follow_up_kinds": [],
                },
                parent_schedule_id=schedule["id"],
            )

    @pytest.mark.parametrize(
        ("job_type", "paused_kind"), [("intro_credits", "previews"), ("full_library", "intro_credits")]
    )
    def test_paused_job_of_the_other_kind_is_not_resumed(self, scheduler_manager, env, job_type, paused_kind):
        from media_preview_generator.web.job_models import JobStatus
        from media_preview_generator.web.scheduler import execute_scheduled_job

        schedule = self._schedule(scheduler_manager)
        env["jobs"].append(
            MagicMock(
                id="old",
                parent_schedule_id=schedule["id"],
                kind=paused_kind,
                status=JobStatus.RUNNING,
                paused=True,
                config={"paused_by_schedule": True},
            )
        )
        execute_scheduled_job(schedule["id"], None, "", {"job_type": job_type}, None, None)

        env["jm"].request_resume.assert_not_called()
        if job_type == "intro_credits":
            env["create"].assert_called_once()
        else:
            env["callback"].assert_called_once()

    def test_processing_paused_skips_the_tick(self, scheduler_manager, env):
        from media_preview_generator.web.scheduler import execute_scheduled_job

        env["sm"].processing_paused = True
        schedule = self._schedule(scheduler_manager)
        execute_scheduled_job(schedule["id"], None, "", {"job_type": "intro_credits"}, None, None)

        env["create"].assert_not_called()

    def test_create_failure_is_logged_and_the_tick_ends_quietly(self, scheduler_manager, env):
        from media_preview_generator.web.scheduler import execute_scheduled_job

        env["create"].side_effect = RuntimeError("jobs.db locked")
        schedule = self._schedule(scheduler_manager)
        with _logged_errors() as errors:
            execute_scheduled_job(schedule["id"], None, "", {"job_type": "intro_credits"}, None, None)

        env["create"].assert_called_once()
        assert errors == [
            f"Scheduled Intro & Credits job {schedule['id']} could not start. It will try again on its next "
            "scheduled tick."
        ]
        env["callback"].assert_not_called()
        assert scheduler_manager.get_schedule(schedule["id"])["last_run"] is None


class TestExecuteScheduledMultiKind:
    """A whole-library tick queues one job per ticked kind; a Recently Added tick queues one scan with its
    follow-ups."""

    @pytest.fixture
    def env(self, scheduler_manager, monkeypatch):
        from media_preview_generator.loudness import job as loudness_job

        jobs: list = []
        fake_jm = MagicMock()
        fake_jm.get_all_jobs.side_effect = lambda: list(jobs)
        fake_jm.request_resume.return_value = True
        monkeypatch.setattr("media_preview_generator.web.jobs.get_job_manager", lambda: fake_jm)
        fake_sm = MagicMock(processing_paused=False)
        fake_sm.get.side_effect = lambda key, default=None: default
        monkeypatch.setattr("media_preview_generator.web.settings_manager.get_settings_manager", lambda: fake_sm)
        callback = MagicMock()
        scheduler_manager.set_run_job_callback(callback)
        intro = MagicMock(return_value=MagicMock(id="ic-1"))
        loudness = MagicMock(return_value=MagicMock(id="ld-1"))
        monkeypatch.setattr(triggers, "create_intro_credits_job", intro)
        monkeypatch.setattr(loudness_job, "create_loudness_job", loudness)
        recent = MagicMock(return_value="ra-1")
        monkeypatch.setattr("media_preview_generator.jobs.recently_added.start_recently_added_job_async", recent)
        return SimpleNamespace(jobs=jobs, jm=fake_jm, callback=callback, intro=intro, loudness=loudness, recent=recent)

    @staticmethod
    def _tick(manager, config, **kwargs):
        from media_preview_generator.web.scheduler import execute_scheduled_job

        schedule = manager.create_schedule(name="multi", cron_expression="0 3 * * *", config=config)
        execute_scheduled_job(schedule["id"], [], "All", config, kwargs.get("priority"), None)
        return manager.get_schedule(schedule["id"])

    def test_every_ticked_kind_is_queued_with_the_schedules_priority_and_filters(self, scheduler_manager, env):
        filters = {"added_filter": "last_days", "added_last_days": 7}
        schedule = self._tick(
            scheduler_manager,
            {"job_kinds": ["previews", "intro_credits", "loudness"], "job_type": "full_library", **filters},
            priority=1,
        )

        env.callback.assert_called_once()
        assert "job_kinds" not in env.callback.call_args.kwargs["config"]
        assert env.callback.call_args.kwargs["config"]["added_last_days"] == 7
        env.intro.assert_called_once_with(
            library_name="Intro & Credits: All", priority=1, source="schedule", libraries=[],
            parent_schedule_id=schedule["id"], scan_filters=filters,
        )  # fmt: skip
        env.loudness.assert_called_once_with(
            library_name="Plex loudness: All", priority=1, source="schedule", libraries=[], server_id=None,
            parent_schedule_id=schedule["id"], scan_filters=filters, sort_by=None,
        )  # fmt: skip
        env.recent.assert_not_called()
        assert schedule["last_run"] is not None

    @pytest.mark.parametrize("sort_by", ["random", "newest", None])
    def test_loudness_gets_the_schedules_processing_order(self, scheduler_manager, env, sort_by):
        config = {"job_kinds": ["loudness"], "job_type": "full_library"}
        if sort_by:
            config["sort_by"] = sort_by
        self._tick(scheduler_manager, config)

        assert env.loudness.call_args.kwargs["sort_by"] == sort_by

    def test_loudness_defaults_to_low_priority(self, scheduler_manager, env):
        self._tick(scheduler_manager, {"job_kinds": ["loudness"]})

        assert env.loudness.call_args.kwargs["priority"] == 3
        env.callback.assert_not_called()
        env.intro.assert_not_called()

    def test_one_kind_failing_does_not_stop_the_others(self, scheduler_manager, env):
        env.callback.side_effect = RuntimeError("runner down")
        env.intro.side_effect = RuntimeError("jobs.db locked")

        schedule = self._tick(scheduler_manager, {"job_kinds": ["previews", "intro_credits", "loudness"]})

        env.loudness.assert_called_once_with(
            library_name="Plex loudness: All", priority=3, source="schedule", libraries=[], server_id=None,
            parent_schedule_id=schedule["id"], scan_filters={}, sort_by=None,
        )  # fmt: skip
        env.intro.assert_called_once_with(
            library_name="Intro & Credits: All", priority=3, source="schedule", libraries=[],
            parent_schedule_id=schedule["id"], scan_filters={},
        )  # fmt: skip
        env.callback.assert_called_once()
        assert env.callback.call_args.kwargs["parent_schedule_id"] == schedule["id"]
        assert schedule["last_run"] is not None

    def test_last_run_stays_unset_when_nothing_was_queued(self, scheduler_manager, env):
        env.loudness.side_effect = RuntimeError("jobs.db locked")

        schedule = self._tick(scheduler_manager, {"job_kinds": ["loudness"]})

        assert schedule["last_run"] is None

    def test_a_loudness_job_of_this_schedule_still_unfinished_is_not_started_again(self, scheduler_manager, env):
        from media_preview_generator.web.job_models import JobStatus
        from media_preview_generator.web.scheduler import execute_scheduled_job

        schedule = scheduler_manager.create_schedule(name="multi", cron_expression="0 3 * * *", config={})
        env.jobs.append(
            MagicMock(id="ld-0", kind="loudness", config={}, status=JobStatus.RUNNING, paused=False,
                      parent_schedule_id=schedule["id"])
        )  # fmt: skip
        execute_scheduled_job(schedule["id"], [], "All", {"job_kinds": ["loudness"]}, None, None)

        env.loudness.assert_not_called()

    @pytest.mark.parametrize(
        ("kinds", "follow_ups", "previews"),
        [
            (["previews"], [], True),
            (["previews", "intro_credits", "loudness"], ["intro_credits", "loudness"], True),
            (["intro_credits"], ["intro_credits"], False),
            (["loudness", "intro_credits"], ["intro_credits", "loudness"], False),
        ],
    )
    def test_recently_added_is_one_scan_carrying_the_follow_up_kinds(
        self, scheduler_manager, env, kinds, follow_ups, previews
    ):
        schedule = self._tick(
            scheduler_manager, {"job_kinds": kinds, "job_type": "recently_added", "lookback_hours": 6}
        )

        env.recent.assert_called_once()
        kwargs = env.recent.call_args.kwargs
        assert kwargs["lookback_hours"] == 6.0
        assert kwargs["follow_up_kinds"] == follow_ups and kwargs["make_previews"] is previews
        env.callback.assert_not_called()
        env.intro.assert_not_called()
        env.loudness.assert_not_called()
        assert schedule["last_run"] is not None

    @pytest.mark.parametrize(
        ("config", "paused_kind", "resumes"),
        [
            ({"job_kinds": ["previews", "intro_credits"]}, "intro_credits", True),
            ({"job_kinds": ["previews", "intro_credits"]}, "previews", True),
            ({"job_kinds": ["previews", "intro_credits"]}, "loudness", False),
            ({"job_kinds": ["loudness"]}, "loudness", True),
            ({"job_kinds": ["loudness"]}, "previews", False),
        ],
    )
    def test_a_stop_time_pause_is_resumed_for_any_ticked_kind_and_the_tick_queues_nothing_else(
        self, scheduler_manager, env, config, paused_kind, resumes
    ):
        from media_preview_generator.web.job_models import JobStatus

        schedule = scheduler_manager.create_schedule(name="multi", cron_expression="0 3 * * *", config=config)
        env.jobs.append(
            MagicMock(id="old-0", kind=paused_kind, config={"paused_by_schedule": True}, status=JobStatus.RUNNING,
                      paused=True, parent_schedule_id=schedule["id"])
        )  # fmt: skip
        from media_preview_generator.web.scheduler import execute_scheduled_job

        execute_scheduled_job(schedule["id"], [], "All", dict(config), None, None)

        if resumes:
            env.jm.request_resume.assert_called_once_with("old-0", only_paused_by_schedule=True)
            env.callback.assert_not_called()
            env.intro.assert_not_called()
            env.loudness.assert_not_called()
        else:
            env.jm.request_resume.assert_not_called()
            queued_kinds = {
                kind
                for kind, mock in (("previews", env.callback), ("intro_credits", env.intro), ("loudness", env.loudness))
                if mock.call_args_list
            }
            assert queued_kinds == set(config["job_kinds"])
            for mock in (env.callback, env.intro, env.loudness):
                for queued in mock.call_args_list:
                    assert queued.kwargs["parent_schedule_id"] == schedule["id"]

    def test_recently_added_resumes_its_paused_scan(self, scheduler_manager, env):
        from media_preview_generator.web.job_models import JobStatus
        from media_preview_generator.web.scheduler import execute_scheduled_job

        config = {"job_kinds": ["loudness"], "job_type": "recently_added"}
        schedule = scheduler_manager.create_schedule(name="multi", cron_expression="0 3 * * *", config=config)
        env.jobs.append(
            MagicMock(id="scan-0", kind="previews", config={"paused_by_schedule": True, "source": "scheduled_recently_added"},
                      status=JobStatus.RUNNING, paused=True, parent_schedule_id=schedule["id"])
        )  # fmt: skip
        execute_scheduled_job(schedule["id"], [], "All", dict(config), None, None)

        env.jm.request_resume.assert_called_once_with("scan-0", only_paused_by_schedule=True)
        env.recent.assert_not_called()


class TestScheduleExactLibraryPicks:
    """``config.libraries`` ({server_id, library_id} pairs, as Start new job sends them) reach the job creators as
    picked."""

    PLEX_1 = TestExecuteScheduledIntroCreditsJob.PLEX_1
    JF_1 = {
        "id": "jf-1",
        "type": "jellyfin",
        "enabled": True,
        "markers": {"enabled": True},
        "libraries": [{"id": "f1", "name": "Films", "remote_paths": ["/m/films"]}],
    }
    ONE_SERVER = [{"server_id": "plex-1", "library_id": "1"}, {"server_id": "plex-1", "library_id": "3"}]
    TWO_SERVERS = [{"server_id": "plex-1", "library_id": "1"}, {"server_id": "jf-1", "library_id": "f1"}]
    INTRO_ONE_SERVER = [{"server_id": "plex-1", "library_id": "1"}]

    @pytest.fixture
    def env(self, scheduler_manager, monkeypatch):
        from media_preview_generator.loudness import job as loudness_job

        fake_jm = MagicMock()
        fake_jm.get_all_jobs.side_effect = lambda: []
        monkeypatch.setattr("media_preview_generator.web.jobs.get_job_manager", lambda: fake_jm)
        settings = {"media_servers": [self.PLEX_1, self.JF_1]}
        fake_sm = MagicMock(processing_paused=False)
        fake_sm.get.side_effect = lambda key, default=None: settings.get(key, default)
        monkeypatch.setattr("media_preview_generator.web.settings_manager.get_settings_manager", lambda: fake_sm)
        callback = MagicMock()
        scheduler_manager.set_run_job_callback(callback)
        intro = MagicMock(return_value=MagicMock(id="ic-1"))
        loudness = MagicMock(return_value=MagicMock(id="ld-1"))
        monkeypatch.setattr(triggers, "create_intro_credits_job", intro)
        monkeypatch.setattr(loudness_job, "create_loudness_job", loudness)
        return SimpleNamespace(callback=callback, intro=intro, loudness=loudness)

    @staticmethod
    def _tick(manager, kind, *, pairs=None, library_ids=(), server_id=None):
        from media_preview_generator.web.scheduler import execute_scheduled_job

        config = {"job_kinds": [kind], **({"libraries": pairs} if pairs else {})}
        schedule = manager.create_schedule(
            name="picks", cron_expression="0 3 * * *", config=config, library_ids=list(library_ids), server_id=server_id
        )
        execute_scheduled_job(schedule["id"], list(library_ids), "Picks", dict(schedule["config"]), None, server_id)
        return schedule

    def test_loudness_on_one_server_is_pinned_to_it(self, scheduler_manager, env):
        schedule = self._tick(scheduler_manager, "loudness", pairs=self.ONE_SERVER, library_ids=["1", "3"])

        env.loudness.assert_called_once_with(
            library_name="Plex loudness: Picks", priority=3, source="schedule", libraries=self.ONE_SERVER,
            server_id="plex-1", parent_schedule_id=schedule["id"], scan_filters={}, sort_by=None,
        )  # fmt: skip

    def test_loudness_on_two_servers_gets_the_pairs_unpinned(self, scheduler_manager, env):
        schedule = self._tick(scheduler_manager, "loudness", pairs=self.TWO_SERVERS, library_ids=["1", "f1"])

        env.loudness.assert_called_once_with(
            library_name="Plex loudness: Picks", priority=3, source="schedule", libraries=self.TWO_SERVERS,
            server_id=None, parent_schedule_id=schedule["id"], scan_filters={}, sort_by=None,
        )  # fmt: skip

    def test_intro_credits_on_one_server_is_pinned_to_it(self, scheduler_manager, env):
        schedule = self._tick(scheduler_manager, "intro_credits", pairs=self.INTRO_ONE_SERVER, library_ids=["1"])

        env.intro.assert_called_once_with(
            library_name="Intro & Credits: Picks", priority=3, source="schedule", libraries=self.INTRO_ONE_SERVER,
            parent_schedule_id=schedule["id"], scan_filters={}, server_id="plex-1",
        )  # fmt: skip

    def test_intro_credits_on_two_servers_gets_the_pairs_unpinned(self, scheduler_manager, env):
        schedule = self._tick(scheduler_manager, "intro_credits", pairs=self.TWO_SERVERS, library_ids=["1", "f1"])

        env.intro.assert_called_once_with(
            library_name="Intro & Credits: Picks", priority=3, source="schedule", libraries=self.TWO_SERVERS,
            parent_schedule_id=schedule["id"], scan_filters={},
        )  # fmt: skip

    def test_previews_on_two_servers_start_one_unpinned_job_carrying_the_pairs(self, scheduler_manager, env):
        schedule = self._tick(scheduler_manager, "previews", pairs=self.TWO_SERVERS, library_ids=["1", "f1"])

        env.callback.assert_called_once()
        kwargs = env.callback.call_args.kwargs
        assert "server_id" not in kwargs
        assert kwargs["parent_schedule_id"] == schedule["id"]
        assert kwargs["config"]["libraries"] == self.TWO_SERVERS
        assert "job_kinds" not in kwargs["config"]
        assert "selected_library_ids" not in kwargs["config"]

    def test_previews_on_one_server_stay_pinned_without_pairs(self, scheduler_manager, env):
        self._tick(scheduler_manager, "previews", pairs=self.ONE_SERVER, library_ids=["1", "3"])

        kwargs = env.callback.call_args.kwargs
        assert kwargs["server_id"] == "plex-1"
        assert "libraries" not in kwargs["config"]

    def test_legacy_loudness_with_flat_ids_and_a_server_keeps_that_pin(self, scheduler_manager, env):
        schedule = self._tick(scheduler_manager, "loudness", library_ids=["1", "3"], server_id="plex-1")

        env.loudness.assert_called_once_with(
            library_name="Plex loudness: Picks", priority=3, source="schedule", libraries=self.ONE_SERVER,
            server_id="plex-1", parent_schedule_id=schedule["id"], scan_filters={}, sort_by=None,
        )  # fmt: skip

    def test_legacy_loudness_with_ids_on_two_servers_still_starts_nothing(self, scheduler_manager, env):
        self._tick(scheduler_manager, "loudness", library_ids=["1", "f1"])

        env.loudness.assert_not_called()

    def test_legacy_intro_credits_infers_the_one_server_owning_the_ids(self, scheduler_manager, env):
        schedule = self._tick(scheduler_manager, "intro_credits", library_ids=["1"])

        env.intro.assert_called_once_with(
            library_name="Intro & Credits: Picks", priority=3, source="schedule",
            libraries=self.INTRO_ONE_SERVER,
            parent_schedule_id=schedule["id"], scan_filters={}, server_id="plex-1",
        )  # fmt: skip

    @pytest.mark.parametrize(
        ("libraries", "message"),
        [
            ("x", "libraries must be"),
            ([{"server_id": "a"}], "libraries must be"),
            ([{"server_id": "a", "library_id": ""}], "libraries must be"),
            ([{"server_id": "a", "library_id": 1}], "libraries must be"),
            (["a:1"], "libraries must be"),
        ],
    )
    def test_malformed_picks_are_rejected(self, libraries, message):
        from media_preview_generator.web.scheduler import normalize_schedule_config

        with pytest.raises(ValueError, match=message):
            normalize_schedule_config({"job_kinds": ["loudness"], "libraries": libraries})

    def test_picks_are_kept_trimmed_and_deduplicated_and_an_empty_list_means_absent(self):
        from media_preview_generator.web.scheduler import normalize_schedule_config

        kept = normalize_schedule_config(
            {"libraries": [{"server_id": " a ", "library_id": "1"}, {"server_id": "a", "library_id": "1"}]}
        )
        assert kept["libraries"] == [{"server_id": "a", "library_id": "1"}]
        assert "libraries" not in normalize_schedule_config({"libraries": []})
        assert "libraries" not in normalize_schedule_config({})

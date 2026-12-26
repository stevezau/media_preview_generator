"""Schedules: creating, changing, enabling, running, saving them and their next run."""

import json
import os
from collections.abc import Callable
from datetime import UTC, datetime, tzinfo
from unittest.mock import MagicMock, patch

import pytest
from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

# Imported before any test patches ``web.jobs.get_job_manager``: both bind it at import time, and a first import under
# that patch would keep the fake for every later test in the worker.
from media_preview_generator.web.scheduler import (
    ScheduleManager,
    execute_scheduled_job,
    get_schedule_manager,
)
from tests.helpers.waiting import wait_for

# ========================================================================
# Schedule CRUD
# ========================================================================


class TestScheduleCRUD:
    """Tests for schedule create/read/update/delete operations."""

    def test_create_schedule_with_cron(self, scheduler_manager):
        """Test creating a schedule with a cron expression."""
        schedule = scheduler_manager.create_schedule(
            name="Daily Backup",
            library_id="123",
            library_name="Movies",
            cron_expression="0 2 * * *",
            enabled=True,
        )

        assert schedule["id"] is not None
        assert schedule["name"] == "Daily Backup"
        assert schedule["library_id"] == "123"
        assert schedule["library_name"] == "Movies"
        assert schedule["trigger_type"] == "cron"
        assert schedule["trigger_value"] == "0 2 * * *"
        assert schedule["enabled"] is True
        assert schedule["last_run"] is None
        assert schedule["next_run"] is not None

    def test_create_schedule_with_interval(self, scheduler_manager):
        """Test creating a schedule with an interval trigger."""
        schedule = scheduler_manager.create_schedule(
            name="Hourly Sync",
            library_id="456",
            library_name="TV Shows",
            interval_minutes=60,
            enabled=True,
        )

        assert schedule["trigger_type"] == "interval"
        assert schedule["trigger_value"] == "60"
        assert schedule["enabled"] is True

    def test_create_schedule_disabled(self, scheduler_manager):
        """Test creating a disabled schedule."""
        schedule = scheduler_manager.create_schedule(
            name="Disabled",
            library_id="123",
            library_name="Movies",
            cron_expression="0 2 * * *",
            enabled=False,
        )

        assert schedule["enabled"] is False
        assert schedule["next_run"] is None

    def test_create_schedule_with_config(self, scheduler_manager):
        """Test creating a schedule with custom config."""
        config = {"quality": "high", "threads": 4}
        schedule = scheduler_manager.create_schedule(
            name="Custom",
            library_id="789",
            library_name="Movies",
            cron_expression="0 3 * * *",
            config=config,
        )

        assert schedule["config"] == {**config, "job_kinds": ["previews"], "job_type": "full_library"}

    def test_create_schedule_no_trigger_raises(self, scheduler_manager):
        """Test that creating a schedule without cron or interval raises ValueError."""
        with pytest.raises(ValueError, match="cron_expression or interval_minutes"):
            scheduler_manager.create_schedule(
                name="Bad",
                library_id="123",
                library_name="Movies",
            )

    def test_get_schedule(self, scheduler_manager):
        """Test getting a single schedule by ID."""
        schedule = scheduler_manager.create_schedule(
            name="Test",
            library_id="123",
            library_name="Movies",
            cron_expression="0 2 * * *",
        )

        retrieved = scheduler_manager.get_schedule(schedule["id"])

        assert retrieved is not None
        assert retrieved["id"] == schedule["id"]
        assert retrieved["name"] == "Test"

    def test_get_nonexistent_schedule(self, scheduler_manager):
        """Test that getting a nonexistent schedule returns None."""
        assert scheduler_manager.get_schedule("nonexistent") is None

    def test_get_all_schedules(self, scheduler_manager):
        """Test getting all schedules."""
        scheduler_manager.create_schedule(
            name="S1",
            library_id="1",
            library_name="Movies",
            cron_expression="0 2 * * *",
        )
        scheduler_manager.create_schedule(
            name="S2",
            library_id="2",
            library_name="TV",
            interval_minutes=60,
        )

        schedules = scheduler_manager.get_all_schedules()

        assert len(schedules) == 2
        names = {s["name"] for s in schedules}
        assert names == {"S1", "S2"}

    def test_update_schedule_name(self, scheduler_manager):
        """Test updating a schedule's name."""
        schedule = scheduler_manager.create_schedule(
            name="Old Name",
            library_id="123",
            library_name="Movies",
            cron_expression="0 2 * * *",
        )

        updated = scheduler_manager.update_schedule(schedule["id"], name="New Name")

        assert updated is not None
        assert updated["name"] == "New Name"
        assert updated["library_id"] == "123"

    @pytest.mark.parametrize(
        "bad", [{"cron_expression": "not a cron"}, {"interval_minutes": 0}, {"stop_time": "99:99"}]
    )
    def test_update_with_invalid_trigger_changes_nothing(self, scheduler_manager, bad):
        schedule = scheduler_manager.create_schedule(
            name="Keep", library_id="1", library_name="Movies", cron_expression="0 2 * * *"
        )
        sid = schedule["id"]

        with pytest.raises(ValueError):
            scheduler_manager.update_schedule(sid, name="Changed", **bad)

        stored = scheduler_manager.get_schedule(sid)
        assert stored["name"] == "Keep"
        assert stored["trigger_value"] == "0 2 * * *"
        assert scheduler_manager.scheduler.get_job(sid) is not None

    def test_update_schedule_trigger_cron_to_interval(self, scheduler_manager):
        """Test changing a schedule from cron to interval trigger."""
        schedule = scheduler_manager.create_schedule(
            name="Test",
            library_id="123",
            library_name="Movies",
            cron_expression="0 2 * * *",
            stop_time="06:00",
        )

        updated = scheduler_manager.update_schedule(schedule["id"], interval_minutes=120)

        assert updated["trigger_type"] == "interval"
        assert updated["trigger_value"] == "120"
        job = scheduler_manager.scheduler.get_job(schedule["id"])
        assert str(job.trigger) == str(IntervalTrigger(minutes=120))
        assert scheduler_manager.scheduler.get_job(f"{schedule['id']}__stop") is None

    def test_update_schedule_trigger_interval_to_cron(self, scheduler_manager):
        """Test changing a schedule from interval to cron trigger."""
        schedule = scheduler_manager.create_schedule(
            name="Test",
            library_id="123",
            library_name="Movies",
            interval_minutes=60,
        )

        updated = scheduler_manager.update_schedule(schedule["id"], cron_expression="0 3 * * *")

        assert updated["trigger_type"] == "cron"
        assert updated["trigger_value"] == "0 3 * * *"
        job = scheduler_manager.scheduler.get_job(schedule["id"])
        assert str(job.trigger) == str(CronTrigger.from_crontab("0 3 * * *"))

    def test_update_schedule_omitting_priority_leaves_the_pin(self, scheduler_manager):
        """Not sending ``priority`` must not disturb an existing pin.

        Every other field follows "None = leave alone", so ``priority``
        needs a sentinel to keep that behaviour while still allowing an
        explicit clear (issue #285).
        """
        schedule = scheduler_manager.create_schedule(
            name="Pinned",
            library_id="123",
            library_name="Movies",
            cron_expression="0 2 * * *",
            priority=3,
        )

        updated = scheduler_manager.update_schedule(schedule["id"], name="Renamed")

        assert updated["priority"] == 3

    def test_update_schedule_null_priority_clears_the_pin(self, scheduler_manager):
        """Explicit ``None`` unpins, so the job falls back to the global
        default: for Recently Added scans that is
        ``incoming_job_priority`` (issue #285).
        """
        schedule = scheduler_manager.create_schedule(
            name="Pinned",
            library_id="123",
            library_name="Movies",
            cron_expression="0 2 * * *",
            priority=1,
        )

        updated = scheduler_manager.update_schedule(schedule["id"], priority=None)

        assert updated["priority"] is None

    def test_update_schedule_can_still_set_a_pin(self, scheduler_manager):
        schedule = scheduler_manager.create_schedule(
            name="Unpinned",
            library_id="123",
            library_name="Movies",
            cron_expression="0 2 * * *",
        )
        assert schedule["priority"] is None

        updated = scheduler_manager.update_schedule(schedule["id"], priority=1)

        assert updated["priority"] == 1

    @pytest.mark.parametrize(
        ("stored_priority", "expected_forwarded"),
        [
            (None, None),  # unpinned -> the recently-added path applies the global default
            (1, 1),
            (3, 3),
        ],
    )
    def test_run_now_forwards_the_stored_priority_for_recently_added(
        self, scheduler_manager, stored_priority, expected_forwarded
    ):
        """Drive the REAL caller: a persisted schedule through ``run_now``.

        Calling ``start_recently_added_job_async(priority=...)`` directly
        proves nothing about what the app does, because the value comes
        from ``schedules.json``. ``None`` has to survive the whole trip for
        the incoming-priority fallback to ever fire.
        """
        schedule = scheduler_manager.create_schedule(
            name="Sweep",
            library_id="123",
            library_name="Movies",
            cron_expression="*/15 * * * *",
            config={"job_type": "recently_added", "lookback_hours": 1},
            priority=stored_priority,
        )

        with patch(
            "media_preview_generator.jobs.recently_added.start_recently_added_job_async",
            return_value="job-1",
        ) as mock_start:
            assert scheduler_manager.run_now(schedule["id"]) is True

        mock_start.assert_called_once()
        assert mock_start.call_args.kwargs["priority"] == expected_forwarded, (
            f"stored priority {stored_priority!r} must reach the helper unchanged; "
            f"got {mock_start.call_args.kwargs.get('priority')!r}"
        )

    def test_update_nonexistent_schedule(self, scheduler_manager):
        """Test that updating a nonexistent schedule returns None."""
        assert scheduler_manager.update_schedule("nonexistent", name="X") is None

    def test_delete_schedule(self, scheduler_manager):
        """Test deleting a schedule."""
        schedule = scheduler_manager.create_schedule(
            name="Delete Me",
            library_id="123",
            library_name="Movies",
            cron_expression="0 2 * * *",
        )

        assert scheduler_manager.delete_schedule(schedule["id"]) is True
        assert scheduler_manager.get_schedule(schedule["id"]) is None

    def test_delete_nonexistent_schedule(self, scheduler_manager):
        """Test that deleting a nonexistent schedule returns False."""
        assert scheduler_manager.delete_schedule("nonexistent") is False


# ========================================================================
# Enable / Disable
# ========================================================================


class TestScheduleEnableDisable:
    """Tests for toggling schedule enabled state."""

    def test_enable_schedule(self, scheduler_manager):
        """Enabling registers the start and stop jobs."""
        schedule = scheduler_manager.create_schedule(
            name="Test",
            library_id="123",
            library_name="Movies",
            cron_expression="0 2 * * *",
            stop_time="06:00",
            enabled=False,
        )
        sid = schedule["id"]

        updated = scheduler_manager.enable_schedule(sid)

        assert updated is not None
        assert updated["enabled"] is True
        assert updated["next_run"] is not None
        assert scheduler_manager.scheduler.get_job(sid) is not None
        assert scheduler_manager.scheduler.get_job(f"{sid}__stop") is not None

    def test_disable_schedule(self, scheduler_manager):
        """Disabling removes the start and stop jobs, so neither fires."""
        schedule = scheduler_manager.create_schedule(
            name="Test",
            library_id="123",
            library_name="Movies",
            cron_expression="0 2 * * *",
            stop_time="06:00",
            enabled=True,
        )
        sid = schedule["id"]

        updated = scheduler_manager.disable_schedule(sid)

        assert updated is not None
        assert updated["enabled"] is False
        assert updated["next_run"] is None
        assert scheduler_manager.scheduler.get_job(sid) is None
        assert scheduler_manager.scheduler.get_job(f"{sid}__stop") is None

    def test_enable_nonexistent(self, scheduler_manager):
        """Test that enabling a nonexistent schedule returns None."""
        assert scheduler_manager.enable_schedule("nonexistent") is None

    def test_disable_nonexistent(self, scheduler_manager):
        """Test that disabling a nonexistent schedule returns None."""
        assert scheduler_manager.disable_schedule("nonexistent") is None


# ========================================================================
# Run Now
# ========================================================================


class TestScheduleRunNow:
    """Tests for immediate schedule execution."""

    def test_run_now_with_callback(self, scheduler_manager):
        """Test run_now invokes the run_job_callback."""
        mock_callback = MagicMock()
        scheduler_manager.set_run_job_callback(mock_callback)

        schedule = scheduler_manager.create_schedule(
            name="Test",
            library_id="123",
            library_name="Movies",
            cron_expression="0 2 * * *",
        )

        result = scheduler_manager.run_now(schedule["id"])

        assert result is True
        # Every scheduled callback now carries parent_schedule_id so
        # the spawned Job can later be paused by the schedule's stop_time
        # cron and resumed by the next start tick.
        mock_callback.assert_called_once_with(
            library_id="123",
            library_name="Movies",
            config={
                "job_type": "full_library",
                "schedule_scope": '{"config":{"job_type":"full_library"},"libraries":["123"],"priority":null,"server_id":null}',
                "follow_up_kinds": [],
            },
            parent_schedule_id=schedule["id"],
        )

    def test_run_now_nonexistent(self, scheduler_manager):
        """Test that run_now on a nonexistent schedule returns False."""
        assert scheduler_manager.run_now("nonexistent") is False

    def test_run_now_updates_last_run(self, scheduler_manager):
        """Test that run_now sets the last_run timestamp."""
        mock_callback = MagicMock()
        scheduler_manager.set_run_job_callback(mock_callback)

        schedule = scheduler_manager.create_schedule(
            name="Test",
            library_id="123",
            library_name="Movies",
            cron_expression="0 2 * * *",
        )
        assert schedule["last_run"] is None

        scheduler_manager.run_now(schedule["id"])

        updated = scheduler_manager.get_schedule(schedule["id"])
        assert updated["last_run"] is not None


def _freeze_apscheduler_clock(monkeypatch: pytest.MonkeyPatch, now: datetime, tz: tzinfo) -> Callable[[datetime], None]:
    """Pin APScheduler's wall clock and local timezone so cron math depends on neither today's date
    nor the machine's zone.

    ``now`` must be aware. Patches the ``datetime`` name in the scheduler loop (due-job selection,
    next fire time) and the executor (misfire check), and ``tzlocal.get_localzone`` everywhere
    APScheduler imports it: the scheduler (its ``timezone``) and the cron/interval triggers, which
    resolve the local zone on their own when ``CronTrigger.from_crontab`` is given none.

    Returns a setter that moves the frozen clock, so a test can arm a run in the future and then
    jump to the instant it is due instead of racing the scheduler thread.
    """
    clock = [now]

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return clock[0].astimezone(tz)

    def set_now(new_now: datetime) -> None:
        clock[0] = new_now

    for module in ("apscheduler.schedulers.base", "apscheduler.triggers.cron", "apscheduler.triggers.interval"):
        monkeypatch.setattr(f"{module}.get_localzone", lambda: tz)
    monkeypatch.setattr("apscheduler.schedulers.base.datetime", FrozenDatetime)
    monkeypatch.setattr("apscheduler.executors.base.datetime", FrozenDatetime)
    return set_now


class TestNextRunAfterAFire:
    """Live case: TV Daily ("0 2 * * *") fired at 02:00; APScheduler moved on to
    the next day's 02:00, but ``schedules.json`` kept ``next_run`` at the 02:00
    that had just fired — ``_update_last_run`` saved the copy last refreshed by
    a page read, which was still the upcoming (now fired) run."""

    @pytest.mark.parametrize(
        ("frozen_now", "dst_case"),
        [
            pytest.param("2026-06-10T12:00:00", "ordinary day", id="ordinary-day"),
            # Sydney starts DST on 2026-10-04: 02:00 doesn't exist, the clock jumps 02:00 -> 03:00.
            pytest.param("2026-10-03T12:00:00", "DST gap", id="dst-gap"),
            # Sydney ends DST on 2027-04-04: 02:00-03:00 happens twice.
            pytest.param("2027-04-03T12:00:00", "DST overlap", id="dst-overlap"),
        ],
    )
    def test_stored_next_run_matches_the_scheduler_when_a_cron_schedule_fires(
        self, start_scheduler_manager, monkeypatch, frozen_now: str, dst_case: str
    ):
        from datetime import datetime, timedelta
        from zoneinfo import ZoneInfo

        def instant(iso: str) -> datetime:
            return datetime.fromisoformat(iso).astimezone(UTC)

        tz = ZoneInfo("Australia/Sydney")
        now = datetime.fromisoformat(frozen_now).replace(tzinfo=tz)
        fire_at = now - timedelta(seconds=1)
        # Start an hour early so the armed run is still in the future while the page "polls";
        # the clock then jumps to ``now`` and the scheduler is woken with the run due.
        set_now = _freeze_apscheduler_clock(monkeypatch, now - timedelta(hours=1), tz)
        monkeypatch.setattr(
            "media_preview_generator.web.settings_manager.get_settings_manager",
            lambda: MagicMock(processing_paused=False),
        )
        scheduler_manager = start_scheduler_manager()
        callback = MagicMock()
        scheduler_manager.set_run_job_callback(callback)
        schedule = scheduler_manager.create_schedule(
            name="TV Daily", library_id="2", library_name="TV Shows", cron_expression="0 2 * * *"
        )
        sid = schedule["id"]
        scheduler_manager.scheduler.modify_job(sid, next_run_time=fire_at)
        # The Schedules page polls, which copies the upcoming run into memory.
        assert [instant(s["next_run"]) for s in scheduler_manager.get_all_schedules()] == [fire_at.astimezone(UTC)]

        set_now(now)
        scheduler_manager.scheduler.wakeup()

        def stored() -> dict:
            with open(scheduler_manager.schedules_file) as fh:
                return json.load(fh)["schedules"][sid]

        def stored_next_run_utc() -> datetime:
            return instant(stored()["next_run"])

        def fired_and_saved() -> bool:
            live = scheduler_manager.scheduler.get_job(sid).next_run_time
            return bool(callback.called and stored()["last_run"] and stored_next_run_utc() == live.astimezone(UTC))

        wait_for(fired_and_saved, what="the run to fire and its next time to be saved")

        callback.assert_called_once()
        assert callback.call_args.kwargs["parent_schedule_id"] == sid
        live = scheduler_manager.scheduler.get_job(sid).next_run_time
        assert live > fire_at
        # In the DST gap APScheduler names the run 02:00+10:00 before 3.11.4 and 03:00+11:00 from it on: one instant.
        next_two_am = (now + timedelta(days=1)).replace(hour=2)
        assert live.astimezone(UTC) == next_two_am.astimezone(UTC), dst_case
        assert stored()["last_run"] is not None
        # A datetime inside a DST gap or overlap compares unequal to any other zone's datetime (PEP 495),
        # so compare the instants in UTC rather than the ISO string's fixed offset against the scheduler's zone.
        assert stored_next_run_utc() == live.astimezone(UTC), (
            f"{dst_case}: schedules.json next_run {stored()['next_run']} is the run that just fired; "
            f"the scheduler holds {live}"
        )
        assert instant(scheduler_manager.get_schedule(sid)["next_run"]) == live.astimezone(UTC)

    def _dispatch(self, manager, code: int, job_id: str) -> None:
        from datetime import datetime

        from apscheduler.events import JobSubmissionEvent

        manager.scheduler._dispatch_event(JobSubmissionEvent(code, job_id, "default", [datetime.now(UTC)]))

    def test_stored_next_run_moves_on_when_a_fire_is_skipped_because_the_last_run_is_still_going(
        self, scheduler_manager
    ):
        """With ``max_instances=1`` APScheduler still advances the job past a
        skipped fire, and reports it with EVENT_JOB_MAX_INSTANCES instead."""
        from datetime import datetime, timedelta

        from apscheduler.events import EVENT_JOB_MAX_INSTANCES

        schedule = scheduler_manager.create_schedule(name="Every 15", library_id="2", interval_minutes=15)
        sid = schedule["id"]
        moved_on = datetime.now(UTC) + timedelta(minutes=30)
        scheduler_manager.scheduler.modify_job(sid, next_run_time=moved_on)

        self._dispatch(scheduler_manager, EVENT_JOB_MAX_INSTANCES, sid)

        with open(scheduler_manager.schedules_file) as fh:
            assert datetime.fromisoformat(json.load(fh)["schedules"][sid]["next_run"]) == moved_on

    def test_does_not_save_when_the_job_is_not_a_schedule(self, scheduler_manager):
        from apscheduler.events import EVENT_JOB_SUBMITTED

        with patch.object(scheduler_manager, "_save_schedules") as save:
            self._dispatch(scheduler_manager, EVENT_JOB_SUBMITTED, "quiet_hours_pause_0")

        save.assert_not_called()

    def test_does_not_save_when_next_run_is_unchanged(self, scheduler_manager):
        """Each save rotates a backup; a no-op save would push real restore points out."""
        from apscheduler.events import EVENT_JOB_SUBMITTED

        schedule = scheduler_manager.create_schedule(name="TV", library_id="2", cron_expression="0 2 * * *")

        with patch.object(scheduler_manager, "_save_schedules") as save:
            self._dispatch(scheduler_manager, EVENT_JOB_SUBMITTED, schedule["id"])

        save.assert_not_called()


# ========================================================================
# Persistence
# ========================================================================


class TestSchedulePersistence:
    """Tests for schedule file persistence."""

    def test_schedules_survive_restart(self, start_scheduler_manager):
        """Test that schedules persist after manager restart."""
        manager1 = start_scheduler_manager()
        schedule = manager1.create_schedule(
            name="Persistent",
            library_id="123",
            library_name="Movies",
            cron_expression="0 2 * * *",
        )
        manager1.stop()

        retrieved = start_scheduler_manager().get_schedule(schedule["id"])

        assert retrieved is not None
        assert retrieved["name"] == "Persistent"
        assert retrieved["library_id"] == "123"

    def test_schedules_re_register_with_apscheduler_into_an_empty_jobstore(self, start_scheduler_manager):
        """schedules.json is the source of truth; the job store is derived from it.

        A new manager with an empty job store must register every enabled schedule, or its cron never fires.
        """
        manager1 = start_scheduler_manager()
        s1 = manager1.create_schedule(
            name="TV Daily",
            library_id="2",
            library_name="TV Shows",
            cron_expression="0 14 * * *",
        )
        s2 = manager1.create_schedule(
            name="Movies Daily",
            library_id="1",
            library_name="Movies",
            cron_expression="0 1 * * *",
        )
        s3 = manager1.create_schedule(
            name="Sports",
            library_id="12",
            library_name="Sports",
            cron_expression="0 2 * * *",
            enabled=False,  # disabled — must NOT register
        )
        manager1.stop()

        manager2 = start_scheduler_manager()

        # Both enabled schedules must be re-registered with APScheduler.
        registered_ids = {j.id for j in manager2.scheduler.get_jobs()}
        assert s1["id"] in registered_ids, f"Enabled schedule s1 missing after jobstore wipe; got {registered_ids}"
        assert s2["id"] in registered_ids, f"Enabled schedule s2 missing after jobstore wipe; got {registered_ids}"
        # Disabled one must NOT be registered.
        assert s3["id"] not in registered_ids, (
            f"Disabled schedule s3 should not have been re-registered; got {registered_ids}"
        )
        # And each registered cron should have a future next_run_time.
        for j in manager2.scheduler.get_jobs():
            if j.id in (s1["id"], s2["id"]):
                assert j.next_run_time is not None, f"Schedule {j.id} has no next_run_time"

        # The saved next_run is worked out again at load, or the page shows a time in the past until the cron fires.
        from datetime import datetime as _dt

        s1_after = manager2.get_schedule(s1["id"])
        assert s1_after["next_run"] is not None, "next_run not refreshed during re-registration"
        nr = _dt.fromisoformat(s1_after["next_run"])
        if nr.tzinfo is None:
            nr = nr.replace(tzinfo=UTC)
        assert nr > _dt.now(UTC), f"next_run {nr.isoformat()} is in the past — UI would show stale"

        manager2.stop()

    def test_schedules_re_register_preserves_stop_time_cron(self, start_scheduler_manager):
        """Re-registration must also restore the per-schedule
        stop-cron, otherwise schedules with a stop_time would lose their
        nightly pause behaviour after a restart."""
        manager1 = start_scheduler_manager()
        s = manager1.create_schedule(
            name="WithStop",
            library_id="2",
            library_name="TV Shows",
            cron_expression="0 1 * * *",
            stop_time="06:00",
        )
        manager1.stop()

        manager2 = start_scheduler_manager()

        registered_ids = {j.id for j in manager2.scheduler.get_jobs()}
        assert s["id"] in registered_ids
        assert f"{s['id']}__stop" in registered_ids, f"stop-cron missing after restart; got {registered_ids}"

    def test_a_damaged_jobstore_is_replaced_and_the_schedules_come_back(
        self, start_scheduler_manager, tmp_path, monkeypatch
    ):
        monkeypatch.setattr("media_preview_generator.web.scheduler.SQLAlchemyJobStore", SQLAlchemyJobStore)
        manager1 = start_scheduler_manager()
        schedule = manager1.create_schedule(name="kept", cron_expression="0 1 * * *")
        manager1.stop()
        (tmp_path / "config" / "scheduler.db").write_bytes(b"this is not a database, " * 200)

        manager2 = start_scheduler_manager()

        assert schedule["id"] in {job.id for job in manager2.scheduler.get_jobs()}
        assert list((tmp_path / "config").glob("scheduler.db.corrupt-*"))

    def test_a_restart_on_a_kept_jobstore_keeps_each_job_once_and_drops_orphans(
        self, start_scheduler_manager, tmp_path, monkeypatch
    ):
        """The real scheduler.db: what an earlier run stored is still there when the next one loads."""
        monkeypatch.setattr("media_preview_generator.web.scheduler.SQLAlchemyJobStore", SQLAlchemyJobStore)
        manager1 = start_scheduler_manager()
        schedule = manager1.create_schedule(name="kept", cron_expression="0 1 * * *", stop_time="06:00")
        manager1.scheduler.add_job(execute_scheduled_job, "cron", hour=4, id="gone", args=["gone"])
        manager1.stop()
        assert (tmp_path / "config" / "scheduler.db").is_file()

        manager2 = start_scheduler_manager()

        assert sorted(j.id for j in manager2.scheduler.get_jobs()) == sorted(
            [
                schedule["id"],
                f"{schedule['id']}__stop",
                "__library_health_nightly",
                "__markers_check_servers_daily",
                "__plex_held_rereads",
            ]
        )


# ========================================================================
# get_schedule_manager singleton
# ========================================================================


class TestGetScheduleManager:
    """Tests for the get_schedule_manager singleton factory."""

    def test_returns_singleton(self, tmp_path, monkeypatch):
        """Test that get_schedule_manager returns the same instance."""
        monkeypatch.setattr("media_preview_generator.web.scheduler.schedule_manager", None)

        config_dir = str(tmp_path / "config")
        os.makedirs(config_dir, exist_ok=True)

        m1 = get_schedule_manager(config_dir=config_dir)
        m2 = get_schedule_manager(config_dir=config_dir)

        assert m1 is m2
        m1.stop()

    def test_sets_callback_on_existing(self, tmp_path, monkeypatch):
        """Test that a callback can be set on an existing singleton."""
        monkeypatch.setattr("media_preview_generator.web.scheduler.schedule_manager", None)

        config_dir = str(tmp_path / "config")
        os.makedirs(config_dir, exist_ok=True)

        mock_cb = MagicMock()
        m1 = get_schedule_manager(config_dir=config_dir)
        m2 = get_schedule_manager(run_job_callback=mock_cb)

        assert m1 is m2
        assert m2.run_job_callback is mock_cb


class TestNormalizeScheduleConfig:
    @pytest.mark.parametrize(
        ("legacy", "kinds", "files"),
        [
            ({}, ["previews"], "full_library"),
            ({"job_type": "full_library", "sort_by": "newest"}, ["previews"], "full_library"),
            ({"job_type": "intro_credits"}, ["intro_credits"], "full_library"),
            ({"job_type": "recently_added", "lookback_hours": 6}, ["previews", "intro_credits", "loudness", "voice"],
             "recently_added"),
            ({"job_type": "something-else"}, ["previews"], "full_library"),
            ({"job_kinds": ["loudness", "previews"]}, ["previews", "loudness"], "full_library"),
            ({"job_kinds": ["intro_credits", "intro_credits"], "job_type": "recently_added"}, ["intro_credits"],
             "recently_added"),
        ],
    )  # fmt: skip
    def test_legacy_and_current_configs(self, legacy, kinds, files):
        from media_preview_generator.web.scheduler import normalize_schedule_config

        result = normalize_schedule_config(legacy)

        assert result["job_kinds"] == kinds and result["job_type"] == files
        assert {k: v for k, v in result.items() if k not in ("job_kinds", "job_type")} == {
            k: v for k, v in legacy.items() if k not in ("job_kinds", "job_type")
        }
        assert normalize_schedule_config(result) == result

    def test_reconcile_is_dropped_and_the_input_is_untouched(self):
        from media_preview_generator.web.scheduler import normalize_schedule_config

        legacy = {"job_type": "intro_credits", "reconcile": True}
        assert "reconcile" not in normalize_schedule_config(legacy)
        assert legacy == {"job_type": "intro_credits", "reconcile": True}

    @pytest.mark.parametrize("bad", [[], "previews", ["previews", "check_servers"], None])
    def test_bad_job_kinds_raise(self, bad):
        from media_preview_generator.web.scheduler import normalize_schedule_config

        with pytest.raises(ValueError, match="job_kinds"):
            normalize_schedule_config({"job_kinds": bad})

    def test_loading_schedules_json_normalises_and_saves_legacy_configs(self, tmp_path):
        config_dir = str(tmp_path / "config")
        os.makedirs(config_dir)
        entry = {
            "id": "s1", "name": "Markers", "trigger_type": "interval", "trigger_value": "60", "library_ids": [],
            "library_name": "", "config": {"job_type": "intro_credits"}, "enabled": False,
        }  # fmt: skip
        with open(os.path.join(config_dir, "schedules.json"), "w") as f:
            json.dump({"schedules": {"s1": entry}}, f)

        manager = ScheduleManager(config_dir=config_dir)

        assert manager.get_schedule("s1")["config"] == {"job_kinds": ["intro_credits"], "job_type": "full_library"}
        with open(manager.schedules_file) as f:
            assert json.load(f)["schedules"]["s1"]["config"] == {
                "job_kinds": ["intro_credits"],
                "job_type": "full_library",
            }

    def test_create_and_update_normalise_and_reject_bad_kinds(self, scheduler_manager):
        schedule = scheduler_manager.create_schedule(
            name="x", cron_expression="0 3 * * *", config={"job_type": "recently_added"}
        )
        assert schedule["config"]["job_kinds"] == ["previews", "intro_credits", "loudness", "voice"]

        updated = scheduler_manager.update_schedule(schedule["id"], config={"job_kinds": ["loudness"]})
        assert updated["config"] == {"job_kinds": ["loudness"], "job_type": "full_library"}

        with pytest.raises(ValueError, match="job_kinds"):
            scheduler_manager.update_schedule(schedule["id"], config={"job_kinds": []})
        with pytest.raises(ValueError, match="job_kinds"):
            scheduler_manager.create_schedule(name="y", cron_expression="0 3 * * *", config={"job_kinds": ["nope"]})


class TestMultiLibrarySchedules:
    """Schedule.library_ids list + back-compat migration."""

    def test_create_schedule_with_multiple_libraries(self, scheduler_manager):
        schedule = scheduler_manager.create_schedule(
            name="Multi",
            interval_minutes=60,
            library_ids=["1", "2", "3"],
            library_name="Movies, TV, Anime",
        )
        assert schedule["library_ids"] == ["1", "2", "3"]
        # library_id stays None when there's more than one library.
        assert schedule["library_id"] is None

    def test_create_schedule_with_single_library_keeps_back_compat(self, scheduler_manager):
        schedule = scheduler_manager.create_schedule(
            name="Single",
            interval_minutes=60,
            library_ids=["7"],
            library_name="Movies",
        )
        assert schedule["library_ids"] == ["7"]
        assert schedule["library_id"] == "7"  # mirrored for legacy readers

    def test_legacy_library_id_arg_still_works(self, scheduler_manager):
        # Older callers that still pass library_id= keep working.
        schedule = scheduler_manager.create_schedule(
            name="Legacy",
            interval_minutes=60,
            library_id="42",
            library_name="Movies",
        )
        assert schedule["library_id"] == "42"
        assert schedule["library_ids"] == ["42"]

    def test_load_migrates_legacy_library_id_to_library_ids(self, tmp_path):
        """Schedules persisted in pre-H7 shape (only library_id) should migrate
        to library_ids on read so the rest of the codebase stays uniform."""
        config_dir = str(tmp_path / "config")
        os.makedirs(config_dir, exist_ok=True)
        legacy = {
            "schedules": {
                "abc": {
                    "id": "abc",
                    "name": "Legacy",
                    "trigger_type": "interval",
                    "trigger_value": "60",
                    "library_id": "5",
                    "library_name": "Movies",
                    "config": {},
                    "enabled": True,
                    "created_at": "2025-01-01T00:00:00+00:00",
                    "last_run": None,
                    "next_run": None,
                    "priority": None,
                }
            }
        }
        with open(os.path.join(config_dir, "schedules.json"), "w") as f:
            json.dump(legacy, f)

        manager = ScheduleManager(config_dir=config_dir, run_job_callback=None)
        sched = manager.get_schedule("abc")
        assert sched["library_ids"] == ["5"]  # promoted on load
        assert sched["library_id"] == "5"  # original kept

    def test_update_schedule_with_library_ids(self, scheduler_manager):
        sched = scheduler_manager.create_schedule(
            name="X",
            interval_minutes=60,
            library_id="1",
            library_name="Movies",
        )
        updated = scheduler_manager.update_schedule(
            sched["id"],
            library_ids=["1", "2", "3"],
            library_name="Movies, TV, Anime",
        )
        assert updated["library_ids"] == ["1", "2", "3"]
        assert updated["library_id"] is None  # cleared when multi

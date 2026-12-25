"""What ScheduleManager keeps on disk and in its job store: saves that fail, restarts, backups and copies."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from loguru import logger

from media_preview_generator.web import scheduler as sched_mod
from media_preview_generator.web.jobs import JobStatus
from media_preview_generator.web.scheduler import ScheduleManager, ScheduleSaveError, execute_scheduled_job

UNREADABLE = [b"{not valid json", b'{"schedules": null}', b'{"schedules": []}', b"[]", b"\xff\xfe\x00garbage"]

_ran = threading.Event()


def _record_run(*args, **kwargs):
    """Stands in for ``execute_scheduled_job``; at module level so the job store can reference it."""
    _ran.set()


@pytest.fixture
def make(tmp_path, monkeypatch):
    """Build managers over one config folder, as successive runs of the app do."""
    managers: list[ScheduleManager] = []

    def build() -> ScheduleManager:
        if managers:
            managers[-1].stop()
        manager = ScheduleManager(config_dir=str(tmp_path), run_job_callback=MagicMock())
        monkeypatch.setattr(sched_mod, "_schedule_manager", manager)
        managers.append(manager)
        manager.start()
        return manager

    yield build
    for manager in managers:
        manager.stop()


def _saved(manager) -> dict:
    with open(manager.schedules_file, encoding="utf-8") as fh:
        return json.load(fh)["schedules"]


def _edit_saved(manager, schedule_id: str, **changes) -> None:
    data = {"schedules": _saved(manager)}
    data["schedules"][schedule_id].update(changes)
    with open(manager.schedules_file, "w", encoding="utf-8") as fh:
        json.dump(data, fh)


def _backups(manager) -> list[str]:
    return sorted(name for name in os.listdir(manager.config_dir) if name.endswith(".bak"))


def _job_ids(manager) -> set[str]:
    return {job.id for job in manager.scheduler.get_jobs() if not job.id.startswith("__")}


def _nightly(manager, **kwargs) -> dict:
    kwargs.setdefault("cron_expression", "0 2 * * *")
    return manager.create_schedule(name="nightly", **kwargs)


def _fake_jobs(monkeypatch, jobs: list) -> None:
    job_manager = MagicMock()
    job_manager.get_all_jobs.side_effect = lambda: list(jobs)
    monkeypatch.setattr("media_preview_generator.web.jobs.get_job_manager", lambda: job_manager)
    settings = MagicMock(processing_paused=False)
    settings.get.side_effect = lambda key, default=None: default
    monkeypatch.setattr("media_preview_generator.web.settings_manager.get_settings_manager", lambda: settings)


def _running_scan(kind: str, config: dict):
    return SimpleNamespace(
        id="d5d8ef03aaaa",
        kind=kind,
        status=JobStatus.RUNNING,
        paused=False,
        parent_schedule_id="",
        library_id=None,
        library_name="All Libraries",
        server_id=None,
        config=config,
    )


class TestUnreadFileIsNeverWritten:
    @pytest.mark.parametrize("content", UNREADABLE)
    def test_create_is_refused_and_the_file_keeps_its_bytes(self, make, tmp_path, content):
        (tmp_path / "schedules.json").write_bytes(content)
        manager = make()

        assert manager.load_status["status"] == "corrupt_json"
        with pytest.raises(ScheduleSaveError, match="would replace it"):
            _nightly(manager)

        assert (tmp_path / "schedules.json").read_bytes() == content
        assert manager.get_all_schedules() == []
        assert _job_ids(manager) == set()

    def test_a_tick_of_a_forgotten_schedule_leaves_the_file_alone(self, make, tmp_path):
        (tmp_path / "schedules.json").write_text("[]")
        manager = make()

        manager._update_last_run("left-in-the-job-store")
        manager._on_job_fired(SimpleNamespace(job_id="left-in-the-job-store"))

        assert manager.update_schedule("left-in-the-job-store", name="x") is None
        assert manager.delete_schedule("left-in-the-job-store") is False
        assert (tmp_path / "schedules.json").read_text() == "[]"

    def test_a_schedule_whose_config_is_not_an_object_is_skipped_alone(self, make, tmp_path):
        good = {"name": "Good", "enabled": False}
        bad = {"name": "Bad", "enabled": False, "config": "full_library"}
        (tmp_path / "schedules.json").write_text(json.dumps({"schedules": {"g": good, "b": bad}}))

        manager = make()

        assert manager.load_status == {"status": "ok"}
        assert [s["name"] for s in manager.get_all_schedules()] == ["Good"]


class TestFailedSaveChangesNothing:
    @pytest.fixture
    def fill_the_disk(self, monkeypatch):
        def fail(*args, **kwargs):
            raise OSError(28, "No space left on device")

        return lambda: monkeypatch.setattr("media_preview_generator.utils.atomic_json_save", fail)

    def test_create(self, make, fill_the_disk):
        manager = make()
        fill_the_disk()

        with pytest.raises(ScheduleSaveError, match="No space left"):
            _nightly(manager, stop_time="06:00")

        assert manager.get_all_schedules() == []
        assert _job_ids(manager) == set()

    def test_update_keeps_the_old_schedule_and_crons(self, make, fill_the_disk):
        manager = make()
        sid = _nightly(manager, stop_time="06:00")["id"]
        fill_the_disk()

        with pytest.raises(ScheduleSaveError):
            manager.update_schedule(sid, name="renamed", enabled=False)

        kept = manager.get_schedule(sid)
        assert (kept["name"], kept["enabled"]) == ("nightly", True)
        assert _job_ids(manager) == {sid, f"{sid}__stop"}

    def test_delete_keeps_the_schedule_and_crons(self, make, fill_the_disk):
        manager = make()
        sid = _nightly(manager)["id"]
        fill_the_disk()

        with pytest.raises(ScheduleSaveError):
            manager.delete_schedule(sid)

        assert manager.get_schedule(sid)["name"] == "nightly"
        assert _job_ids(manager) == {sid}


class TestJobStoreErrors:
    @pytest.mark.parametrize(
        "change",
        [
            lambda m, sid: m.delete_schedule(sid),
            lambda m, sid: m.disable_schedule(sid),
            lambda m, sid: m.update_schedule(sid, name="renamed"),
        ],
        ids=["delete", "disable", "update"],
    )
    def test_a_read_only_job_store_stops_the_change(self, make, change):
        manager = make()
        sid = _nightly(manager)["id"]
        error = sqlite3.OperationalError("attempt to write a readonly database")

        with patch.object(manager.scheduler, "remove_job", side_effect=error):
            with pytest.raises(sqlite3.OperationalError):
                change(manager, sid)

        stored = _saved(manager)[sid]
        assert (stored["name"], stored["enabled"]) == ("nightly", True)
        assert manager.get_schedule(sid)["name"] == "nightly"

    def test_start_up_drops_the_cron_a_switched_off_schedule_still_has(self, make):
        manager = make()
        sid = _nightly(manager, stop_time="06:00")["id"]
        _edit_saved(manager, sid, enabled=False)

        assert _job_ids(make()) == set()


class TestOneRegistration:
    def test_stop_time_sent_alone_for_an_interval_schedule_is_cleared(self, make):
        manager = make()
        sid = manager.create_schedule(name="often", interval_minutes=15)["id"]

        updated = manager.update_schedule(sid, stop_time="06:00")

        assert updated["stop_time"] == ""
        assert _job_ids(make()) == {sid}

    def test_a_stored_interval_of_zero_is_not_registered(self, make, tmp_path):
        record = {"name": "z", "enabled": True, "trigger_type": "interval", "trigger_value": "0"}
        (tmp_path / "schedules.json").write_text(json.dumps({"schedules": {"z": record}}))

        assert _job_ids(make()) == set()


class TestRestartKeepsTiming:
    def _next(self, manager, schedule_id):
        return manager.scheduler.get_job(schedule_id).next_run_time

    def test_an_interval_schedule_keeps_its_next_run(self, make):
        manager = make()
        sid = manager.create_schedule(name="daily", interval_minutes=1440)["id"]
        due = datetime.now(UTC) + timedelta(hours=3)
        _edit_saved(manager, sid, next_run=due.isoformat())

        assert self._next(make(), sid) == due

    def test_a_saved_next_run_further_off_than_the_interval_is_ignored(self, make):
        manager = make()
        sid = manager.create_schedule(name="often", interval_minutes=15)["id"]
        _edit_saved(manager, sid, next_run=(datetime.now(UTC) + timedelta(days=2)).isoformat())

        assert self._next(make(), sid) - datetime.now(UTC) <= timedelta(minutes=15)

    def test_editing_the_name_keeps_an_interval_schedules_next_run(self, make):
        manager = make()
        sid = manager.create_schedule(name="daily", interval_minutes=1440)["id"]
        before = self._next(manager, sid)

        manager.update_schedule(sid, name="every day")

        assert self._next(manager, sid) == before

    def test_changing_the_interval_counts_from_now(self, make):
        manager = make()
        sid = manager.create_schedule(name="daily", interval_minutes=1440)["id"]

        manager.update_schedule(sid, interval_minutes=15)

        wait = self._next(manager, sid) - datetime.now(UTC)
        assert timedelta(minutes=14) < wait <= timedelta(minutes=15)

    @pytest.mark.parametrize(
        ("missed_by", "runs"), [(timedelta(minutes=2), True), (timedelta(hours=3), False)], ids=["minutes", "hours"]
    )
    def test_a_cron_run_missed_while_down(self, make, monkeypatch, missed_by, runs):
        due = (datetime.now().astimezone() - missed_by).replace(second=0, microsecond=0)
        manager = make()
        sid = manager.create_schedule(name="n", cron_expression=f"{due.minute} {due.hour} * * *")["id"]
        _edit_saved(manager, sid, next_run=due.isoformat())
        manager.stop()
        missed = threading.Event()
        monkeypatch.setattr(ScheduleManager, "_on_job_missed", lambda self, event: missed.set())
        monkeypatch.setattr(sched_mod, "execute_scheduled_job", _record_run)
        _ran.clear()

        restarted = make()
        outcome = _ran if runs else missed

        assert outcome.wait(10)
        assert (_ran.is_set(), missed.is_set()) == (runs, not runs)
        assert self._next(restarted, sid) > datetime.now(UTC)

    @pytest.mark.parametrize(
        ("stop_after", "runs"), [(timedelta(minutes=10), False), (timedelta(minutes=40), True)], ids=["past", "ahead"]
    )
    def test_a_missed_run_is_not_started_after_its_stop_time(self, make, monkeypatch, stop_after, runs):
        due = (datetime.now().astimezone() - timedelta(minutes=20)).replace(second=0, microsecond=0)
        stop = due + stop_after
        manager = make()
        sid = manager.create_schedule(
            name="n", cron_expression=f"{due.minute} {due.hour} * * *", stop_time=f"{stop:%H:%M}"
        )["id"]
        _edit_saved(manager, sid, next_run=due.isoformat())
        manager.stop()
        monkeypatch.setattr(sched_mod, "execute_scheduled_job", _record_run)
        _ran.clear()

        restarted = make()

        assert _ran.wait(10 if runs else 1) is runs
        assert self._next(restarted, sid) > datetime.now(UTC)


class TestBackups:
    def test_ticks_add_no_backup_and_an_edit_adds_one(self, make, monkeypatch):
        # One backup per second at most, so give every save a second of its own.
        stamps = iter(f"20260101-0000{n:02d}" for n in range(60))
        clock = SimpleNamespace(now=lambda tz=None: SimpleNamespace(strftime=lambda fmt: next(stamps)))
        monkeypatch.setattr("media_preview_generator.utils.datetime", clock)
        manager = make()
        sid = _nightly(manager)["id"]
        before = _backups(manager)

        manager._update_last_run(sid)
        manager.scheduler.modify_job(sid, next_run_time=datetime.now(UTC) + timedelta(days=3))
        manager._on_job_fired(SimpleNamespace(job_id=sid))

        assert _saved(manager)[sid]["last_run"] is not None
        assert _backups(manager) == before

        manager.update_schedule(sid, name="renamed")

        assert len(_backups(manager)) == len(before) + 1


class TestCopies:
    def test_what_is_handed_out_is_not_the_stored_schedule(self, make):
        manager = make()
        created = _nightly(manager)
        sid = created["id"]

        for handed_out in (created, manager.get_schedule(sid), manager.get_all_schedules()[0]):
            handed_out["name"] = "changed by a caller"
            handed_out["config"]["job_type"] = "changed"
        manager.update_schedule(sid, priority=1)["name"] = "changed by a caller"

        stored = manager.get_schedule(sid)
        assert (stored["name"], stored["config"]["job_type"]) == ("nightly", "full_library")

    def test_a_held_reference_is_not_emptied_by_an_edit(self, make):
        manager = make()
        sid = _nightly(manager)["id"]
        held = manager._schedules[sid]

        manager.update_schedule(sid, name="renamed")

        assert held["name"] == "nightly"


class TestSchedulerLog:
    @pytest.mark.parametrize(
        ("job_id", "level", "shown"),
        [("__qh_recheck", "DEBUG", "__qh_recheck"), ("SID", "INFO", "nightly"), ("SID__stop", "INFO", "nightly")],
    )
    def test_executed_line(self, make, job_id, level, shown):
        manager = make()
        sid = _nightly(manager)["id"]
        lines: list[tuple[str, str]] = []
        sink = logger.add(lambda m: lines.append((m.record["level"].name, m.record["message"])), level="DEBUG")
        try:
            manager._on_job_executed(SimpleNamespace(job_id=job_id.replace("SID", sid)))
        finally:
            logger.remove(sink)

        assert lines == [(level, f"Scheduled job {shown} executed successfully")]


class TestRegenerate:
    def test_the_alias_is_saved_as_force_generate(self, make):
        schedule = _nightly(make(), config={"regenerate_thumbnails": True})

        assert schedule["config"]["force_generate"] is True
        assert "regenerate_thumbnails" not in schedule["config"]

    @pytest.mark.parametrize(
        ("tick", "covering", "started"),
        [
            ({"regenerate_thumbnails": True}, {}, True),
            ({"force_generate": True}, {"regenerate_thumbnails": True}, False),
            ({"force_generate": True}, {"force": True}, True),
        ],
        ids=["alias-tick-needs-a-run", "alias-job-covers", "force-does-not-regenerate"],
    )
    def test_overlap_check(self, make, monkeypatch, tick, covering, started):
        manager = make()
        _fake_jobs(monkeypatch, [_running_scan("previews", covering)])
        sid = _nightly(manager)["id"]

        execute_scheduled_job(sid, [], "All", tick, None, None)

        assert manager.run_job_callback.called is started


class TestPreviewsTickPin:
    @pytest.mark.parametrize("owner", ["plex-1", None], ids=["one-server", "several-servers"])
    def test_libraries_without_a_server_pin_the_job_to_their_one_owner(self, make, monkeypatch, owner):
        manager = make()
        _fake_jobs(monkeypatch, [])
        monkeypatch.setattr(
            "media_preview_generator.web.routes.api_jobs._infer_server_from_library_ids",
            lambda ids: (owner, None, None),
        )
        sid = _nightly(manager, library_ids=["1", "2"])["id"]

        execute_scheduled_job(sid, ["1", "2"], "Two", {}, None, None)

        assert manager.run_job_callback.call_args.kwargs.get("server_id") == owner


class TestAudioTickSkip:
    @pytest.mark.parametrize(
        ("kind", "create_path"),
        [
            ("loudness", "media_preview_generator.loudness.job.create_loudness_job"),
            ("voice", "media_preview_generator.voice.job.create_voice_job"),
        ],
    )
    @pytest.mark.parametrize(
        ("extra", "started"),
        [({}, False), ({"file_paths_ref": "x"}, True), ({"redo_older": True}, True)],
        ids=["whole-library", "stored-file-list", "redo-older"],
    )
    def test_tick_is_skipped_only_when_a_whole_library_scan_runs(
        self, make, monkeypatch, kind, create_path, extra, started
    ):
        manager = make()
        scan = {"source": "manual", "libraries": [], "file_paths": [], **extra}
        _fake_jobs(monkeypatch, [_running_scan(kind, scan)])
        create = MagicMock()
        monkeypatch.setattr(create_path, create)
        sid = _nightly(manager, config={"job_kinds": [kind]})["id"]

        execute_scheduled_job(sid, [], "All", {"job_kinds": [kind]}, None, None)

        assert create.called is started
        assert manager.get_schedule(sid)["last_run"] is not None


class TestStopTimeWarnings:
    def test_a_pending_job_held_by_the_stop_time_is_named_when_its_schedule_is_deleted(self, make, monkeypatch):
        manager = make()
        sid = _nightly(manager)["id"]
        held = SimpleNamespace(
            id="d5d8ef03aaaa",
            status=JobStatus.PENDING,
            paused=True,
            parent_schedule_id=sid,
            library_name="TV",
        )
        _fake_jobs(monkeypatch, [held])
        warnings: list[str] = []
        sink = logger.add(warnings.append, level="WARNING", format="{message}")
        try:
            manager.delete_schedule(sid)
        finally:
            logger.remove(sink)

        assert len(warnings) == 1 and "job d5d8ef03 (TV)" in warnings[0]


class TestStopTimeErrors:
    @pytest.mark.parametrize(
        ("field", "message"), [({}, "time must be HH:MM"), ({"field": "stop_time"}, "stop_time must be HH:MM")]
    )
    def test_names_the_field_only_when_told(self, field, message):
        with pytest.raises(ValueError, match=f"^{message}, got 'late'$"):
            sched_mod._parse_hhmm("late", **field)
